"""Diamonds campaign batch F4 (chat / bridge) regression tests.

Issues: 83, 85, 416, 521, 987, 1040, 890, 513, 520.
(#1025 is already fixed in this tree — not touched here.)
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from brain.bridge.chat import ChatMessage, ChatResponse, TextDelta, StreamDone, ToolCall


# ── #520: daemon_state sentence truncation ──────────────────────────────────


def test_520_early_terminator_does_not_cut_summary_to_two_chars():
    from brain.engines.daemon_state import _truncate_at_sentence

    text = "A. " + "x" * 1500
    out = _truncate_at_sentence(text, 1500)
    assert len(out) > 750, f"summary cut to {len(out)} chars: {out[:20]!r}"


def test_520_late_sentence_boundary_still_used():
    from brain.engines.daemon_state import _truncate_at_sentence

    text = ("word " * 100) + "Done here. " + ("tail " * 200)
    out = _truncate_at_sentence(text, 600)
    assert out.endswith("Done here.")
    assert len(out) <= 600


# ── #85: interior-continuity block truncation ───────────────────────────────


def _trace_store(tmp_path: Path):
    from brain.memory.store import MemoryStore
    from brain.monologue.trace import write_trace_memory

    store = MemoryStore(tmp_path / "memories.db")
    return store, write_trace_memory


def test_85_nonlive_block_keeps_whole_notes_never_midword(tmp_path: Path):
    from brain.monologue.ambient import build_interior_continuity_block

    store, write_trace = _trace_store(tmp_path)
    try:
        notes = ["alpha " * 40 + f"note{i}" for i in range(4)]  # ~245 chars each
        for n in notes:
            write_trace(store, n, feed_digest="d", persona_dir=None)
        block = build_interior_continuity_block(store, limit=5, char_cap=400)
        body_lines = block.splitlines()[:-1]  # last line is the privacy footer
        assert body_lines, "expected a non-empty block"
        for line in body_lines[1:]:
            assert line.startswith("· ")
            # Every rendered note line must be a COMPLETE note, never a slice.
            assert line[2:] in notes, f"note cut mid-word/mid-note: {line[:60]!r}…"
    finally:
        store.close()


def test_85_single_oversize_note_cut_at_word_boundary(tmp_path: Path):
    from brain.monologue.ambient import build_interior_continuity_block

    store, write_trace = _trace_store(tmp_path)
    try:
        words = [f"w{i:03d}" for i in range(300)]
        write_trace(store, " ".join(words), feed_digest="d", persona_dir=None)
        block = build_interior_continuity_block(store, limit=5, char_cap=300)
        body = "\n".join(block.splitlines()[:-1])
        assert len(body) <= 300
        note_part = body.split("\n", 1)[1].removeprefix("· ").rstrip("…")
        last_token = note_part.split()[-1]
        assert last_token in words, f"cut mid-word: last token {last_token!r}"
    finally:
        store.close()


# ── #513: recovering flag reads <session_id>.jsonl files ────────────────────


def test_513_recovering_true_for_orphan_jsonl_file(tmp_path: Path):
    from brain.bridge.persona_state import _is_recovering
    from brain.chat.session import reset_registry

    persona_dir = tmp_path / "nell"
    ac = persona_dir / "active_conversations"
    ac.mkdir(parents=True)
    (ac / "orphan-from-prev-run.jsonl").write_text('{"speaker":"user","text":"hi"}\n', encoding="utf-8")
    reset_registry()
    try:
        assert _is_recovering(persona_dir) is True
    finally:
        reset_registry()


def test_513_recovering_false_when_only_live_jsonl_file(tmp_path: Path):
    from brain.bridge.persona_state import _is_recovering
    from brain.chat.session import create_session, reset_registry

    persona_dir = tmp_path / "nell"
    ac = persona_dir / "active_conversations"
    ac.mkdir(parents=True)
    reset_registry()
    try:
        sess = create_session(persona_name="nell")
        (ac / f"{sess.session_id}.jsonl").write_text('{"speaker":"user","text":"hi"}\n', encoding="utf-8")
        assert _is_recovering(persona_dir) is False
    finally:
        reset_registry()


# ── #1040: streamed reply must not lose StreamDone final content ────────────


class _FakeStreamProvider:
    chat_stream_speaks_events = True

    def __init__(self, events):
        self._events = events

    def name(self):
        return "fake-stream"

    def chat_stream(self, messages, *, tools=None, options=None):
        yield from self._events


def _drive_proxy(provider) -> tuple[Any, list[str]]:
    from brain.bridge.server import _StreamingProxy, _end_chunk_stream

    async def _run():
        q: asyncio.Queue = asyncio.Queue()
        loop = asyncio.get_running_loop()
        proxy = _StreamingProxy(provider, q, loop)

        async def _runner():
            try:
                return await asyncio.to_thread(
                    proxy.chat, [ChatMessage(role="user", content="hi")]
                )
            finally:
                _end_chunk_stream(loop, q)

        task = asyncio.create_task(_runner())
        chunks: list[str] = []
        while True:
            item = await q.get()
            if item is None:
                break
            chunks.append(item)
        return await task, chunks

    return asyncio.run(_run())


def test_1040_final_content_extending_deltas_is_not_lost():
    provider = _FakeStreamProvider([
        TextDelta(text=""),
        TextDelta(text="Hello"),
        StreamDone(content="Hello\n\n[work-limit note]", metadata={}),
    ])
    resp, chunks = _drive_proxy(provider)
    assert resp.content == "Hello\n\n[work-limit note]"
    assert "".join(chunks) == "Hello\n\n[work-limit note]"


def test_1040_final_content_equal_to_deltas_not_duplicated():
    provider = _FakeStreamProvider([
        TextDelta(text="Hello"),
        StreamDone(content="Hello", metadata={}),
    ])
    resp, chunks = _drive_proxy(provider)
    assert resp.content == "Hello"
    assert "".join(chunks) == "Hello"


# ── #890: damaged settings file must not silently fall back to Claude ───────


def test_890_damaged_config_no_backup_does_not_return_claude(tmp_path: Path):
    import pytest

    from brain.bridge.model_tier import _provider_kind

    persona_dir = tmp_path / "nell"
    persona_dir.mkdir()
    (persona_dir / "persona_config.json").write_text("{not json at all", encoding="utf-8")
    with pytest.raises(Exception):
        _provider_kind(persona_dir)


def test_890_unknown_provider_value_is_surfaced_not_defaulted(tmp_path: Path):
    import pytest

    from brain.bridge.model_tier import _provider_kind

    persona_dir = tmp_path / "nell"
    persona_dir.mkdir()
    (persona_dir / "persona_config.json").write_text('{"provider": "bogus-thing"}', encoding="utf-8")
    with pytest.raises(Exception):
        _provider_kind(persona_dir)


def test_890_valid_local_provider_and_missing_file_still_work(tmp_path: Path):
    from brain.bridge.model_tier import _provider_kind

    persona_dir = tmp_path / "nell"
    persona_dir.mkdir()
    (persona_dir / "persona_config.json").write_text('{"provider": "ollama"}', encoding="utf-8")
    assert _provider_kind(persona_dir) == "ollama"
    empty_dir = tmp_path / "fresh"
    empty_dir.mkdir()
    assert _provider_kind(empty_dir) == "claude-cli"  # no file = default kind (documented)


# ── #416: Sonnet-5 monologue directive uses the softer framing ──────────────


def test_416_sonnet5_frame_drops_head_extraction_wording():
    from brain.chat.monologue_prompts import build_monologue_frame

    frame = build_monologue_frame(
        persona_name="Nell", emotion_summary="", voice_excerpt="",
        soul_hints=(), narrative_hints=(), model="claude-sonnet-5",
    )
    assert "record_monologue" in frame  # the tool is still offered
    assert "running through" not in frame
    assert "before responding" not in frame.lower()


def test_416_default_frame_keeps_original_directive():
    from brain.chat.monologue_prompts import build_monologue_frame

    frame = build_monologue_frame(
        persona_name="Nell", emotion_summary="", voice_excerpt="",
        soul_hints=(), narrative_hints=(), model="claude-opus-5",
    )
    assert "running through" in frame


def test_416_is_sonnet5_model_helper():
    from brain.chat.monologue_prompts import _is_sonnet5

    assert _is_sonnet5("claude-sonnet-5")
    assert _is_sonnet5("sonnet")
    assert not _is_sonnet5("claude-opus-5")
    assert not _is_sonnet5(None)


# ── #83: substantive turn with empty tools[] gets one monologue re-prompt ───


class _NoMonologueProvider:
    """First call: plain reply, no tool calls. Re-prompt call (tools narrowed
    to record_monologue only): returns the monologue as a dispatched invocation."""

    def __init__(self):
        self.calls: list[list[str]] = []

    def name(self):
        return "no-monologue"

    def generate(self, prompt, *, system=None):
        return "{}"

    def chat(self, messages, *, tools=None, options=None):
        names = [t["function"]["name"] for t in (tools or [])]
        self.calls.append(names)
        if names == ["record_monologue"]:
            return ChatResponse(
                content="",
                tool_calls=(),
                raw=None,
                dispatched_invocations=(
                    {"name": "record_monologue", "arguments": {},
                     "monologue_text": "drifting about the harbour lights",
                     "result_summary": "ok"},
                ),
            )
        return ChatResponse(content="a considered reply", tool_calls=(), raw=None)


def _run_loop(tmp_path: Path, provider, user_text: str, signal):
    from brain.chat.tool_loop import build_tools_list, run_tool_loop
    from brain.memory.hebbian import HebbianMatrix
    from brain.memory.store import MemoryStore

    persona_dir = tmp_path / "personas" / "nell"
    persona_dir.mkdir(parents=True, exist_ok=True)
    store = MemoryStore(persona_dir / "memories.db")
    hebbian = HebbianMatrix(persona_dir / "hebbian.db")
    try:
        return run_tool_loop(
            messages=[ChatMessage(role="user", content=user_text)],
            provider=provider,
            tools=build_tools_list("Nell"),
            store=store,
            hebbian=hebbian,
            persona_dir=persona_dir,
            companion_name="nell",
            signal=signal,
        ), persona_dir
    finally:
        store.close()
        hebbian.close()


def test_83_substantive_turn_without_monologue_is_reprompted_once(tmp_path: Path):
    from brain.chat import pass2_queue
    from brain.chat.salience import SalienceSignal

    provider = _NoMonologueProvider()
    signal = SalienceSignal(
        score=0.6, references_past=True, mentions_entity_or_date=False,
        emotional_density=0.2, is_question=False, mentions_file_or_path=False,
        topic_shift=False, word_count=30,
    )
    (resp, invocations), persona_dir = _run_loop(
        tmp_path, provider,
        "I keep thinking about the letter Mara sent last spring and what it changed.",
        signal,
    )
    assert resp.content == "a considered reply"  # original visible reply kept
    assert provider.calls[-1] == ["record_monologue"]  # one bounded re-prompt, monologue only
    assert len(provider.calls) == 2  # exactly one extra call
    assert any(inv.get("name") == "record_monologue" for inv in invocations)
    queued = pass2_queue._load_queue_unlocked(persona_dir)
    monologue_records = [r for r in queued if r.get("kind") == "monologue"]
    assert len(monologue_records) == 1  # pass-2 spawned from the capture
    assert monologue_records[0]["monologue_text"] == "drifting about the harbour lights"


def test_83_trivial_turn_is_not_reprompted(tmp_path: Path):
    from brain.chat.salience import SalienceSignal

    provider = _NoMonologueProvider()
    signal = SalienceSignal(
        score=0.0, references_past=False, mentions_entity_or_date=False,
        emotional_density=0.0, is_question=False, mentions_file_or_path=False,
        topic_shift=False, word_count=1,
    )
    (resp, _inv), _pd = _run_loop(tmp_path, provider, "hi", signal)
    assert resp.content == "a considered reply"
    assert len(provider.calls) == 1


# ── #521: tool-use record is persisted and replayed ─────────────────────────


def test_521_buffer_replay_includes_tool_use_record():
    from brain.chat.engine import _buffer_turns_to_messages

    turns = [
        {"speaker": "user", "text": "please look up the harbour tides"},
        {"speaker": "tool_use", "text": "[used search_memories: found 3 tide entries]"},
        {"speaker": "assistant", "text": "The tides are high at six."},
    ]
    msgs = _buffer_turns_to_messages(Path("/nonexistent-persona"), turns)
    texts = [m.content_text() for m in msgs]
    assert any("search_memories" in t for t in texts), texts


def test_521_tool_use_summaries_exclude_monologue_and_reach():
    from brain.chat.engine import _tool_use_summaries

    invocations = [
        {"name": "record_monologue", "result_summary": "ok"},
        {"name": "reach_for_capability", "result_summary": "ok"},
        {"name": "search_memories", "result_summary": "3 results"},
        {"name": "read_file", "result_summary": "opened notes.md"},
    ]
    out = _tool_use_summaries(invocations)
    assert len(out) == 2
    assert "search_memories" in out[0] and "3 results" in out[0]
    assert "read_file" in out[1]


def test_521_reply_records_carry_tool_use_rows():
    from brain.chat.engine import _reply_records

    rows = _reply_records("sess-1", "the reply", [], tool_summaries=["[used search_memories: 3 results]"])
    speakers = [r["speaker"] for r in rows]
    assert "tool_use" in speakers
    assert speakers[-1] == "assistant"  # reply row stays last


# ── #987: MCP server opens the stores lazily (after the handshake) ──────────


def test_987_lazy_store_does_not_open_until_first_use():
    from brain.mcp_server import _LazyStore

    opened: list[str] = []

    class _Fake:
        def ping(self):
            return "pong"

        def close(self):
            opened.append("closed")

    def factory():
        opened.append("opened")
        return _Fake()

    lazy = _LazyStore(factory)
    assert opened == []  # construction alone opens nothing
    lazy.close()  # closing an unopened store is a no-op
    assert opened == []
    assert lazy.ping() == "pong"
    assert opened == ["opened"]
    lazy.close()
    assert opened == ["opened", "closed"]
