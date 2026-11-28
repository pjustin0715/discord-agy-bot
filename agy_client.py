"""Async client for Antigravity's local ConversationService HTTP API."""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

import aiohttp

SUBAGENT_ID_RE = re.compile(r'"conversationId"\s*:\s*"([0-9a-fA-F-]+)"')


class AntigravityError(RuntimeError):
    """Raised when Antigravity ConversationService returns an error."""


class TranscriptReader:
    """Incrementally reads planner responses and spawned subagents from transcript.jsonl."""

    def __init__(
        self,
        brain_dir: Path,
        conversation_id: str,
        include_recording_links: bool = False,
    ) -> None:
        self.logs_dir = brain_dir / conversation_id / ".system_generated" / "logs"
        self.transcript_path = self.logs_dir / "transcript.jsonl"
        self.full_transcript_path = self.logs_dir / "transcript_full.jsonl"
        self.include_recording_links = include_recording_links

        self._seen_steps: set[int] = set()
        self._full_cache: dict[int, dict[str, Any]] | None = None
        self._full_mtime: float = 0.0
        self._prev_was_recording_notice: bool = False
        self.subagent_ids: list[str] = []
        self._seen_subagents: set[str] = set()

    def _get_full_step(self, step_index: int) -> dict[str, Any] | None:
        if not self.full_transcript_path.exists():
            return None
        mtime = self.full_transcript_path.stat().st_mtime
        if self._full_cache is None or mtime != self._full_mtime:
            cache: dict[int, dict[str, Any]] = {}
            with self.full_transcript_path.open("r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    idx = entry.get("step_index")
                    if isinstance(idx, int):
                        cache[idx] = entry
            self._full_cache = cache
            self._full_mtime = mtime
        return self._full_cache.get(step_index)

    def poll_new_messages(self) -> list[str]:
        """Return newly completed assistant text messages since the last poll."""
        if not self.transcript_path.exists():
            return []

        messages: list[str] = []
        with self.transcript_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    step = json.loads(line)
                except json.JSONDecodeError:
                    continue

                step_index = step.get("step_index")
                if not isinstance(step_index, int) or step_index in self._seen_steps:
                    continue

                self._seen_steps.add(step_index)

                content = step.get("content")
                if "content" in step.get("truncated_fields", []):
                    full_step = self._get_full_step(step_index)
                    if full_step and isinstance(full_step.get("content"), str):
                        content = full_step["content"]

                step_type = step.get("type")

                if step_type == "GENERIC" and isinstance(content, str):
                    if "Created the following subagent:" in content:
                        for match in SUBAGENT_ID_RE.findall(content):
                            if match not in self._seen_subagents:
                                self._seen_subagents.add(match)
                                self.subagent_ids.append(match)

                if step_type == "PLANNER_RESPONSE" and isinstance(content, str):
                    text = content.strip()
                    if text and not (
                        not self.include_recording_links and self._prev_was_recording_notice
                    ):
                        messages.append(text)

                self._prev_was_recording_notice = (
                    step_type == "SYSTEM_MESSAGE"
                    and isinstance(content, str)
                    and "The browser recording has been generated" in content
                )

        return messages


class AntigravityClient:
    """Async wrapper around the local Antigravity ConversationService API."""

    def __init__(
        self,
        ls_address: str | None = None,
        csrf_token: str | None = None,
        project_id: str | None = None,
        brain_dir: str | Path | None = None,
    ) -> None:
        self.ls_address = (ls_address or os.getenv("ANTIGRAVITY_LS_ADDRESS", "")).strip()
        self.csrf_token = (csrf_token or os.getenv("ANTIGRAVITY_CSRF_TOKEN", "")).strip()
        self.project_id = (
            project_id if project_id is not None else os.getenv("ANTIGRAVITY_PROJECT_ID", "")
        ).strip()

        raw_brain = brain_dir or os.getenv("BRAIN_DIR", "").strip()
        self.brain_dir = (
            Path(raw_brain)
            if raw_brain
            else Path.home() / ".gemini" / "antigravity" / "brain"
        )
        self._session: aiohttp.ClientSession | None = None

    @property
    def is_configured(self) -> bool:
        return bool(self.ls_address and self.csrf_token)

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=30)
            self._session = aiohttp.ClientSession(timeout=timeout)
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
            self._session = None

    async def _post(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        if not self.is_configured:
            raise AntigravityError(
                "Missing ANTIGRAVITY_LS_ADDRESS or ANTIGRAVITY_CSRF_TOKEN. "
                "Launch bot.py from inside Antigravity so it inherits those variables."
            )

        url = f"http://{self.ls_address}/product.v1.ConversationService/{method}"
        headers = {
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": self.csrf_token,
        }
        session = await self._get_session()
        async with session.post(url, headers=headers, json=payload) as resp:
            raw_text = await resp.text()
            if resp.status >= 400:
                raise AntigravityError(
                    f"{method} failed with HTTP {resp.status}: {raw_text[:400]}"
                )
            try:
                return json.loads(raw_text) if raw_text else {}
            except json.JSONDecodeError as exc:
                raise AntigravityError(
                    f"{method} returned invalid JSON: {raw_text[:200]}"
                ) from exc

    async def create_conversation(
        self,
        prompt_text: str,
        title: str,
        model: str = "flash",
        tags: list[str] | None = None,
    ) -> str:
        """Start a new Antigravity conversation with an initial prompt."""
        payload: dict[str, Any] = {
            "title": title,
            "model": model,
            "tags": tags or ["discord"],
            "prompt": [{"text": prompt_text}],
        }
        if self.project_id:
            payload["projectId"] = self.project_id

        resp = await self._post("CreateConversation", payload)
        conv = resp.get("conversation", resp)
        conv_id = conv.get("id")
        if not conv_id:
            raise AntigravityError(f"CreateConversation missing id: {resp}")
        return str(conv_id)

    async def get_conversation(self, conversation_id: str) -> dict[str, Any]:
        """Fetch metadata and runState for a conversation."""
        resp = await self._post("GetConversation", {"conversationId": conversation_id})
        return resp.get("conversation", resp)

    async def list_conversations(
        self,
        tags: list[str] | None = None,
        page_size: int = 10,
    ) -> list[dict[str, Any]]:
        """List recent conversations, optionally filtered by tags."""
        payload: dict[str, Any] = {
            "pageSize": page_size,
            "includeArchived": False,
        }
        if tags:
            payload["tags"] = tags
        resp = await self._post("ListConversations", payload)
        return list(resp.get("conversations", []))

    async def archive_conversation(
        self,
        conversation_id: str,
        archived: bool = True,
    ) -> dict[str, Any]:
        """Archive or unarchive an Antigravity conversation."""
        resp = await self._post(
            "UpdateConversation",
            {
                "conversationId": conversation_id,
                "annotations": {"archived": archived},
            },
        )
        return resp.get("conversation", resp)

    def cleanup_old_recordings(
        self,
        retention_days: int,
        subagent_ids: list[str] | None = None,
    ) -> tuple[int, int]:
        """Delete old recording.mp4 artifacts and return (deleted_count, bytes_freed)."""
        if retention_days < 0 or not self.brain_dir.exists():
            return 0, 0

        if retention_days == 0 and subagent_ids is not None:
            targets = [
                self.brain_dir / sid / "recording.mp4"
                for sid in subagent_ids
                if (self.brain_dir / sid / "recording.mp4").is_file()
            ]
        else:
            cutoff = time.time() - (60 if retention_days == 0 else retention_days * 86400)
            targets = []
            for path in self.brain_dir.glob("*/recording.mp4"):
                try:
                    if path.is_file() and path.stat().st_mtime < cutoff:
                        targets.append(path)
                except OSError:
                    continue

        deleted_count = 0
        bytes_freed = 0
        for path in targets:
            try:
                size = path.stat().st_size
                path.unlink(missing_ok=True)
                deleted_count += 1
                bytes_freed += size
            except OSError:
                continue

        return deleted_count, bytes_freed

    async def _any_subagent_running(self, subagent_ids: list[str]) -> bool:
        for sub_id in subagent_ids:
            try:
                sub_conv = await self.get_conversation(sub_id)
            except AntigravityError:
                continue
            if sub_conv.get("state", {}).get("runState") == "RUN_STATE_RUNNING":
                return True
        return False

    async def run_task(
        self,
        prompt_text: str,
        title: str,
        model: str = "flash",
        on_update: Callable[[str], Awaitable[None]] | None = None,
        max_wait_seconds: int = 300,
        poll_interval: float = 1.5,
        settle_seconds: float = 5.0,
        include_recording_links: bool = False,
    ) -> dict[str, Any]:
        """Run a prompt in Antigravity, stream updates, and wait until settled."""
        conv_id = await self.create_conversation(
            prompt_text=prompt_text,
            title=title,
            model=model,
            tags=["discord"],
        )
        reader = TranscriptReader(
            brain_dir=self.brain_dir,
            conversation_id=conv_id,
            include_recording_links=include_recording_links,
        )

        start_ts = time.monotonic()
        last_activity_ts = start_ts
        saw_running = False
        messages_sent = 0
        latest_summary = ""

        while time.monotonic() - start_ts < max_wait_seconds:
            await asyncio.sleep(poll_interval)
            now = time.monotonic()

            new_messages = reader.poll_new_messages()
            if new_messages:
                last_activity_ts = now
                for msg in new_messages:
                    messages_sent += 1
                    if on_update is not None:
                        await on_update(msg)

            conv = await self.get_conversation(conv_id)
            state = conv.get("state", {})
            run_state = state.get("runState", "")
            latest_summary = state.get("summary", "") or latest_summary

            if run_state == "RUN_STATE_RUNNING":
                saw_running = True
                last_activity_ts = now
                continue

            if reader.subagent_ids and await self._any_subagent_running(reader.subagent_ids):
                saw_running = True
                last_activity_ts = now
                continue

            # Flush one more time after seeing idle in case transcript just wrote
            trailing_messages = reader.poll_new_messages()
            if trailing_messages:
                last_activity_ts = now
                for msg in trailing_messages:
                    messages_sent += 1
                    if on_update is not None:
                        await on_update(msg)
                continue

            idle_elapsed = now - last_activity_ts
            required_settle = (
                settle_seconds if (saw_running or messages_sent > 0) else settle_seconds * 2
            )
            if idle_elapsed >= required_settle:
                return {
                    "conversation_id": conv_id,
                    "messages_sent": messages_sent,
                    "summary": latest_summary,
                    "subagent_ids": list(reader.subagent_ids),
                    "timed_out": False,
                }

        return {
            "conversation_id": conv_id,
            "messages_sent": messages_sent,
            "summary": latest_summary,
            "subagent_ids": list(reader.subagent_ids),
            "timed_out": True,
        }
