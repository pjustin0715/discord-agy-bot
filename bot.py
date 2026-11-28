"""Discord bot bridging phone commands to the local Antigravity IDE agent."""

from __future__ import annotations

import asyncio
import os
import re
import sys
import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlparse

import discord
from dotenv import load_dotenv

from agy_client import AntigravityClient, AntigravityError
from scheduler import (
    ScheduleParseError,
    ScheduleStore,
    format_job_time,
    format_recurrence,
    parse_schedule_request,
)

load_dotenv(Path(__file__).with_name(".env"))

MODEL_SHORTHANDS = {
    "lite": "flash_lite",
    "flash_lite": "flash_lite",
    "flash": "flash",
    "pro": "pro",
}
MAX_TRACKED_MESSAGES = 100
MAX_OUTBOUND_BYTES = 10 * 1024 * 1024  # ponytail: fixed 10 MB Discord cap; raise if server is boosted
MAX_INBOUND_BYTES = 25 * 1024 * 1024
MAX_FILES_PER_MESSAGE = 10
UPLOADS_DIR = Path(__file__).with_name("discord_uploads")
URL_RE = re.compile(r"https?://[^\s<>)\]`\"']+")
ATTACH_TAG_RE = re.compile(r"\[ATTACH:\s*(.+?)\]", re.IGNORECASE)
MD_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\(([^)]+)\)")
MODEL_PREFIX_RE = re.compile(
    r"^(?:(?P<alias>pro|flash|flash_lite|lite)|model=(?P<custom>[A-Za-z0-9._/-]+))\s*:\s*(?P<rest>.+)$",
    re.IGNORECASE | re.DOTALL,
)


@dataclass(frozen=True)
class ExchangeRecord:
    """Stores a completed Discord prompt/reply pair and extracted URLs for reply targeting."""

    user_prompt: str
    assistant_reply: str
    urls: tuple[str, ...]
    conversation_id: str = ""
    attached_files: tuple[str, ...] = ()


def _normalize_model(raw: str) -> str | None:
    candidate = raw.strip()
    if not candidate or any(ch.isspace() for ch in candidate):
        return None
    return MODEL_SHORTHANDS.get(candidate.lower(), candidate)


def _extract_model_override(prompt: str, default_model: str) -> tuple[str, str]:
    match = MODEL_PREFIX_RE.match(prompt.strip())
    if not match:
        return prompt, default_model
    chosen = match.group("alias") or match.group("custom") or ""
    normalized = _normalize_model(chosen) or default_model
    return match.group("rest").strip(), normalized


def _extract_urls(*texts: str) -> tuple[str, ...]:
    """Return unique HTTP(S) URLs found across texts in first-seen order."""
    seen: set[str] = set()
    urls: list[str] = []
    for text in texts:
        for match in URL_RE.findall(text or ""):
            cleaned = match.rstrip(".,;:!?")
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                urls.append(cleaned)
    return tuple(urls)


def _sanitize_filename(name: str) -> str:
    """Return a safe single filename component for inbound Discord attachments."""
    base = Path(name).name
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", base).strip("._")
    return cleaned or "attachment"


def _resolve_local_path(raw: str) -> Path | None:
    """Resolve a local path or file:// URI, returning None for remote URLs."""
    candidate = raw.strip().strip("`\"'<>")
    if not candidate:
        return None
    lower = candidate.lower()
    if lower.startswith(("http://", "https://", "data:", "mailto:")):
        return None
    if lower.startswith("file://"):
        parsed = urlparse(candidate)
        uri_path = unquote(parsed.path or "")
        if len(uri_path) >= 3 and uri_path[0] == "/" and uri_path[2] == ":":
            uri_path = uri_path[1:]
        elif parsed.netloc:
            uri_path = f"//{parsed.netloc}{uri_path}"
        candidate = uri_path
    if not candidate:
        return None
    try:
        return Path(candidate).expanduser().resolve()
    except OSError:
        return None


def _is_sensitive_path(path: Path) -> bool:
    name = path.name.lower()
    return name == ".env" or name.startswith(".env.")


def _extract_outbound_attachments(
    text: str, *, allow_recordings: bool = False
) -> tuple[str, list[Path], list[str]]:
    """Strip [ATTACH: ...] tags, collect local files/images, and return (text, files, notes)."""
    candidates: list[str] = []

    def _collect_attach(match: re.Match[str]) -> str:
        candidates.append(match.group(1))
        return ""

    def _collect_md_image(match: re.Match[str]) -> str:
        alt, target = match.group(1).strip(), match.group(2)
        if _resolve_local_path(target) is not None:
            candidates.append(target)
            return alt
        return match.group(0)

    cleaned = ATTACH_TAG_RE.sub(_collect_attach, text)
    cleaned = MD_IMAGE_RE.sub(_collect_md_image, cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()

    files: list[Path] = []
    notes: list[str] = []
    seen: set[Path] = set()

    for raw in candidates:
        resolved = _resolve_local_path(raw)
        if resolved is None or resolved in seen:
            continue
        seen.add(resolved)

        if _is_sensitive_path(resolved):
            notes.append(f"Skipped `{resolved.name}` (restricted file).")
            continue
        if not allow_recordings and resolved.name.lower() == "recording.mp4":
            continue
        if not resolved.is_file():
            notes.append(f"Attachment not found: `{resolved.name}`")
            continue
        try:
            size = resolved.stat().st_size
        except OSError:
            notes.append(f"Could not read attachment: `{resolved.name}`")
            continue
        if size > MAX_OUTBOUND_BYTES:
            notes.append(
                f"Skipped `{resolved.name}` ({size / (1024 * 1024):.1f} MB > 10 MB Discord limit)."
            )
            continue
        files.append(resolved)

    return cleaned, files, notes


def _parse_int_env(name: str, required: bool = False) -> int | None:
    raw = os.getenv(name, "").strip()
    if not raw:
        if required:
            raise SystemExit(f"Missing required environment variable: {name}")
        return None
    try:
        return int(raw)
    except ValueError as exc:
        raise SystemExit(f"Environment variable {name} must be an integer, got: {raw!r}") from exc


def _parse_bool_env(name: str, default: bool) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    return default


def chunk_message(text: str, limit: int = 1900) -> list[str]:
    """Split text into Discord-safe chunks without breaking words or lines unnecessarily."""
    cleaned = text.strip()
    if not cleaned:
        return []
    if len(cleaned) <= limit:
        return [cleaned]

    chunks: list[str] = []
    remaining = cleaned
    while len(remaining) > limit:
        split_at = remaining.rfind("\n", 0, limit)
        if split_at <= limit // 3:
            split_at = remaining.rfind(" ", 0, limit)
        if split_at <= 0:
            split_at = limit
        chunks.append(remaining[:split_at].rstrip())
        remaining = remaining[split_at:].lstrip()
    if remaining:
        chunks.append(remaining)
    return chunks


class DiscordAntigravityBot(discord.Client):
    """Single-user Discord client that forwards prompts to Antigravity."""

    def __init__(self) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(intents=intents)

        self.allowed_user_id = _parse_int_env("ALLOWED_USER_ID", required=True)
        self.allowed_channel_id = _parse_int_env("ALLOWED_CHANNEL_ID", required=False)

        self.current_model = _normalize_model(os.getenv("DEFAULT_MODEL", "flash")) or "flash"
        self.learn_mode = _parse_bool_env("LEARN_MODE", default=False)

        parsed_context = _parse_int_env("CONTEXT_TURNS")
        self.context_turns = max(0, 3 if parsed_context is None else parsed_context)

        parsed_followup_window = _parse_int_env("FOLLOWUP_WINDOW_SECONDS")
        self.followup_window_seconds = (
            180 if parsed_followup_window is None else parsed_followup_window
        )

        parsed_wait = _parse_int_env("MAX_WAIT_SECONDS")
        self.max_wait_seconds = max(30, 300 if parsed_wait is None else parsed_wait)

        self.include_recording_links = _parse_bool_env(
            "INCLUDE_RECORDING_LINKS", default=False
        )
        self.auto_archive = _parse_bool_env("AUTO_ARCHIVE", default=True)

        parsed_retention = _parse_int_env("RECORDING_RETENTION_DAYS")
        self.recording_retention_days = (
            7 if parsed_retention is None else parsed_retention
        )

        self.agy = AntigravityClient()
        self.task_lock = asyncio.Lock()
        self.history: deque[tuple[str, str, str, float]] = deque(
            maxlen=max(1, self.context_turns)
        )
        self.message_records: OrderedDict[int, ExchangeRecord] = OrderedDict()
        self.bot_message_ids: set[int] = set()
        self.last_outbound_files: tuple[str, ...] = ()
        self.schedules = ScheduleStore(Path(__file__).with_name("schedules.json"))
        self._scheduler_task: asyncio.Task[None] | None = None

    def _followup_window_label(self) -> str:
        if self.followup_window_seconds == 0:
            return "reply-only"
        if self.followup_window_seconds < 0:
            return "unlimited"
        return f"{self.followup_window_seconds}s"

    async def on_ready(self) -> None:
        missed = self.schedules.reconcile_on_startup(time.time())
        if missed:
            print(f"Startup schedule cleanup: dropped {len(missed)} expired one-shot job(s)")
        scheduled_count = len(self.schedules.list_jobs())

        print(f"Logged into Discord as {self.user} (ID: {self.user.id if self.user else '?'})")
        print(
            f"Authorized user ID: {self.allowed_user_id} | "
            f"Model: {self.current_model} | "
            f"Mode: {'learn' if self.learn_mode else 'normal'} | "
            f"Follow-up window: {self._followup_window_label()} | "
            f"Scheduled jobs: {scheduled_count} | "
            f"Auto-archive: {self.auto_archive} | "
            f"Recording retention: {self.recording_retention_days}d | "
            f"Antigravity LS: {self.agy.ls_address}"
        )
        if self.recording_retention_days > 0:
            deleted, freed = self.agy.cleanup_old_recordings(self.recording_retention_days)
            if deleted:
                print(
                    f"Startup cleanup: removed {deleted} old recording(s) "
                    f"({freed / (1024 * 1024):.1f} MB freed)"
                )
        uploads_deleted = self._cleanup_old_uploads(7)
        if uploads_deleted:
            print(f"Startup cleanup: removed {uploads_deleted} old Discord upload(s)")
        if self._scheduler_task is None or self._scheduler_task.done():
            self._scheduler_task = asyncio.create_task(self._scheduler_loop())

    def _cleanup_old_uploads(self, max_age_days: int = 7) -> int:
        if max_age_days < 0 or not UPLOADS_DIR.exists():
            return 0
        cutoff = time.time() - (0 if max_age_days == 0 else max_age_days * 86400)
        removed = 0
        for path in UPLOADS_DIR.iterdir():
            if not path.is_file():
                continue
            try:
                if max_age_days == 0 or path.stat().st_mtime < cutoff:
                    path.unlink(missing_ok=True)
                    removed += 1
            except OSError:
                continue
        return removed

    async def _save_inbound_attachments(
        self, message: discord.Message
    ) -> tuple[list[Path], list[str]]:
        if not message.attachments:
            return [], []
        UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
        saved: list[Path] = []
        notes: list[str] = []
        for idx, att in enumerate(message.attachments, start=1):
            safe_name = _sanitize_filename(att.filename)
            if att.size and att.size > MAX_INBOUND_BYTES:
                notes.append(
                    f"Skipped `{safe_name}` ({att.size / (1024 * 1024):.1f} MB > 25 MB limit)."
                )
                continue
            dest = UPLOADS_DIR / f"{message.id}_{idx}_{safe_name}"
            try:
                await att.save(dest)
                saved.append(dest)
            except (discord.HTTPException, OSError) as exc:
                notes.append(f"Failed to download `{safe_name}`: {exc}")
        return saved, notes

    async def _react(self, message: discord.Message | None, emoji: str) -> None:
        if message is None:
            return
        try:
            await message.add_reaction(emoji)
        except discord.HTTPException:
            pass

    async def _delayed_cleanup(self, subagent_ids: list[str]) -> None:
        await asyncio.sleep(5)
        self.agy.cleanup_old_recordings(0, subagent_ids=subagent_ids)

    async def close(self) -> None:
        if self._scheduler_task is not None and not self._scheduler_task.done():
            self._scheduler_task.cancel()
            try:
                await self._scheduler_task
            except asyncio.CancelledError:
                pass
        await self.agy.close()
        await super().close()

    def _remember_exchange(
        self,
        user_msg_id: int | None,
        bot_msgs: list[discord.Message],
        record: ExchangeRecord,
    ) -> None:
        if user_msg_id is not None:
            self.message_records[user_msg_id] = record
            self.message_records.move_to_end(user_msg_id)
        for bot_msg in bot_msgs:
            self.bot_message_ids.add(bot_msg.id)
            self.message_records[bot_msg.id] = record
            self.message_records.move_to_end(bot_msg.id)

        while len(self.message_records) > MAX_TRACKED_MESSAGES:
            evicted_id, _ = self.message_records.popitem(last=False)
            self.bot_message_ids.discard(evicted_id)

    async def _resolve_reply_context(
        self, message: discord.Message
    ) -> tuple[bool, ExchangeRecord | None]:
        if not message.reference or not message.reference.message_id:
            return False, None

        ref_id = message.reference.message_id
        if ref_id in self.message_records:
            return (ref_id in self.bot_message_ids), self.message_records[ref_id]

        ref_msg: discord.Message | None = None
        if isinstance(message.reference.resolved, discord.Message):
            ref_msg = message.reference.resolved
        else:
            try:
                ref_msg = await message.channel.fetch_message(ref_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                return False, None

        if ref_msg is None:
            return False, None

        is_bot = self.user is not None and ref_msg.author.id == self.user.id
        content = ref_msg.content.strip()
        record = ExchangeRecord(
            user_prompt="" if is_bot else content,
            assistant_reply=content if is_bot else "",
            urls=_extract_urls(content),
        )
        return is_bot, record

    def _is_triggered(
        self, message: discord.Message, is_reply_to_bot: bool = False
    ) -> tuple[bool, str]:
        stripped = message.content.strip()
        if self.user and self.user in message.mentions:
            stripped = re.sub(rf"<@!?{self.user.id}>", "", message.content).strip()
            return True, stripped

        if isinstance(message.channel, discord.DMChannel):
            return True, stripped

        if self.allowed_channel_id and message.channel.id == self.allowed_channel_id:
            return True, stripped

        if is_reply_to_bot:
            return True, stripped

        return False, ""

    def _recent_history(self, now: float | None = None) -> list[tuple[str, str, str]]:
        if self.context_turns <= 0 or self.followup_window_seconds == 0:
            return []
        if self.followup_window_seconds < 0:
            return [(u, r, cid) for u, r, cid, _ in self.history]
        current = time.monotonic() if now is None else now
        return [
            (u, r, cid)
            for u, r, cid, ts in self.history
            if (current - ts) <= self.followup_window_seconds
        ]

    def _transcript_path(self, conversation_id: str) -> Path:
        return (
            self.agy.brain_dir
            / conversation_id
            / ".system_generated"
            / "logs"
            / "transcript.jsonl"
        )

    def _build_prompt(
        self,
        user_prompt: str,
        reply_record: ExchangeRecord | None = None,
        inbound_files: list[Path] | None = None,
    ) -> str:
        parts = [
            "Context: Sent from the user's phone via Discord. Keep your reply concise and mobile-friendly. "
            "To send local files or images to the user on Discord, include [ATTACH: C:\\full\\path\\to\\file] on its own line. "
            "For software/app projects, follow ponytail; for school assignments/labs, write simple, easy-to-understand step-by-step code (do not make schoolwork overly concise) and use any installed submission/PDF skill if screenshots are requested."
        ]
        if reply_record is not None:
            lines = [
                "Direct follow-up to a specific earlier Discord message the user replied to:"
            ]
            if reply_record.user_prompt:
                u_trim = reply_record.user_prompt[:400] + (
                    "..." if len(reply_record.user_prompt) > 400 else ""
                )
                lines.append(f"- Earlier user request: {u_trim}")
            if reply_record.assistant_reply:
                r_trim = reply_record.assistant_reply[:1200] + (
                    "..." if len(reply_record.assistant_reply) > 1200 else ""
                )
                lines.append(f"- Earlier assistant reply: {r_trim}")
            if reply_record.urls:
                lines.append(
                    "- Relevant URL(s) from that message (reuse directly if continuing the same task): "
                    + ", ".join(reply_record.urls)
                )
            if reply_record.attached_files:
                lines.append(
                    "- Files attached to that message: "
                    + ", ".join(reply_record.attached_files)
                )
            if reply_record.conversation_id:
                lines.append(
                    "- Prior session transcript (read locally for full details/instructions instead of re-scraping Chrome): "
                    f"{self._transcript_path(reply_record.conversation_id)}"
                )
            parts.append("\n".join(lines))
        else:
            recent = self._recent_history()
            if recent:
                lines = [
                    "Recent Discord conversation context (for follow-ups only; read prior transcript locally if full details are needed instead of re-scraping Chrome):"
                ]
                for idx, (prev_user, prev_reply, prev_cid) in enumerate(recent, start=1):
                    u_trim = prev_user[:300] + ("..." if len(prev_user) > 300 else "")
                    r_trim = prev_reply[:600] + ("..." if len(prev_reply) > 600 else "")
                    lines.append(f"{idx}. User: {u_trim}")
                    if r_trim:
                        lines.append(f"   Assistant: {r_trim}")
                    if prev_cid:
                        lines.append(f"   Transcript: {self._transcript_path(prev_cid)}")
                parts.append("\n".join(lines))
            if self.last_outbound_files:
                parts.append(
                    "Most recently sent Discord file(s) (reuse directly if user asks about them): "
                    + ", ".join(self.last_outbound_files)
                )

        if inbound_files:
            file_lines = ["Attached files from Discord (saved locally):"]
            file_lines.extend(f"- {path}" for path in inbound_files)
            parts.append("\n".join(file_lines))

        if self.learn_mode:
            skills_dir = Path.home() / ".gemini" / "config" / "skills"
            parts.append(
                "Learn Mode is ON (browser-focused, low-overhead):\n"
                "- **Skip rule (keep `/learn` cheap):** If no `browser` subagent ran and the task "
                "completed cleanly without retries, errors, or multi-turn detours, skip the audit "
                "completely (zero extra tool calls and no `🧠 Learned:` footer).\n"
                "- **When `browser` subagent ran (or a task hit real friction/retries):**\n"
                "  1. Finish the user's task first.\n"
                "  2. Read the `browser` subagent's `transcript.jsonl` (`logAbsoluteUri` from "
                "`invoke_subagent`) in a single wide read and audit for (1) TOKEN USAGE (highest "
                "priority), (2) SPEED, and (3) EFFICIENCY: check `input_tokens`/`cache_read_tokens`/"
                "`output_tokens`, redundant snapshots/screenshots, sliced `read_file` calls on "
                "truncated snapshots, unbatched `select_page`+`navigate_page` or `fill`+`press_key`, "
                "blind search/scroll loops replaceable by a direct URL, `wait_for` timeouts, and "
                "denied tool calls.\n"
                f"  3. Maintain `{skills_dir}/fast-browser-navigation/` using a split layout so token "
                "cost stays tiny as sites grow (never create separate top-level skills per website):\n"
                "     - Keep `SKILL.md` strictly for cross-site browser rules + a 1-line `## Site "
                "Playbooks Index` (bootstrap `SKILL.md` with concise YAML frontmatter if absent).\n"
                "     - Put all site-specific direct URLs, selectors, login flows, and UI quirks in "
                "`references/<site>.md` (update existing `<site>.md`, or create a new lowercase "
                "`references/<site>.md` and add `<site>` to `SKILL.md`'s frontmatter `current slugs:` "
                "list and `## Site Playbooks Index` so `SKILL.md` + `references/<site>.md` can be "
                "read in parallel in one turn).\n"
                "     - Keep notes terse; if execution was already optimal with nothing reusable "
                "learned, skip file edits.\n"
                "  4. End your reply with a short `🧠 Learned:` note (1-2 bullets: token/turn waste "
                "found and skill updated, or `already optimal`)."
            )

        parts.append(f"User request:\n{user_prompt}")
        return "\n\n".join(parts)

    async def _send_chunks(
        self,
        target: discord.abc.Messageable,
        text: str,
        files: list[Path] | None = None,
    ) -> list[discord.Message]:
        sent_messages: list[discord.Message] = []
        chunks = chunk_message(text)
        batches = [
            files[i : i + MAX_FILES_PER_MESSAGE]
            for i in range(0, len(files), MAX_FILES_PER_MESSAGE)
        ] if files else []

        async def _send_with_files(body: str | None, batch: list[Path]) -> None:
            discord_files = [discord.File(p) for p in batch]
            try:
                sent_messages.append(
                    await target.send(content=body, files=discord_files)
                )
            except discord.HTTPException as exc:
                for df in discord_files:
                    df.close()
                if body:
                    sent_messages.append(await target.send(body))
                sent_messages.append(
                    await target.send(f"Failed to attach file(s) to Discord: {exc}")
                )

        if not chunks:
            for batch in batches:
                await _send_with_files(None, batch)
            return sent_messages

        for idx, chunk in enumerate(chunks):
            is_last = idx == len(chunks) - 1
            if is_last and batches:
                await _send_with_files(chunk, batches[0])
            else:
                sent_messages.append(await target.send(chunk))

        for extra_batch in batches[1:]:
            await _send_with_files(None, extra_batch)

        return sent_messages

    def _reply_context_to_record(
        self, reply_context: dict[str, object] | None
    ) -> ExchangeRecord | None:
        if not reply_context:
            return None
        raw_urls = reply_context.get("urls")
        urls = tuple(str(u) for u in raw_urls) if isinstance(raw_urls, list) else ()
        raw_files = reply_context.get("attached_files")
        attached = tuple(str(f) for f in raw_files) if isinstance(raw_files, list) else ()
        return ExchangeRecord(
            user_prompt=str(reply_context.get("user_prompt", "")),
            assistant_reply=str(reply_context.get("assistant_reply", "")),
            urls=urls,
            conversation_id=str(reply_context.get("conversation_id", "")),
            attached_files=attached,
        )

    async def _handle_schedule_command(
        self,
        message: discord.Message,
        arg: str,
        reply_record: ExchangeRecord | None = None,
        inbound_files: list[Path] | None = None,
    ) -> None:
        trimmed = arg.strip()
        lower = trimmed.lower()

        if not trimmed or lower == "list":
            jobs = self.schedules.list_jobs()
            if not jobs:
                await message.channel.send(
                    "No scheduled tasks.\n"
                    "Try: `/schedule play this yt video at 8am`, "
                    "`/schedule in 30m check inbox`, or "
                    "`/schedule every day at 8am check calendar` "
                    "(or `!schedule ...`)."
                )
                return

            lines = ["**Scheduled Tasks**"]
            for job in jobs:
                tag = format_recurrence(job.recurrence)
                when = format_job_time(job.run_at)
                preview = job.prompt.replace("\n", " ")[:80]
                lines.append(f"- `{job.id}` [{tag}] **{when}** — {preview}")
            await self._send_chunks(message.channel, "\n".join(lines))
            return

        cancel_match = re.match(r"^(?:cancel|del|delete|remove)\s+(.+)$", trimmed, re.IGNORECASE)
        if cancel_match:
            target = cancel_match.group(1).strip()
            if target.lower() == "all":
                count = self.schedules.cancel_all()
                await message.channel.send(f"Cancelled `{count}` scheduled task(s).")
                return
            removed = self.schedules.cancel(target)
            if removed is None:
                await message.channel.send(f"No scheduled task found with ID `{target}`.")
            else:
                await message.channel.send(
                    f"Cancelled scheduled task `{removed.id}`: {removed.prompt[:90]}"
                )
            return

        try:
            parsed = parse_schedule_request(trimmed)
        except ScheduleParseError as exc:
            await message.channel.send(
                f"{exc}\n"
                "Examples: `/schedule play this yt video at 8am`, "
                "`/schedule in 30m check inbox`, "
                "`/schedule every weekday at 9am check mail`, "
                "`/schedule list`, `/schedule cancel <id|all>`"
            )
            return

        scheduled_prompt = parsed.prompt
        if inbound_files:
            files_block = "\n".join(f"- {p}" for p in inbound_files)
            scheduled_prompt = f"{scheduled_prompt}\n\nAttached files from Discord (saved locally):\n{files_block}"

        reply_ctx_dict: dict[str, object] | None = None
        if reply_record is not None:
            reply_ctx_dict = {
                "user_prompt": reply_record.user_prompt,
                "assistant_reply": reply_record.assistant_reply,
                "urls": list(reply_record.urls),
                "conversation_id": reply_record.conversation_id,
                "attached_files": list(reply_record.attached_files),
            }

        job = self.schedules.add(
            prompt=scheduled_prompt,
            channel_id=message.channel.id,
            user_id=message.author.id,
            run_at=parsed.run_at,
            recurrence=parsed.recurrence,
            time_of_day=parsed.time_of_day,
            reply_context=reply_ctx_dict,
        )
        when = format_job_time(job.run_at)
        cadence_label = (
            f" ({format_recurrence(job.recurrence)})" if job.recurrence else ""
        )
        ctx_note = " (with replied message context)" if reply_ctx_dict else ""
        await message.channel.send(
            f"Scheduled `{job.id}`{cadence_label} for **{when}**{ctx_note}:\n"
            f"> {parsed.prompt}"
        )

    async def _handle_command(
        self,
        message: discord.Message,
        content: str,
        reply_record: ExchangeRecord | None = None,
        inbound_files: list[Path] | None = None,
    ) -> bool:
        if not content.startswith(("!", "/")):
            return False

        parts = content.split(maxsplit=1)
        raw_cmd = parts[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""

        if raw_cmd in {"/schedule", "!schedule"}:
            await self._handle_schedule_command(
                message, arg, reply_record=reply_record, inbound_files=inbound_files
            )
            return True

        if raw_cmd in {"/schedules", "!schedules"}:
            await self._handle_schedule_command(message, "list", reply_record=reply_record)
            return True

        if raw_cmd in {"/learn", "!learn"}:
            arg_low = arg.lower()
            if not arg_low:
                self.learn_mode = not self.learn_mode
            elif arg_low in {"on", "true", "1", "enable"}:
                self.learn_mode = True
            elif arg_low in {"off", "false", "0", "disable"}:
                self.learn_mode = False
            elif arg_low == "status":
                state = "Learn (`ON`)" if self.learn_mode else "Normal (`OFF`)"
                await message.channel.send(f"Current mode: **{state}**. Send `/learn` alone to toggle.")
                return True
            elif raw_cmd == "!learn":
                await message.channel.send("Usage: `/learn` (toggle mode) or `/learn <on|off|status>`.")
                return True
            else:
                return False

            if self.learn_mode:
                await message.channel.send(
                    "🧠 **Mode: Learn (`ON`)** — Browser subagent tasks (and tasks that hit retries/friction) "
                    "will audit `transcript.jsonl` for token/turn waste and update browser/site skills; "
                    "simple non-browser tasks skip the audit to stay cheap. Send `/learn` again for Normal mode."
                )
            else:
                await message.channel.send(
                    "⚡ **Mode: Normal (`OFF`)** — Post-task skill analysis disabled to save usage; "
                    "existing learned skills stay active. Send `/learn` to re-enable."
                )
            return True

        if not raw_cmd.startswith("!"):
            return False

        cmd = raw_cmd

        if cmd == "!help":
            await message.channel.send(
                "**Discord → Antigravity Commands**\n"
                "- `!status` — Check Antigravity connection, model, and queue state\n"
                "- `!model <flash_lite|flash|pro|model_id>` — Switch default model (or prefix one message with `pro: ...` / `model=<id>: ...`)\n"
                "- `/learn` — Toggle Learn mode (audits browser subagent tasks for token/speed gains & updates skills; skips simple tasks) vs Normal mode\n"
                "- `/schedule <task + time>` — Schedule a task (e.g. `/schedule play this yt video at 8am`, `/schedule in 30m ...`, `/schedule every day at 8am ...`); `!schedule` also works\n"
                "- `/schedule list` | `/schedule cancel <id|all>` — View or cancel scheduled tasks\n"
                "- `!recent` — Show the 5 latest `discord`-tagged Antigravity sessions\n"
                "- `!cleanup [all]` — Archive Discord sessions and purge old recordings (`all` deletes all recordings)\n"
                "- `!clear` — Clear rolling follow-up context\n"
                "- `!help` — Show this help\n"
                "Tip: Swipe-reply to any bot message to target that exchange & its URLs directly, or attach files/images."
            )
            return True

        if cmd == "!clear":
            self.history.clear()
            await message.channel.send("Cleared rolling Discord follow-up context.")
            return True

        if cmd == "!model":
            normalized = _normalize_model(arg)
            if not normalized:
                await message.channel.send(
                    "Usage: `!model <flash_lite|flash|pro|model_id>` (e.g. `!model pro`)."
                )
                return True
            self.current_model = normalized
            await message.channel.send(f"Switched Antigravity model to `{self.current_model}`.")
            return True

        if cmd == "!status":
            try:
                await self.agy.list_conversations(page_size=1)
                conn_status = f"Connected (`{self.agy.ls_address}`)"
            except AntigravityError as exc:
                conn_status = f"Disconnected ({exc})"

            retention_label = (
                "disabled"
                if self.recording_retention_days < 0
                else (
                    "immediate"
                    if self.recording_retention_days == 0
                    else f"{self.recording_retention_days}d"
                )
            )
            recent_count = len(self._recent_history())
            scheduled_count = len(self.schedules.list_jobs())
            await message.channel.send(
                f"**Status:** {conn_status}\n"
                f"**Model:** `{self.current_model}` | **Mode:** `{'Learn (ON)' if self.learn_mode else 'Normal'}`\n"
                f"**Task running:** `{self.task_lock.locked()}` | **Scheduled jobs:** `{scheduled_count}`\n"
                f"**Active context turns:** `{recent_count}/{self.context_turns}` (window: `{self._followup_window_label()}`)\n"
                f"**Auto-archive:** `{self.auto_archive}` | **Recording retention:** `{retention_label}`"
            )
            return True

        if cmd == "!cleanup":
            clean_all = arg.lower() == "all"
            archived_count = 0
            try:
                convs = await self.agy.list_conversations(tags=["discord"], page_size=100)
                for conv in convs:
                    cid = conv.get("id")
                    if cid and conv.get("state", {}).get("runState") != "RUN_STATE_RUNNING":
                        try:
                            await self.agy.archive_conversation(str(cid), archived=True)
                            archived_count += 1
                        except AntigravityError:
                            continue
            except AntigravityError as exc:
                await message.channel.send(f"Failed while archiving conversations: {exc}")
                return True

            if clean_all:
                deleted, freed = self.agy.cleanup_old_recordings(0)
                uploads_deleted = self._cleanup_old_uploads(0)
            elif self.recording_retention_days >= 0:
                deleted, freed = self.agy.cleanup_old_recordings(self.recording_retention_days)
                uploads_deleted = self._cleanup_old_uploads(self.recording_retention_days)
            else:
                deleted, freed, uploads_deleted = 0, 0, 0

            await message.channel.send(
                f"Cleanup complete: archived `{archived_count}` Discord session(s), "
                f"deleted `{deleted}` recording(s) (`{freed / (1024 * 1024):.1f} MB` freed), "
                f"`{uploads_deleted}` upload(s)."
            )
            return True

        if cmd == "!recent":
            try:
                convs = await self.agy.list_conversations(tags=["discord"], page_size=5)
            except AntigravityError as exc:
                await message.channel.send(f"Failed to list conversations: {exc}")
                return True

            if not convs:
                await message.channel.send("No `discord`-tagged Antigravity conversations found.")
                return True

            lines = ["**Recent Discord → Antigravity Sessions**"]
            for conv in convs:
                cid = str(conv.get("id", ""))[:8]
                ann = conv.get("annotations", {})
                st = conv.get("state", {})
                title = ann.get("title") or st.get("summary") or "(untitled)"
                run_state = st.get("runState", "UNKNOWN").replace("RUN_STATE_", "")
                lines.append(f"- `{cid}` [{run_state}] {title[:90]}")
            await self._send_chunks(message.channel, "\n".join(lines))
            return True

        return False

    async def _run_and_reply(
        self,
        channel: discord.abc.Messageable,
        prompt: str,
        *,
        source_message: discord.Message | None = None,
        reply_record: ExchangeRecord | None = None,
        inbound_files: list[Path] | None = None,
        title_prefix: str = "Discord",
    ) -> None:
        async with self.task_lock:
            await self._react(source_message, "⏳")

            collected_replies: list[str] = []
            sent_bot_messages: list[discord.Message] = []
            sent_file_paths: list[str] = []

            async def on_update(reply_text: str) -> None:
                cleaned_text, files, notes = _extract_outbound_attachments(
                    reply_text, allow_recordings=self.include_recording_links
                )
                for p in files:
                    sp = str(p)
                    if sp not in sent_file_paths:
                        sent_file_paths.append(sp)
                if notes:
                    note_block = "\n".join(notes)
                    display_text = f"{cleaned_text}\n\n{note_block}".strip() if cleaned_text else note_block
                else:
                    display_text = cleaned_text

                collected_replies.append(display_text or reply_text)
                sent_bot_messages.extend(
                    await self._send_chunks(channel, display_text, files=files)
                )

            clean_prompt, run_model = _extract_model_override(prompt, self.current_model)
            short_title = clean_prompt.replace("\n", " ")[:60]
            title = f"{title_prefix}: {short_title}"
            full_prompt = self._build_prompt(
                clean_prompt, reply_record=reply_record, inbound_files=inbound_files
            )

            try:
                async with channel.typing():
                    result = await self.agy.run_task(
                        prompt_text=full_prompt,
                        title=title,
                        model=run_model,
                        on_update=on_update,
                        max_wait_seconds=self.max_wait_seconds,
                        include_recording_links=self.include_recording_links,
                    )
            except Exception as exc:
                await self._react(source_message, "❌")
                await self._send_chunks(channel, f"Error running Antigravity task: {exc}")
                return

            if result["timed_out"]:
                await self._react(source_message, "❌")
                await channel.send(
                    f"Timed out after {self.max_wait_seconds}s waiting for completion. "
                    f"Inspect session `{result['conversation_id']}` in the Antigravity sidebar."
                )
            elif result["messages_sent"] == 0:
                await self._react(source_message, "❌")
                summary = result.get("summary") or "No assistant output captured."
                await channel.send(
                    f"Finished (`{result['conversation_id']}`), but no reply text was found.\n"
                    f"Summary: {summary}"
                )
            else:
                await self._react(source_message, "✅")
                combined_reply = "\n\n".join(collected_replies)
                conv_id = str(result["conversation_id"])
                now = time.monotonic()
                if self.context_turns > 0:
                    self.history.append((clean_prompt, combined_reply, conv_id, now))
                attached_tuple = tuple(sent_file_paths)
                if attached_tuple:
                    self.last_outbound_files = attached_tuple
                anchor_id = source_message.id if source_message is not None else None
                if anchor_id is not None or sent_bot_messages:
                    self._remember_exchange(
                        anchor_id,
                        sent_bot_messages,
                        ExchangeRecord(
                            user_prompt=clean_prompt,
                            assistant_reply=combined_reply,
                            urls=_extract_urls(clean_prompt, combined_reply),
                            conversation_id=conv_id,
                            attached_files=attached_tuple,
                        ),
                    )
                if self.auto_archive:
                    try:
                        await self.agy.archive_conversation(
                            result["conversation_id"], archived=True
                        )
                    except AntigravityError:
                        pass
                subagent_ids = result.get("subagent_ids") or []
                if self.recording_retention_days == 0 and subagent_ids:
                    asyncio.create_task(self._delayed_cleanup(subagent_ids))
                elif self.recording_retention_days > 0:
                    self.agy.cleanup_old_recordings(self.recording_retention_days)

    async def _scheduler_loop(self) -> None:
        while not self.is_closed():
            try:
                due_jobs = self.schedules.pop_due(time.time())
                for job in due_jobs:
                    channel = self.get_channel(job.channel_id)
                    if channel is None:
                        try:
                            channel = await self.fetch_channel(job.channel_id)
                        except (discord.NotFound, discord.Forbidden, discord.HTTPException) as exc:
                            print(f"Scheduled job {job.id} could not resolve channel {job.channel_id}: {exc}")
                            continue
                    if not isinstance(channel, discord.abc.Messageable):
                        continue

                    await channel.send(
                        f"⏰ Running scheduled task `{job.id}`: {job.prompt[:120]}"
                    )
                    reply_record = self._reply_context_to_record(job.reply_context)
                    await self._run_and_reply(
                        channel,
                        job.prompt,
                        reply_record=reply_record,
                        title_prefix="Scheduled",
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                print(f"Scheduler loop error: {exc}", file=sys.stderr)

            await asyncio.sleep(2)

    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot:
            return
        if message.author.id != self.allowed_user_id:
            return

        is_reply_to_bot, reply_record = await self._resolve_reply_context(message)
        triggered, prompt = self._is_triggered(
            message, is_reply_to_bot=is_reply_to_bot
        )
        if not triggered or (not prompt and not message.attachments):
            return

        saved_files, upload_notes = await self._save_inbound_attachments(message)
        if upload_notes:
            await self._send_chunks(message.channel, "\n".join(upload_notes))
        if not prompt and not saved_files:
            return
        effective_prompt = prompt or "Inspect the attached file(s)."

        if await self._handle_command(
            message, effective_prompt, reply_record=reply_record, inbound_files=saved_files
        ):
            return

        if self.task_lock.locked():
            await message.channel.send("Queued behind the current Antigravity task...")

        await self._run_and_reply(
            message.channel,
            effective_prompt,
            source_message=message,
            reply_record=reply_record,
            inbound_files=saved_files,
            title_prefix="Discord",
        )


def main() -> None:
    token = os.getenv("DISCORD_BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit("Missing DISCORD_BOT_TOKEN in .env")

    ls_addr = os.getenv("ANTIGRAVITY_LS_ADDRESS", "").strip()
    csrf = os.getenv("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if not ls_addr or not csrf:
        print(
            "ERROR: ANTIGRAVITY_LS_ADDRESS / ANTIGRAVITY_CSRF_TOKEN are not set.\n"
            "Open this folder in Antigravity and ask Antigravity to run `python bot.py` "
            "as a background task so it inherits the running IDE server credentials.",
            file=sys.stderr,
        )
        raise SystemExit(1)

    bot = DiscordAntigravityBot()
    bot.run(token)


if __name__ == "__main__":
    main()
