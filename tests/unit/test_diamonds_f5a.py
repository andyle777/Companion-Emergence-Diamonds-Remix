"""Diamonds-Remix F5a regression tests: #432, #510, #723, #516, #489, #490.

Each test fails on the pre-fix code for the reason named in its docstring.
Synthetic names only (Bob / Canary), mirroring tests/test_consolidation_gate.py.
"""

from __future__ import annotations

import errno
import json
from types import SimpleNamespace

import pytest

import brain.engines.consolidation as cons
from brain.engines.consolidation import Decision, run_consolidation
from brain.health.json_io import append_jsonl, read_jsonl
from brain.memory.hebbian import HebbianMatrix
from brain.memory.pending import PendingQueue
from brain.memory.store import Memory, MemoryStore
from brain.utils.llm_output import loads_json_object_ex

_ARCHIVE = "consolidation_archive.jsonl"
_QUARANTINE = "consolidation_quarantine.jsonl"
_DAMAGED = "pending_candidates.damaged.jsonl"
_PROCESSING = "pending_candidates.processing.jsonl"
_SETTLED = "pending_candidates.settled.jsonl"


@pytest.fixture
def persona(tmp_path):
    store = MemoryStore(tmp_path / "memories.db")
    hebbian = HebbianMatrix(tmp_path / "hebbian.db")
    queue = PendingQueue(tmp_path)
    yield tmp_path, store, hebbian, queue
    store.close()
    hebbian.close()


def _mem(content, mtype="dream", *, importance=None):
    return Memory.create_new(content=content, memory_type=mtype, domain="us", emotions={}, importance=importance)


def _stub(mapping):
    def _c(cand, _context):
        return mapping.get(cand.content, Decision("new"))

    return _c


def _archive_rows(tmp):
    path = tmp / _ARCHIVE
    return read_jsonl(path) if path.exists() else []


def _drops(tmp):
    return [r for r in _archive_rows(tmp) if r.get("reason") == "consolidation_drop"]


def _unsettled(tmp):
    p, s = tmp / _PROCESSING, tmp / _SETTLED
    if not p.exists():
        return []
    done = {r["id"] for r in read_jsonl(s)} if s.exists() else set()
    return [e for e in read_jsonl(p) if e["_claim_id"] not in done]


# --------------------------------------------------------------------------- #489


@pytest.mark.parametrize(
    ("raw", "expected", "in_prose"),
    [
        ('Here is {the} answer: {"a": 1}', {"a": 1}, True),
        ('{"a": 1}\nNote: use } carefully', {"a": 1}, True),
        ('{"a": 1} and then {"b": 2}', {"a": 1}, True),
        ('{"a": 1}', {"a": 1}, False),
    ],
)
def test_489_extractor_survives_braces_in_surrounding_prose(raw, expected, in_prose):
    """#489: a brace in the prose around the object must not break the shared extractor."""
    data, flag = loads_json_object_ex(raw)
    assert data == expected
    assert flag is in_prose


# --------------------------------------------------------------------------- #490


def test_490_creative_dna_accepts_prose_before_the_code_fence():
    """#490: text before the fence made _parse_response return None."""
    from brain.growth.crystallizers.creative_dna import _parse_response

    raw = (
        "Here is the update you asked for:\n"
        '```json\n{"emerging_additions": [], "emerging_promotions": [], "active_demotions": []}\n```\n'
    )
    assert _parse_response(raw) == {
        "emerging_additions": [],
        "emerging_promotions": [],
        "active_demotions": [],
    }


def test_490_creative_dna_accepts_prose_before_bare_json():
    from brain.growth.crystallizers.creative_dna import _parse_response

    assert _parse_response('Notes first: {"emerging_additions": []}') == {"emerging_additions": []}


# --------------------------------------------------------------------------- #516


def _write_jsonl(path, rows):
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def test_516_migrator_maps_pending_to_auto_pending(tmp_path):
    """#516: migrated rows written as 'pending' are invisible to every reader."""
    og_dir = tmp_path / "og"
    persona_dir = tmp_path / "persona"
    og_dir.mkdir()
    persona_dir.mkdir()
    _write_jsonl(
        og_dir / "soul_candidates.jsonl",
        [
            {"memory_id": "m-pending", "text": "t", "status": "pending"},
            {"memory_id": "m-nostatus", "text": "t"},
            {"memory_id": "m-accepted", "text": "t", "status": "accepted", "decided_at": "2026-01-01"},
        ],
    )
    from brain.migrator.og_soul_candidates import migrate_soul_candidates

    migrated, _skipped = migrate_soul_candidates(og_data_dir=og_dir, persona_dir=persona_dir)
    assert migrated == 3
    rows = read_jsonl(persona_dir / "soul_candidates.jsonl")
    by_id = {r["memory_id"]: r for r in rows}
    assert by_id["m-pending"]["status"] == "auto_pending"
    assert by_id["m-nostatus"]["status"] == "auto_pending"
    assert by_id["m-accepted"]["status"] == "accepted"


def test_516_legacy_pending_rows_are_normalised_on_load(tmp_path):
    """#516: rows already migrated as 'pending' read back as 'auto_pending'."""
    _write_jsonl(tmp_path / "soul_candidates.jsonl", [{"memory_id": "m1", "status": "pending"}])

    from brain.ingest.soul_queue import list_soul_candidates
    from brain.soul.review import _load_soul_candidates

    assert list_soul_candidates(tmp_path)[0]["status"] == "auto_pending"
    assert _load_soul_candidates(tmp_path)[0]["status"] == "auto_pending"


def test_516_cli_lists_memory_id_not_question_mark(tmp_path, monkeypatch, capsys):
    """#516: the CLI listing keyed on a non-existent 'id' field and printed '?'."""
    _write_jsonl(
        tmp_path / "soul_candidates.jsonl",
        [
            {
                "memory_id": "abcdef1234567890",
                "text": "a soul moment",
                "label": "monologue_soul_candidate",
                "queued_at": "2026-06-01T10:00:00+00:00",
                "status": "auto_pending",
            }
        ],
    )
    import brain.cli as cli

    monkeypatch.setattr(cli, "get_persona_dir", lambda _name: tmp_path)
    rc = cli._soul_candidates_handler(SimpleNamespace(persona="canary", limit=None))
    assert rc == 0
    out = capsys.readouterr().out
    assert "abcdef12" in out


# --------------------------------------------------------------------------- #432


def test_432_exact_existing_drop_records_candidate_and_matched_ids(persona):
    tmp, store, hebbian, queue = persona
    existing_id = store.create(_mem("already committed here", "conversation"))
    cand = _mem("already committed here", "conversation")
    queue.enqueue(cand, source="x")
    res = run_consolidation(store, persona_dir=tmp, hebbian=hebbian, classifier=_stub({}))
    assert res.exact_dropped == 1
    drops = _drops(tmp)
    assert len(drops) == 1
    assert drops[0]["dropped_candidate_id"] == cand.id
    assert drops[0]["matched_existing_id"] == existing_id


def test_432_within_batch_repeat_drop_records_first_candidate_id(persona):
    tmp, store, hebbian, queue = persona
    first = _mem("The Dog Ate.", "dream")
    second = _mem("the dog   ate.", "dream")
    queue.enqueue(first, source="x")
    queue.enqueue(second, source="x")
    res = run_consolidation(store, persona_dir=tmp, hebbian=hebbian, classifier=_stub({}))
    assert res.exact_dropped == 1
    drops = _drops(tmp)
    assert len(drops) == 1
    assert drops[0]["dropped_candidate_id"] == second.id
    assert drops[0]["matched_existing_id"] == first.id


def test_432_salience_drop_records_candidate_id(persona):
    tmp, store, hebbian, queue = persona
    cand = _mem("low value episode", "monologue", importance=0.5)
    queue.enqueue(cand, source="x")
    res = run_consolidation(store, persona_dir=tmp, hebbian=hebbian, salience_floor=1.0, classifier=_stub({}))
    assert res.salience_dropped == 1
    drops = _drops(tmp)
    assert len(drops) == 1
    assert drops[0]["dropped_candidate_id"] == cand.id


def test_432_duplicate_verdict_drop_records_candidate_and_target_ids(persona):
    tmp, store, hebbian, queue = persona
    target_id = store.create(_mem("the original fact", "conversation"))
    cand = _mem("the original fact restated", "conversation")
    queue.enqueue(cand, source="x")
    res = run_consolidation(
        store,
        persona_dir=tmp,
        hebbian=hebbian,
        classifier=_stub({cand.content: Decision("duplicate", target_id=target_id)}),
    )
    assert res.duplicates == 1
    drops = _drops(tmp)
    assert len(drops) == 1
    assert drops[0]["dropped_candidate_id"] == cand.id
    assert drops[0]["matched_existing_id"] == target_id


def test_432_unparseable_candidate_drop_records_its_id(persona):
    tmp, store, hebbian, queue = persona
    append_jsonl(queue.path, {"memory_id": "bad-entry-1"}, nonfinite="null")
    run_consolidation(store, persona_dir=tmp, hebbian=hebbian, classifier=_stub({}))
    drops = _drops(tmp)
    assert len(drops) == 1
    assert drops[0]["dropped_candidate_id"] == "bad-entry-1"


# --------------------------------------------------------------------------- #510


def test_510_failed_quarantine_write_moves_head_to_damaged_and_continues(persona, monkeypatch):
    """#510: a failed quarantine append left the head unsettled and blocked every later item, every tick."""
    tmp, store, hebbian, queue = persona
    a, b, c = "alpha memory", "bravo memory", "charlie memory"
    for content in (a, b, c):
        queue.enqueue(_mem(content), source="x")

    real_create = store.create

    def create(mem, *args, **kwargs):
        if mem.content == b:
            raise ValueError("bad value")
        return real_create(mem, *args, **kwargs)

    monkeypatch.setattr(store, "create", create)
    real_append = cons.append_jsonl

    def append(path, *args, **kwargs):
        if str(path).endswith(_QUARANTINE):
            raise OSError(errno.EIO, "I/O error")
        return real_append(path, *args, **kwargs)

    monkeypatch.setattr(cons, "append_jsonl", append)

    run_consolidation(store, persona_dir=tmp, hebbian=hebbian, classifier=_stub({}))

    contents = sorted(r[0] for r in store._conn.execute("SELECT content FROM memories"))
    assert contents == [a, c]  # the item behind the failed head was still processed
    assert _unsettled(tmp) == []  # the head did not stay unsettled to block the next tick
    damaged = read_jsonl(tmp / _DAMAGED)
    assert [r["entry"]["content"] for r in damaged] == [b]


# --------------------------------------------------------------------------- #723


def test_723_correction_updates_the_target_row_in_place(persona):
    """#723: a correction verdict created a second row and left the wrong version in recall."""
    tmp, store, hebbian, queue = persona
    target_id = store.create(_mem("the meeting is at 3pm", "conversation"))
    cand = _mem("actually the meeting is at 4pm", "conversation")
    queue.enqueue(cand, source="x")
    res = run_consolidation(
        store,
        persona_dir=tmp,
        hebbian=hebbian,
        classifier=_stub({cand.content: Decision("correction", target_id=target_id)}),
    )
    assert res.corrections == 1
    assert store.count(active_only=False) == 1  # no new row
    assert store.get(target_id, bump=False).content == "actually the meeting is at 4pm"
    assert store.get(cand.id, bump=False) is None


def test_723_merge_with_no_target_still_defers(persona):
    """Guard for the #723 dispatch restructure: a merge verdict naming no target defers, it does not crash."""
    tmp, store, hebbian, queue = persona
    cand = _mem("orphan merge", "dream")
    queue.enqueue(cand, source="x")
    res = run_consolidation(
        store, persona_dir=tmp, hebbian=hebbian, classifier=_stub({cand.content: Decision("merge")})
    )
    assert res.deferred == 1
    assert queue.read_recent("dream", limit=5)


def test_723_continuation_appends_to_the_target_row(persona):
    """#723: a continuation verdict created a separate row instead of extending the target."""
    tmp, store, hebbian, queue = persona
    target_id = store.create(_mem("part A of the story", "conversation"))
    cand = _mem("part B continues the story", "conversation")
    queue.enqueue(cand, source="x")
    res = run_consolidation(
        store,
        persona_dir=tmp,
        hebbian=hebbian,
        classifier=_stub({cand.content: Decision("continuation", target_id=target_id)}),
    )
    assert res.continuations == 1
    assert store.count(active_only=False) == 1  # no new row
    content = store.get(target_id, bump=False).content
    assert "part A of the story" in content
    assert "part B continues the story" in content
    assert store.get(cand.id, bump=False) is None
