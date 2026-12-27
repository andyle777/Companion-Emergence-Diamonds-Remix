"""F1 health/repair batch — Diamonds-Remix campaign, executed in-session
under Andy's first-hand approval (27 Dec 2026).

One test class per issue: #1037, #884, #509, #972, #928, #868, #646.
(#838 is the umbrella tied to upstream draft PR #881 and is NOT forced
here; see the campaign report.)
"""

from __future__ import annotations

import json
import logging
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
# #1037 — a malformed-line warning must not write the line's content to the log
# ---------------------------------------------------------------------------


def test_1037_malformed_line_warnings_carry_no_content(tmp_path: Path, caplog) -> None:
    from brain.health.json_io import iter_jsonl
    from brain.health.jsonl_reader import iter_jsonl_skipping_corrupt

    secret = "SECRET-DO-NOT-LOG-1037"
    path = tmp_path / "heartbeats.log.jsonl"
    path.write_bytes(
        b'{"ok": 1}\n'
        + f'{{"text": "{secret}", broken\n'.encode()
        + f'["{secret}"]\n'.encode()
        + b'\xff{"text": "' + secret.encode() + b'"}\n'
        + b'{"ok": 2}\n'
    )

    with caplog.at_level(logging.WARNING):
        rows = list(iter_jsonl_skipping_corrupt(path))
        rows2 = list(iter_jsonl(path))

    assert rows == [{"ok": 1}, {"ok": 2}]
    assert rows2 == [{"ok": 1}, {"ok": 2}]
    messages = [r.getMessage() for r in caplog.records]
    assert messages, "expected warnings for the bad lines"
    assert all(secret not in m for m in messages), messages
    # The warning still locates the line: file name and line number are kept.
    assert any("heartbeats.log.jsonl" in m and "line 2" in m for m in messages), messages


# ---------------------------------------------------------------------------
# #884 — an acknowledged file must alarm again on NEW anomalies after the ack
# ---------------------------------------------------------------------------


def _audit_entry(file: str, when: datetime, kind: str = "json_parse_error") -> dict:
    return {
        "timestamp": when.isoformat().replace("+00:00", "Z"),
        "anomalies": [
            {
                "timestamp": when.isoformat().replace("+00:00", "Z"),
                "file": file,
                "kind": kind,
                "action": "alarmed_unrecoverable" if kind == "sqlite_integrity_fail" else "restored_from_bak1",
                "quarantine_path": None,
                "likely_cause": "unknown",
                "detail": "",
            }
        ],
    }


def _ack_entry(files: list[str], when: datetime) -> dict:
    return {
        "timestamp": when.isoformat().replace("+00:00", "Z"),
        "user_acknowledged": files,
        "anomalies": [],
    }


def _seed_audit(persona_dir: Path, entries: list[dict]) -> None:
    persona_dir.mkdir(parents=True, exist_ok=True)
    p = persona_dir / "heartbeats.log.jsonl"
    p.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")


def test_884_new_anomaly_after_acknowledgement_alarms_again(tmp_path: Path) -> None:
    from brain.health.alarm import compute_pending_alarms

    now = datetime.now(UTC)
    _seed_audit(
        tmp_path,
        [
            _audit_entry("memories.db", now - timedelta(days=2), kind="sqlite_integrity_fail"),
            _ack_entry(["memories.db"], now - timedelta(days=1)),
            _audit_entry("memories.db", now - timedelta(hours=1), kind="sqlite_integrity_fail"),
        ],
    )
    alarms = compute_pending_alarms(tmp_path)
    assert [a.file for a in alarms] == ["memories.db"]
    assert alarms[0].occurrences_in_window == 1  # only the post-ack anomaly counts


def test_884_acknowledgement_still_suppresses_older_anomalies(tmp_path: Path) -> None:
    from brain.health.alarm import compute_pending_alarms

    now = datetime.now(UTC)
    _seed_audit(
        tmp_path,
        [
            _audit_entry("memories.db", now - timedelta(days=2), kind="sqlite_integrity_fail"),
            _ack_entry(["memories.db"], now - timedelta(days=1)),
        ],
    )
    assert compute_pending_alarms(tmp_path) == []


def test_884_recurring_threshold_counts_only_post_ack_rows(tmp_path: Path) -> None:
    from brain.health.alarm import compute_pending_alarms

    now = datetime.now(UTC)
    entries = [_audit_entry("user_preferences.json", now - timedelta(days=3)) for _ in range(6)]
    entries.append(_ack_entry(["user_preferences.json"], now - timedelta(days=2)))
    _seed_audit(tmp_path, entries)
    assert compute_pending_alarms(tmp_path) == []

    entries += [_audit_entry("user_preferences.json", now - timedelta(hours=h)) for h in range(6, 0, -1)]
    _seed_audit(tmp_path, entries)
    alarms = compute_pending_alarms(tmp_path)
    assert [a.file for a in alarms] == ["user_preferences.json"]
    assert alarms[0].occurrences_in_window == 6


# ---------------------------------------------------------------------------
# #509 — a partially-skipped repair must record the skipped rows and retry them
# ---------------------------------------------------------------------------


def _scr_store(tmp_path: Path):
    from brain.memory.store import MemoryStore

    return MemoryStore(str(tmp_path / "memories.db"), integrity_check=False)


def _scr_target(memory_id: str, text: str = "Ordinary trust") -> dict:
    return {
        "memory_id": memory_id,
        "text": text,
        "label": "monologue_soul_candidate",
        "importance": 8,
        "session_id": "monologue",
        "queued_at": "2026-06-01T10:00:00+00:00",
        "status": "auto_pending",
        "defer_count": 5,
        "last_deferred_at": "2026-06-10T08:00:00+00:00",
    }


def _scr_write(tmp_path: Path, records: list[dict]) -> None:
    path = tmp_path / "soul_candidates.jsonl"
    with path.open("w", encoding="utf-8") as f:
        for rec in records:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def _scr_read(tmp_path: Path) -> list[dict]:
    path = tmp_path / "soul_candidates.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_509_partial_skip_is_recorded_and_retried(tmp_path: Path, monkeypatch) -> None:
    from brain.health.soul_candidate_repair import (
        run_soul_candidate_repair,
        should_run_soul_candidate_repair,
    )
    from brain.memory.store import Memory

    store = _scr_store(tmp_path)
    try:
        good = Memory.create_new(
            content="Ordinary trust — the goodnight stayed ordinary",
            memory_type="monologue_soul_candidate",
            domain="interior",
            emotions={},
        )
        store.create(good)
        bad = Memory.create_new(
            content="Fractured light — it came back later",
            memory_type="monologue_soul_candidate",
            domain="interior",
            emotions={},
        )
        store.create(bad)
        _scr_write(tmp_path, [_scr_target(good.id), _scr_target(bad.id, text="Fractured light")])

        real_get = store.get

        def flaky_get(memory_id, *a, **k):
            if memory_id == bad.id:
                raise ValueError("row is unreadable right now")
            return real_get(memory_id, *a, **k)

        monkeypatch.setattr(store, "get", flaky_get)
        report = run_soul_candidate_repair(tmp_path, store=store)
        assert report.status == "complete"
        assert report.repaired == 1

        state = json.loads((tmp_path / "soul_candidate_repair_state.json").read_text())
        assert state["status"] == "complete"
        assert state.get("skipped_ids") == [bad.id]
        # The skipped row is left exactly as it was.
        by_id = {r["memory_id"]: r for r in _scr_read(tmp_path)}
        assert by_id[bad.id]["text"] == "Fractured light"
        assert by_id[bad.id]["defer_count"] == 5

        # A later start retries the skipped row.
        assert should_run_soul_candidate_repair(tmp_path) is True
        monkeypatch.undo()
        report2 = run_soul_candidate_repair(tmp_path, store=store)
        assert report2.status == "complete"
        assert report2.repaired == 2  # cumulative across the two runs

        state2 = json.loads((tmp_path / "soul_candidate_repair_state.json").read_text())
        assert not state2.get("skipped_ids")
        by_id2 = {r["memory_id"]: r for r in _scr_read(tmp_path)}
        assert "Fractured light — it came back later" in by_id2[bad.id]["text"]
        assert should_run_soul_candidate_repair(tmp_path) is False
    finally:
        store.close()


# ---------------------------------------------------------------------------
# #972 — a state file that is a dangling symlink must not be replaced by a save
# ---------------------------------------------------------------------------


def test_972_save_to_dangling_symlink_is_skipped(tmp_path: Path, caplog) -> None:
    from brain.utils.atomic_write import save_bytes_atomic, save_with_backup_text

    target = tmp_path / "state.json"
    os.symlink(tmp_path / "missing-target.json", target)

    with caplog.at_level(logging.WARNING):
        save_bytes_atomic(target, b"{}")
        save_with_backup_text(target, "{}")

    assert target.is_symlink(), "the symlink itself must survive the save"
    assert not (tmp_path / "missing-target.json").exists()
    assert any("state.json" in r.getMessage() for r in caplog.records), [
        r.getMessage() for r in caplog.records
    ]


def test_972_save_to_live_symlink_still_works(tmp_path: Path) -> None:
    from brain.utils.atomic_write import save_bytes_atomic

    real = tmp_path / "real.json"
    real.write_bytes(b"old")
    link = tmp_path / "link.json"
    os.symlink(real, link)
    save_bytes_atomic(link, b"new")
    # os.replace semantics on a live symlink replace the link itself; the
    # guard is only about the dangling case. The save must not raise.
    assert link.read_bytes() == b"new"


# ---------------------------------------------------------------------------
# #928 — one non-finite number must not block the vocabulary merge
# ---------------------------------------------------------------------------


def test_928_one_bad_number_does_not_block_merge(tmp_path: Path) -> None:
    from brain.emotion import vocabulary_file

    path = tmp_path / "emotion_vocabulary.json"
    data = {
        "version": 1,
        "emotions": [
            {
                "name": "static_hum",
                "description": "a hum",
                "category": "persona_extension",
                "decay_half_life_days": float("nan"),
                "intensity_clamp": 10.0,
            },
            {
                "name": "grief_love_blend",
                "description": "(reconstructed from memory)",
                "category": "persona_extension",
                "decay_half_life_days": 14.0,
                "intensity_clamp": 10.0,
            },
            {
                "name": "love_grief_blend",
                "description": "braided",
                "category": "persona_extension",
                "decay_half_life_days": 45.0,
                "intensity_clamp": 10.0,
            },
        ],
    }
    path.write_text(json.dumps(data), encoding="utf-8")

    result = vocabulary_file.merge(path)
    assert result.cannot_write is False
    assert result.pairs, "the spelling twins should have merged"

    written = json.loads(path.read_text(encoding="utf-8"))
    by_name = {e["name"]: e for e in written["emotions"]}
    assert "static_hum" in by_name, "the unrelated entry must be preserved"
    assert by_name["static_hum"]["decay_half_life_days"] is None  # NaN quarantined to null
    assert by_name["static_hum"]["description"] == "a hum"


# ---------------------------------------------------------------------------
# #868 — migrator placeholders must be matched (and so described); a described
# entry missing its standard fields gets them filled from the persona standard
# ---------------------------------------------------------------------------


def _vr_write_vocab(tmp_path: Path, entries: list[dict]) -> Path:
    path = tmp_path / "emotion_vocabulary.json"
    path.write_text(json.dumps({"version": 1, "emotions": entries}, indent=2), encoding="utf-8")
    return path


def _vr_store(tmp_path: Path):
    from brain.memory.store import MemoryStore

    return MemoryStore(str(tmp_path / "memories.db"), integrity_check=False)


class _VrProvider:
    def __init__(self, response: str):
        self._response = response
        self.calls: list[dict] = []

    def generate(self, prompt: str, *, system: str | None = None, persona_dir: Path | None = None) -> str:
        self.calls.append({"prompt": prompt, "system": system})
        return self._response


def test_868_migrator_placeholder_is_described(tmp_path: Path) -> None:
    from brain.health.vocab_repair import run_vocab_repair, should_run_vocab_repair

    _vr_write_vocab(
        tmp_path,
        [
            {
                "name": "quiet_dread",
                "description": "(migrated from OG; edit to refine)",
                "category": "persona_extension",
                "decay_half_life_days": 14.0,
                "intensity_clamp": 10.0,
            }
        ],
    )
    assert should_run_vocab_repair(tmp_path) is True

    store = _vr_store(tmp_path)
    try:
        report = run_vocab_repair(
            tmp_path,
            store=store,
            provider=_VrProvider(json.dumps({"quiet_dread": "a low hum of unease"})),
        )
    finally:
        store.close()

    assert report.described == 1
    data = json.loads((tmp_path / "emotion_vocabulary.json").read_text(encoding="utf-8"))
    entry = data["emotions"][0]
    assert entry["description"] == "a low hum of unease"


def test_868_describe_fills_missing_standard_fields(tmp_path: Path) -> None:
    from brain.health.reconstruct import PLACEHOLDER_DESCRIPTION
    from brain.health.vocab_repair import run_vocab_repair

    _vr_write_vocab(
        tmp_path,
        [
            {
                "name": "paper_crane",
                "description": PLACEHOLDER_DESCRIPTION,
                "intensity_clamp": 10.0,
            }
        ],
    )
    store = _vr_store(tmp_path)
    try:
        report = run_vocab_repair(
            tmp_path,
            store=store,
            provider=_VrProvider(json.dumps({"paper_crane": "hope folded small"})),
        )
    finally:
        store.close()

    assert report.described == 1
    data = json.loads((tmp_path / "emotion_vocabulary.json").read_text(encoding="utf-8"))
    entry = data["emotions"][0]
    assert entry["description"] == "hope folded small"
    assert entry["category"] == "persona_extension"
    assert entry["decay_half_life_days"] == 14.0


# ---------------------------------------------------------------------------
# #646 — per-caller choice for a line the JSON parser cannot load
# ---------------------------------------------------------------------------

_BIG_INT_LINE = '{"n": ' + "1" * 5000 + "}"


def test_646_parse_jsonl_unloadable_line_stops_the_read_by_default() -> None:
    from brain.health.json_io import parse_jsonl
    from brain.health.jsonl_reader import UnloadableJsonlLineError

    text = '{"a": 1}\n' + _BIG_INT_LINE + '\n{"b": 2}\n'
    with pytest.raises(UnloadableJsonlLineError):
        list(parse_jsonl(text))


def test_646_parse_jsonl_unloadable_line_can_be_skipped() -> None:
    from brain.health.json_io import parse_jsonl

    text = '{"a": 1}\n' + _BIG_INT_LINE + '\n{"b": 2}\n'
    assert list(parse_jsonl(text, on_unloadable="skip")) == [{"a": 1}, {"b": 2}]


def test_646_iter_jsonl_unloadable_skip(tmp_path: Path) -> None:
    from brain.health.json_io import iter_jsonl, read_jsonl

    path = tmp_path / "log.jsonl"
    path.write_text('{"a": 1}\n' + _BIG_INT_LINE + '\n{"b": 2}\n', encoding="utf-8")
    assert list(iter_jsonl(path, on_unloadable="skip")) == [{"a": 1}, {"b": 2}]
    assert read_jsonl(path, on_unloadable="skip") == [{"a": 1}, {"b": 2}]


def test_646_display_reader_skips_unloadable_line(tmp_path: Path) -> None:
    """brain.growth.log is a display/stat reader: one unloadable line must not
    take down the whole growth history (the safety-set callers keep the
    default abort — see the parse_jsonl default test above)."""
    from brain.growth.log import read_growth_log

    def event(name: str, ts: str) -> str:
        return json.dumps(
            {
                "timestamp": ts,
                "type": "arc_added",
                "name": name,
                "description": "d",
                "decay_half_life_days": None,
                "reason": "r",
                "evidence_memory_ids": [],
                "score": 0.5,
                "relational_context": None,
            }
        )

    path = tmp_path / "growth.log.jsonl"
    path.write_text(
        event("one", "2026-06-01T00:00:00+00:00")
        + "\n"
        + _BIG_INT_LINE
        + "\n"
        + event("two", "2026-06-02T00:00:00+00:00")
        + "\n",
        encoding="utf-8",
    )
    events = read_growth_log(path)
    assert [e.name for e in events] == ["one", "two"]
