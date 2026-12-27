"""Regression tests for fix batch F5b (initiate / attunement).

Issues: 515, 519, 829, 854, 512, 931, 1008, 1036, 1026, 559, 885.
(#999 was already fixed in this tree by the upstream PR #1042 mirror.)
"""
from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import pytest

NOW = datetime(2026, 5, 12, 10, 0, 0, tzinfo=UTC)


# ---------------------------------------------------------------------------
# #515 — research conversation excerpt must see conversation-derived memories
# ---------------------------------------------------------------------------

def test_515_excerpt_includes_conversation_derived_fact_memories(tmp_path: Path) -> None:
    from brain.initiate.ambient import build_recent_conversation_excerpt
    from brain.memory.store import Memory, MemoryStore

    persona = tmp_path / "p"
    persona.mkdir()
    store = MemoryStore(persona / "memories.db")
    now = datetime.now(UTC)
    # Production ingest shape: an extracted fact carrying the conversation tag,
    # never memory_type="conversation".
    store.create(
        Memory(
            id="m_fact",
            content="we talked about the harbour ferries",
            memory_type="fact",
            domain="us",
            tags=["conversation"],
            created_at=now - timedelta(hours=1),
        )
    )
    store.create(
        Memory(
            id="m_other",
            content="an unrelated observation",
            memory_type="observation",
            domain="us",
            created_at=now - timedelta(hours=1),
        )
    )
    store.close()

    excerpt = build_recent_conversation_excerpt(persona, hours=48, max_chars=2000)
    assert "harbour ferries" in excerpt
    assert "unrelated observation" not in excerpt


# ---------------------------------------------------------------------------
# #519 — one part-of-day vocabulary across persona-facing text
# ---------------------------------------------------------------------------

def test_519_part_of_day_agrees_everywhere() -> None:
    from brain.chat.compaction import _part_of_day as compaction_part
    from brain.initiate.part_of_day import part_of_day
    from brain.initiate.reflection import _part_of_day as reflection_part

    for hour in range(24):
        assert compaction_part(hour) == part_of_day(hour), hour
        assert reflection_part(hour) == part_of_day(hour), hour


# ---------------------------------------------------------------------------
# #829 — D-reflection judges each candidate on its own; no promote-by-default
# ---------------------------------------------------------------------------

def _emit(persona: Path, source_id: str, now: datetime = NOW) -> None:
    from brain.initiate.emit import emit_initiate_candidate
    from brain.initiate.schemas import SemanticContext

    emit_initiate_candidate(
        persona,
        kind="message",
        source="dream",
        source_id=source_id,
        semantic_context=SemanticContext(),
        now=now,
    )


def _dcall(deps, *, decisions=None, failure_type=None):
    from brain.initiate.d_call_schema import DCallRow, make_d_call_id
    from brain.initiate.reflection import DReflectionResult

    return DReflectionResult(decisions=decisions or [], tick_note=None), DCallRow(
        d_call_id=make_d_call_id(deps.now),
        ts=deps.now.isoformat(),
        tick_id=deps.tick_id,
        model_tier_used="haiku",
        candidates_in=1,
        promoted_out=0,
        filtered_out=0,
        latency_ms=1,
        tokens_input=1,
        tokens_output=1,
        failure_type=failure_type,
    )


def test_829_each_candidate_gets_its_own_d_call(tmp_path: Path, monkeypatch) -> None:
    from brain.initiate.emit import read_candidates
    from brain.initiate.reflection import DDecision
    from brain.initiate.review import run_initiate_review_tick

    persona = tmp_path / "p"
    _emit(persona, "d_one")
    _emit(persona, "d_two", now=NOW + timedelta(seconds=1))

    call_sizes: list[int] = []

    def fake_reflection_run(candidates, *, deps):
        call_sizes.append(len(candidates))
        return _dcall(deps, decisions=[DDecision(1, "promote", "ok", "high")])

    from brain.initiate.emit import remove_candidate

    composed: list[str] = []

    def _process(persona_dir, candidate, **kw):
        composed.append(candidate.candidate_id)
        remove_candidate(persona_dir, candidate.candidate_id)  # the real callee removes it

    monkeypatch.setattr("brain.initiate.review.reflection_run", fake_reflection_run)
    monkeypatch.setattr("brain.initiate.review._process_one_candidate", _process)
    run_initiate_review_tick(persona, provider=MagicMock(), voice_template="x", cap_per_tick=3, now=NOW)

    assert call_sizes == [1, 1]  # one call per candidate, never batched
    assert len(composed) == 2
    assert read_candidates(persona) == []


def test_829_candidate_with_no_decision_is_not_promoted(tmp_path: Path, monkeypatch) -> None:
    from brain.initiate.emit import read_candidates
    from brain.initiate.review import run_initiate_review_tick

    persona = tmp_path / "p"
    _emit(persona, "d_lonely")

    def fake_reflection_run(candidates, *, deps):
        return _dcall(deps, decisions=[])  # D answered, but said nothing about this candidate

    composed: list[str] = []
    monkeypatch.setattr("brain.initiate.review.reflection_run", fake_reflection_run)
    monkeypatch.setattr(
        "brain.initiate.review._process_one_candidate",
        lambda persona_dir, candidate, **kw: composed.append(candidate.candidate_id),
    )
    run_initiate_review_tick(persona, provider=MagicMock(), voice_template="x", cap_per_tick=3, now=NOW)

    assert composed == []  # never promote-by-default
    assert read_candidates(persona) == []  # filtered out of the queue instead
    assert (persona / "draft_space.md").exists()  # demoted to draft space


# ---------------------------------------------------------------------------
# #854 — attunement detector keys are tidied; near-duplicates merge
# ---------------------------------------------------------------------------

def test_854_detector_parse_gates_key_that_is_empty_once_tidied() -> None:
    from brain.attunement.detector import _parse_output
    from brain.attunement.store import tidy_canonical_key

    raw = json.dumps(
        {
            "current_read": {},
            "pattern_candidates": [
                {
                    "category": "topic_affinity",
                    "canonical_key": "User  Likes--Green Tea!",
                    "description": "likes green tea",
                    "evidence": [{"quote": "green tea", "turn_id": "t1"}],
                },
                {
                    "category": "topic_affinity",
                    "canonical_key": "!!!",
                    "description": "nothing but punctuation",
                    "evidence": [{"quote": "green tea", "turn_id": "t1"}],
                },
            ],
        }
    )
    out = _parse_output(raw, "t1")
    # The punctuation-only key is gated out; the messy key survives and
    # tidies to the same identity the store matches patterns by.
    assert [c.canonical_key for c in out.pattern_candidates] == ["User  Likes--Green Tea!"]
    assert tidy_canonical_key("User  Likes--Green Tea!") == "user_likes_green_tea"
    assert tidy_canonical_key("user_likes_green_tea") == "user_likes_green_tea"


def test_854_reworded_duplicate_merges_into_one_pattern(tmp_path: Path) -> None:
    from brain.attunement.schemas import Evidence, PatternCandidate
    from brain.attunement.store import BufferTurn, merge_into_learned, read_learned_patterns

    turns = [BufferTurn(id="t1", content="I really like green tea in the morning")]
    ev = [Evidence(quote="like green tea", turn_id="t1")]
    merge_into_learned(
        tmp_path,
        [PatternCandidate(category="topic_affinity", canonical_key="user_likes_green_tea",
                          description="likes green tea", evidence=ev)],
        turns,
        now_iso="2026-05-12T10:00:00Z",
    )
    merge_into_learned(
        tmp_path,
        [PatternCandidate(category="topic_affinity", canonical_key="Green Tea Likes User",
                          description="likes green tea, reworded", evidence=ev)],
        turns,
        now_iso="2026-05-12T11:00:00Z",
    )
    patterns = read_learned_patterns(tmp_path)
    assert len(patterns) == 1
    assert patterns[0].evidence_count == 2


# ---------------------------------------------------------------------------
# #512 — backfill reads the production buffer shape (speaker/text)
# ---------------------------------------------------------------------------

def _seed_production_buffer(persona: Path, n_user: int) -> None:
    convs = persona / "active_conversations"
    convs.mkdir(parents=True, exist_ok=True)
    lines = []
    for i in range(n_user):
        lines.append(json.dumps({
            "session_id": "sess-1",
            "speaker": "user",
            "text": f"user turn {i}",
            "ts": f"2026-05-10T12:{i:02d}:00+00:00",
        }))
        lines.append(json.dumps({
            "session_id": "sess-1",
            "speaker": "assistant",
            "text": f"reply {i}",
            "ts": f"2026-05-10T12:{i:02d}:30+00:00",
        }))
    lines.append(json.dumps({
        "session_id": "sess-1", "speaker": "summary", "text": "a summary row",
        "ts": "2026-05-10T13:00:00+00:00",
    }))
    (convs / "sess-1.jsonl").write_text("\n".join(lines) + "\n")


def test_512_backfill_reads_production_buffer_rows(tmp_path: Path) -> None:
    from brain.attunement.backfill import _read_buffer_turns, should_run_backfill

    _seed_production_buffer(tmp_path, 12)
    turns = _read_buffer_turns(tmp_path)
    assert len(turns) == 12
    assert turns[0].content == "user turn 0"
    assert turns[0].id  # a derived, non-empty id
    assert should_run_backfill(tmp_path) is True


# ---------------------------------------------------------------------------
# #931 — the attunement backfill is a gated cadence job, not only a startup one-shot
# ---------------------------------------------------------------------------

def _build_jobs(persona: Path, **overrides):
    import brain.bridge.supervisor as sup
    from brain.bridge.events import EventBus
    from brain.bridge.provider import FakeProvider

    kwargs = {
        "persona_dir": persona,
        "provider": FakeProvider(),
        "event_bus": EventBus(),
        "is_session_busy": None,
        "finalize_after_hours": 24.0,
        "finalize_interval_s": None,
        "initiate_review_interval_s": None,
        "maintenance_interval_s": None,
        "self_model_interval_s": None,
        "compaction_interval_s": None,
        "calibration_interval_s": None,
        "interest_sweep_interval_s": None,
        "judge_selftune_interval_s": None,
        "clustering_interval_s": None,
        "intensity_drivers": lambda: None,
        "tick_stats": {"closed_sessions": 0, "pruned_empty_sessions": 0},
    }
    kwargs.update(overrides)
    return sup._build_gated_jobs(**kwargs)


def test_931_attunement_backfill_is_a_cadence_job(tmp_path: Path, monkeypatch) -> None:
    import brain.bridge.supervisor as sup

    persona = tmp_path / "p"
    persona.mkdir()
    jobs = _build_jobs(persona)
    job = next((j for j in jobs if j.name == "attunement_backfill"), None)
    assert job is not None
    assert job.has_work() is False

    _seed_production_buffer(persona, 12)
    assert job.has_work() is True

    ran: list[Path] = []
    monkeypatch.setattr(sup, "_attunement_run_backfill", lambda pd: ran.append(pd))
    job.run()
    assert ran == [persona]


# ---------------------------------------------------------------------------
# #1008 — whole_text on the model-answer readers #1004 left out
# ---------------------------------------------------------------------------

def test_1008_draft_fragment_has_no_half_emoji() -> None:
    from brain.initiate.draft import compose_draft_fragment

    provider = MagicMock()
    provider.complete = MagicMock(return_value="a thought \ud83d trailing")
    out = compose_draft_fragment(
        provider,
        source="dream",
        source_id="d1",
        linked_memory_excerpts=[],
        companion_name="Nell",
    )
    assert "\ud83d" not in out
    assert out == "a thought ? trailing"


def test_1008_interest_sweep_stores_no_half_emoji(tmp_path: Path) -> None:
    from brain.engines._interests import InterestSet
    from brain.engines.interest_sweep import run_sweep_tick
    from brain.memory.store import MemoryStore

    store = MemoryStore(tmp_path / "memories.db")
    provider = MagicMock()
    provider.generate = MagicMock(
        return_value='{"new": [{"topic": "half \\ud83d emoji", "keywords": ["emoji"], "why": "x"}], "retire": []}'
    )
    interests_path = tmp_path / "interests.json"
    default_path = Path(__file__).parents[2] / "brain" / "engines" / "default_interests.json"
    result = run_sweep_tick(
        store=store,
        provider=provider,
        interests_path=interests_path,
        default_interests_path=default_path,
        now=NOW,
    )
    store.close()
    assert result["error"] is None
    loaded = InterestSet.load(interests_path, default_path=default_path)
    topics = [i.topic for i in loaded.interests]
    assert any("half ? emoji" in t for t in topics)
    assert all("\ud83d" not in t for t in topics)


# ---------------------------------------------------------------------------
# #1036 — a bumped dormant interest keeps its added pull (both callers save)
# ---------------------------------------------------------------------------

def _dormant_set(topic: str = "Old Hobby", pull: float = 5.0):
    from brain.engines._interests import Interest, InterestSet

    return InterestSet(interests=(
        Interest(
            id="i_old", topic=topic, pull_score=pull, scope="either",
            related_keywords=("hobby",), notes="", first_seen=NOW, last_fed=NOW,
            last_researched_at=None, feed_count=0, source_types=("bootstrap",),
            status="dormant", origin="bootstrap",
        ),
    ))


def test_1036_extractor_bump_of_dormant_interest_is_saved(tmp_path: Path) -> None:
    from brain.chat.extractor import InterestCandidate, _apply_interest_candidate
    from brain.engines._interests import InterestSet

    persona = tmp_path / "p"
    persona.mkdir()
    interests_path = persona / "interests.json"
    _dormant_set().save(interests_path)
    default_path = Path(__file__).parents[2] / "brain" / "engines" / "default_interests.json"

    _apply_interest_candidate(
        InterestCandidate(topic="Old Hobby", keywords=["hobby"], why="again"), persona
    )
    loaded = InterestSet.load(interests_path, default_path=default_path)
    assert loaded.interests[0].pull_score == pytest.approx(5.1)


def test_1036_sweep_bump_of_dormant_interest_is_saved(tmp_path: Path) -> None:
    from brain.engines._interests import InterestSet
    from brain.engines.interest_sweep import run_sweep_tick
    from brain.memory.store import MemoryStore

    interests_path = tmp_path / "interests.json"
    _dormant_set().save(interests_path)
    default_path = Path(__file__).parents[2] / "brain" / "engines" / "default_interests.json"
    store = MemoryStore(tmp_path / "memories.db")
    provider = MagicMock()
    provider.generate = MagicMock(
        return_value='{"new": [{"topic": "Old Hobby", "keywords": ["hobby"], "why": "again"}], "retire": []}'
    )
    result = run_sweep_tick(
        store=store, provider=provider, interests_path=interests_path,
        default_interests_path=default_path, now=NOW,
    )
    store.close()
    assert result["error"] is None
    loaded = InterestSet.load(interests_path, default_path=default_path)
    assert loaded.interests[0].pull_score == pytest.approx(5.1)


# ---------------------------------------------------------------------------
# #1026 — ignore streak: non-send decisions must not fill the window
# ---------------------------------------------------------------------------

def test_1026_ignore_streak_counts_sent_rows_beyond_a_wall_of_holds(tmp_path: Path) -> None:
    from brain.initiate.user_pattern import _compute_ignore_streak, _compute_ignore_streak_bounded

    persona = tmp_path / "p"
    persona.mkdir()
    rows = []
    for i in range(5):  # five sent, unanswered — the streak
        rows.append({
            "audit_id": f"a_sent_{i}",
            "ts": f"2026-05-01T10:0{i}:00+00:00",
            "decision": "send_quiet",
            "delivery": {"current_state": "unanswered"},
        })
    for i in range(3500):  # a wall of held-back decisions after them
        rows.append({
            "audit_id": f"a_hold_{i}",
            "ts": f"2026-05-02T{(i // 60) % 24:02d}:{i % 60:02d}:00+00:00",
            "decision": "hold",
            "delivery": None,
        })
    (persona / "initiate_audit.jsonl").write_text(
        "\n".join(json.dumps(r) for r in rows) + "\n"
    )
    assert _compute_ignore_streak(persona) == 5  # the full-scan oracle
    assert _compute_ignore_streak_bounded(persona) == 5


# ---------------------------------------------------------------------------
# #559 — note memories must not render with the delivered template
# ---------------------------------------------------------------------------

def test_559_note_state_has_its_own_template() -> None:
    from brain.initiate.memory import render_memory_for_state

    note = render_memory_for_state(subject="the wiring", message="left a note", state="note")
    delivered = render_memory_for_state(subject="the wiring", message="left a note", state="delivered")
    assert note != delivered
    assert "hasn't seen it yet" not in note
    assert "note" in note.lower()


# ---------------------------------------------------------------------------
# #885 — a maintenance re-run after forgetting must not re-run forgetting
# ---------------------------------------------------------------------------

def test_885_maintenance_rerun_after_forgetting_does_not_recount(tmp_path: Path, monkeypatch) -> None:
    import brain.bridge.cli_throttle as cli_throttle
    import brain.bridge.supervisor as sup
    from brain.bridge.central_cadence import JobOutcome

    persona = tmp_path / "p"
    persona.mkdir()

    @contextmanager
    def _slot(*, now=None):  # noqa: ARG001
        yield True

    monkeypatch.setattr(cli_throttle, "background_slot", _slot)
    forgetting_calls: list[int] = []
    monkeypatch.setattr(sup, "forgetting_run_pass", lambda *a, **k: forgetting_calls.append(1) or {})
    monkeypatch.setattr(sup, "_run_narrative_memory_pass", lambda *a, **k: None)

    jobs = _build_jobs(persona, maintenance_interval_s=6 * 3600.0, should_stop=lambda: True)
    job = next(j for j in jobs if j.name == "maintenance")

    first = job.run()  # forgetting completes, then the stop lands -> PAUSED
    assert first == JobOutcome.PAUSED
    assert len(forgetting_calls) == 1

    second = job.run()  # the cadence re-runs the job minutes later
    assert second == JobOutcome.PAUSED
    assert len(forgetting_calls) == 1  # forgetting must NOT count a second pass


def test_885_forgetting_completion_record_roundtrip(tmp_path: Path) -> None:
    from brain.forgetting import (
        forgetting_pass_completed_within,
        record_forgetting_pass_completion,
    )

    assert forgetting_pass_completed_within(tmp_path, interval_s=3600.0, now=NOW) is False
    record_forgetting_pass_completion(tmp_path, now=NOW)
    assert forgetting_pass_completed_within(tmp_path, interval_s=3600.0, now=NOW + timedelta(minutes=5)) is True
    assert forgetting_pass_completed_within(tmp_path, interval_s=3600.0, now=NOW + timedelta(hours=2)) is False
