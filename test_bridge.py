"""Minimal self-check for scheduler, reply context, and Discord attachment handling."""

from __future__ import annotations

import asyncio
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import bot
import scheduler


def run_scheduler_checks() -> None:
    tz = timezone(timedelta(hours=8))
    base_3am = datetime(2026, 11, 27, 3, 18, tzinfo=tz)
    base_10am = datetime(2026, 11, 27, 10, 0, tzinfo=tz)

    p1 = scheduler.parse_schedule_request("play this yt video at 8am", now=base_3am)
    assert p1.prompt == "play this yt video"
    assert datetime.fromtimestamp(p1.run_at, tz=tz) == datetime(2026, 11, 27, 8, 0, tzinfo=tz)

    p2 = scheduler.parse_schedule_request("play this yt video at 8am", now=base_10am)
    assert datetime.fromtimestamp(p2.run_at, tz=tz) == datetime(2026, 11, 28, 8, 0, tzinfo=tz)

    p3 = scheduler.parse_schedule_request("play https://youtu.be/dQw4w9WgXcQ at 8:30am", now=base_3am)
    assert p3.prompt == "play https://youtu.be/dQw4w9WgXcQ"

    p4 = scheduler.parse_schedule_request("every weekday at 9am check mail", now=base_10am)
    assert p4.recurrence == "weekdays"
    assert datetime.fromtimestamp(p4.run_at, tz=tz) == datetime(2026, 11, 30, 9, 0, tzinfo=tz)

    for bad in ["", "at 8am", "today at 8am", "tomorrow at 8am", "8am", "in 30m", "play jazz"]:
        try:
            scheduler.parse_schedule_request(bad, now=base_3am)
            raise AssertionError(f"Expected ScheduleParseError for {bad!r}")
        except scheduler.ScheduleParseError:
            pass

    with tempfile.TemporaryDirectory() as tmpdir:
        store = scheduler.ScheduleStore(Path(tmpdir) / "schedules.json")
        j1 = store.add(prompt="one shot", channel_id=1, user_id=2, run_at=base_3am.timestamp() + 60)
        j2 = store.add(
            prompt="daily",
            channel_id=1,
            user_id=2,
            run_at=base_3am.timestamp() + 30,
            recurrence="daily",
            time_of_day=(8, 0),
        )
        reloaded = scheduler.ScheduleStore(Path(tmpdir) / "schedules.json")
        assert [j.id for j in reloaded.list_jobs()] == [j2.id, j1.id]
        due = reloaded.pop_due(base_3am.timestamp() + 65)
        assert len(due) == 2
        assert [j.id for j in reloaded.list_jobs()] == [j2.id]


async def run_bot_checks() -> None:
    assert bot._sanitize_filename("../../evil<name>.png") == "evil_name_.png"
    assert bot._extract_urls("See https://youtu.be/abc, and https://youtu.be/abc.") == (
        "https://youtu.be/abc",
    )

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        img = tmp / "chart.png"
        img.write_bytes(b"png-bytes")
        pdf = tmp / "notes.pdf"
        pdf.write_bytes(b"pdf-bytes")
        rec = tmp / "recording.mp4"
        rec.write_bytes(b"mp4-bytes")
        env_file = tmp / ".env"
        env_file.write_text("SECRET=1", encoding="utf-8")
        big_file = tmp / "big.bin"
        big_file.write_bytes(b"0" * (bot.MAX_OUTBOUND_BYTES + 1))

        reply = (
            "Here is the chart.\n"
            f"[ATTACH: {pdf}]\n"
            f"![chart]({img.resolve().as_uri()})\n"
            f"[ATTACH: {rec}]\n"
            f"[ATTACH: {env_file}]\n"
            f"[ATTACH: {big_file}]\n"
            "![remote](https://example.com/a.png)"
        )
        cleaned, files, notes = bot._extract_outbound_attachments(reply, allow_recordings=False)
        assert files == [pdf.resolve(), img.resolve()], f"Unexpected files: {files}"
        assert "[ATTACH:" not in cleaned and "https://example.com/a.png" in cleaned
        assert any(".env" in n for n in notes)
        assert any("10 MB" in n for n in notes)
        assert not any("recording.mp4" in n for n in notes)

        _, rec_files, _ = bot._extract_outbound_attachments(
            f"[ATTACH: {rec}]", allow_recordings=True
        )
        assert rec_files == [rec.resolve()]

    client = bot.DiscordAntigravityBot()
    now = time.monotonic()
    client.history.append(("old", "old a", "cid-old", now - 500))
    client.history.append(("fresh", "fresh a", "cid-fresh", now - 10))
    client.last_outbound_files = ("C:\\tmp\\report.pdf", "C:\\tmp\\lab.py")
    prompt = client._build_prompt("check this", inbound_files=[Path("C:/tmp/photo.png")])
    assert "fresh" in prompt and "old a" not in prompt
    assert "cid-fresh" in prompt and "transcript.jsonl" in prompt
    assert "report.pdf" in prompt
    assert "photo.png" in prompt and "[ATTACH:" in prompt and "ponytail" in prompt

    reply_rec = bot.ExchangeRecord(
        user_prompt="do assignment",
        assistant_reply="done",
        urls=("https://example.com/assignments/1",),
        conversation_id="cid-reply",
        attached_files=("C:\\tmp\\activity_selection.pdf",),
    )
    reply_prompt = client._build_prompt("show instructions", reply_record=reply_rec)
    assert "cid-reply" in reply_prompt and "transcript.jsonl" in reply_prompt
    assert "activity_selection.pdf" in reply_prompt

    assert bot._extract_model_override("pro: solve this", "flash") == ("solve this", "pro")
    assert bot._extract_model_override("lite: quick check", "flash") == ("quick check", "flash_lite")
    assert bot._extract_model_override("model=gemini-custom: run", "flash") == ("run", "gemini-custom")
    assert bot._extract_model_override("normal prompt", "flash") == ("normal prompt", "flash")

    fake_msg = SimpleNamespace(channel=SimpleNamespace(id=999), content="next", mentions=[])
    assert client._is_triggered(fake_msg, is_reply_to_bot=False) == (False, "")
    assert client._is_triggered(fake_msg, is_reply_to_bot=True) == (True, "next")

    assert client.learn_mode is False and "Learn Mode is ON" not in prompt
    sent_texts: list[str] = []

    async def _fake_send(text: str) -> None:
        sent_texts.append(text)

    cmd_msg = SimpleNamespace(channel=SimpleNamespace(send=_fake_send))
    assert await client._handle_command(cmd_msg, "/learn") is True
    assert client.learn_mode is True and "Mode: Learn" in sent_texts[-1]
    learn_prompt = client._build_prompt("do task")
    assert "Learn Mode is ON" in learn_prompt and "TOKEN USAGE" in learn_prompt and "transcript.jsonl" in learn_prompt
    assert "browser" in learn_prompt and "skip the audit" in learn_prompt and "references/<site>.md" in learn_prompt

    assert await client._handle_command(cmd_msg, "/learn") is True
    assert client.learn_mode is False and "Mode: Normal" in sent_texts[-1]
    assert await client._handle_command(cmd_msg, "/learn remember this specific preference") is False
    assert client.learn_mode is False

    await client.agy.close()


if __name__ == "__main__":
    run_scheduler_checks()
    asyncio.run(run_bot_checks())
    print("ALL_BRIDGE_CHECKS_PASSED")
