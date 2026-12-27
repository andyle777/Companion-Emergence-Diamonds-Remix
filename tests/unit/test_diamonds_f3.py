"""Diamonds-Remix F3 (emotion/body) regression tests — issues 495, 549, 517, 852, 567, 969.

Each test pins the defect named in its issue: it fails on the pre-fix code
for that reason and passes after the minimal fix. Forgetting/fading/grief
mechanics themselves are design features and are not redesigned here.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta

import pytest

NAN = float("nan")


# --- #495: the clamp helpers disagree on NaN ---------------------------------


def test_shared_clamp_treats_nan_as_the_low_end():
    from brain.utils.clamp import clamp

    assert clamp(NAN) == 0.0
    assert clamp(NAN, 0.0, 10.0) == 0.0
    # Finite behaviour is the ordinary clamp.
    assert clamp(5.0, 0.0, 10.0) == 5.0
    assert clamp(-1.0) == 0.0
    assert clamp(2.0) == 1.0
    assert clamp(math.inf, 0.0, 10.0) == 10.0
    assert clamp(-math.inf, 0.0, 10.0) == 0.0


def test_every_batch_clamp_helper_agrees_on_nan():
    from brain.emotion.expression import _clamp as expression_clamp
    from brain.felt_time.lived_age import _clamp as lived_age_clamp
    from brain.forgetting.salience import _clamp as salience_clamp
    from brain.grief.breadcrumb import _clamp as breadcrumb_clamp
    from brain.grief.recall import _clamp as grief_recall_clamp
    from brain.memory.store import clamp_importance

    # None of the six may return the maximum for NaN (the old max/min form did).
    assert salience_clamp(NAN) == 0.0
    assert lived_age_clamp(NAN) == 0.0
    assert grief_recall_clamp(NAN) == 0.0
    assert breadcrumb_clamp(NAN) == 0.0
    assert expression_clamp(NAN) == 0.0
    assert clamp_importance(NAN) == 0.0
    # In-range values pass through unchanged everywhere.
    assert grief_recall_clamp(4.0) == 4.0
    assert clamp_importance(4.0) == 4.0


# --- #549: the recall salience term never decays ------------------------------


def _aged_felt_state(now: datetime, *, lived_hours: float = 5000.0):
    from brain.felt_time.state import FeltTimeState

    return FeltTimeState(
        lived_age_hours=lived_hours,
        first_tick_ts=(now - timedelta(hours=lived_hours)).isoformat(),  # rate ~= 1
    )


def _recalled_memory(now: datetime, *, last_accessed_days_ago: float):
    from brain.memory.store import Memory

    return Memory.from_stored_row(
        id="m-recall",
        content="recalled long ago",
        memory_type="episodic",
        domain="chat",
        created_at=now - timedelta(days=200),
        emotions={},
        importance=2.0,
        last_accessed_at=now - timedelta(days=last_accessed_days_ago),
        recall_count=10.0,
    )


def test_recall_input_decays_to_zero_after_long_abandonment():
    from brain.forgetting.salience import compute_inputs
    from brain.memory.hebbian import HebbianMatrix
    from brain.memory.store import MemoryStore

    now = datetime.now(UTC)
    store = MemoryStore(":memory:")
    hebbian = HebbianMatrix(":memory:")
    try:
        m = _recalled_memory(now, last_accessed_days_ago=200.0)
        inputs = compute_inputs(
            m,
            store=store,
            hebbian=hebbian,
            felt_time_state=_aged_felt_state(now),
            soul_linked_ids=set(),
        )
        # A lifetime tally of 10 recalls, last touched 200 lived-days ago,
        # contributes nothing any more — the recall term is time-based.
        assert inputs.recall == 0.0
    finally:
        store.close()
        hebbian.close()


def test_recall_input_survives_a_recent_access():
    from brain.forgetting.salience import compute_inputs
    from brain.memory.hebbian import HebbianMatrix
    from brain.memory.store import MemoryStore

    now = datetime.now(UTC)
    store = MemoryStore(":memory:")
    hebbian = HebbianMatrix(":memory:")
    try:
        m = _recalled_memory(now, last_accessed_days_ago=0.0)
        inputs = compute_inputs(
            m,
            store=store,
            hebbian=hebbian,
            felt_time_state=_aged_felt_state(now),
            soul_linked_ids=set(),
        )
        assert inputs.recall == pytest.approx(1.0)  # 10 recalls, just accessed: full term
    finally:
        store.close()
        hebbian.close()


def test_maxed_recall_count_alone_no_longer_blocks_fading_at_importance():
    """The brief's scenario: importance >= 1.25 lowers the effective fade
    threshold to <= 0.20, exactly the recall arm's maximum contribution, so a
    stale maxed-out recall tally used to hold the memory active forever."""
    from brain.forgetting import policy
    from brain.forgetting.salience import score
    from brain.memory.hebbian import HebbianMatrix
    from brain.memory.store import MemoryStore

    now = datetime.now(UTC)
    store = MemoryStore(":memory:")
    hebbian = HebbianMatrix(":memory:")
    try:
        m = _recalled_memory(now, last_accessed_days_ago=200.0)
        s = score(
            m,
            store=store,
            hebbian=hebbian,
            felt_time_state=_aged_felt_state(now),
            soul_linked_ids=set(),
        )
        assert policy.next_state(m, salience=s, consecutive_low_passes=0) == policy.Transition.FADE
    finally:
        store.close()
        hebbian.close()


# --- #517: grief recency ranking must use the half-life curve -----------------


def test_grave_rank_uses_the_fourteen_day_half_life():
    from brain.grief.prompt import _grave_rank

    entry = {
        "salience_inputs_at_drop": {"emotion": 1.0},
        "lived_age_hours_at_forgetting": 0.0,
    }
    # 14 lived-days after the loss the rank is half the fresh rank, not e^-1.
    assert _grave_rank(entry, lived_age_hours_now=14.0 * 24.0) == pytest.approx(0.5)
    assert _grave_rank(entry, lived_age_hours_now=28.0 * 24.0) == pytest.approx(0.25)


def test_closed_arc_ranking_uses_the_half_life_curve():
    from brain.grief.prompt import pick_top_closed_arc

    now = datetime(2026, 6, 1, tzinfo=UTC)
    old_strong = {
        "id": "old",
        "title": "old arc",
        "closed_at_iso": (now - timedelta(days=14)).isoformat(),
        "max_member_emotion_normalised": 1.0,
    }
    fresh_weaker = {
        "id": "fresh",
        "title": "fresh arc",
        "closed_at_iso": now.isoformat(),
        "max_member_emotion_normalised": 0.4,
    }
    # Half-life: old ranks 1.0 * 0.5 = 0.5 > 0.4, so it still wins.
    # (The old exp(-d/14) curve gave 0.368 < 0.4 and picked the fresh arc.)
    picked = pick_top_closed_arc(arcs=[fresh_weaker, old_strong], now_iso=now.isoformat(), lived_age_rate=1.0)
    assert picked is not None and picked["id"] == "old"


# --- #852: unnamed pressure suppressed by any trace of a low-arousal channel --


def test_unnamed_pressure_fires_when_low_arousal_channel_is_only_a_trace():
    from brain.self_model.derived import compute_unnamed_pressure

    # grief present at 0.2/10 cannot explain energy at the floor: pressure fires.
    assert compute_unnamed_pressure({"grief": 0.2}, body_energy=0.5) > 0.0


def test_unnamed_pressure_still_suppressed_by_a_real_low_arousal_channel():
    from brain.self_model.derived import compute_unnamed_pressure

    assert compute_unnamed_pressure({"grief": 5.0}, body_energy=0.5) == 0.0
    assert compute_unnamed_pressure({}, body_energy=0.5) == pytest.approx(0.6)
    assert compute_unnamed_pressure({}, body_energy=5.0) == 0.0


# --- #567: the climax reset must not fire in the same fold that reaches it ----


def test_climax_stays_visible_after_the_fold_that_reaches_it_then_resets_on_the_next():
    from datetime import date, time

    from brain.body.state import body_state_from_short
    from brain.emotion import engine_utils as eu

    base = date(2026, 5, 1)

    def at(day: int) -> datetime:
        return datetime.combine(base + timedelta(days=day), time(12, 0)).astimezone(UTC)

    state = eu.EngineState()
    event = eu.Event(
        kind="commit",
        at=at(1),
        memory_id="c",
        emotions={"arousal": 6.0, "climax": 8.0},
        climax=8.0,
    )
    eu.fold_event(state, event, at(1))

    # The fold that reaches the threshold leaves the climax in the short
    # averages, so body state reports it (the avatar's CLIMAX_OVERRIDE = 7
    # can actually be reached).
    assert state.emotions["climax"].short.avg == pytest.approx(8.0)
    short = {name: e.short.avg for name, e in state.emotions.items()}
    body = body_state_from_short(
        short,
        feels_high=lambda _name: False,
        session_hours=0.0,
        energy=5.0,
        days_since_contact=0.0,
        now=at(1),
    )
    assert body.body_emotions["climax"] >= 7.0

    # The NEXT fold applies the deferred reset before folding its own event.
    nxt = eu.Event(kind="commit", at=at(2), memory_id="d", emotions={"joy": 3.0})
    eu.fold_event(state, nxt, at(2))
    assert state.emotions["climax"].short.avg == 0.0
    assert state.emotions["arousal"].short.avg == pytest.approx(max(0.5, 6.0 * 0.2))


# --- #969: a transient I/O error on the main state file must not replay .bak --


def _write_state_with_backup(persona) -> None:
    from brain.emotion import engine_files
    from brain.emotion.engine_utils import EngineState

    for _ in range(3):  # enough saves that .bak1 exists
        engine_files.save_state(persona, EngineState(saved_at=datetime.now(UTC)))


def test_main_io_error_does_not_fall_back_to_backup_replay(tmp_path):
    from brain.emotion import engine_files

    persona = tmp_path / "persona"
    persona.mkdir()
    _write_state_with_backup(persona)
    main = engine_files.state_path(persona)
    assert (main.parent / (main.name + ".bak1")).exists()

    # A transient I/O fault on the main file: a directory in its place makes
    # every read raise OSError, while the file's content is not damaged.
    main.unlink()
    main.mkdir()

    walk_source_check = engine_files.read_state(persona)
    # Treated like an unreadable state (the engine skips the pass and keeps
    # the queue), NOT like a damaged main whose backup should be replayed.
    assert walk_source_check.state is None
    assert walk_source_check.problem == "unreadable"


def test_damaged_main_content_still_falls_back_to_backup(tmp_path):
    from brain.emotion import engine_files

    persona = tmp_path / "persona"
    persona.mkdir()
    _write_state_with_backup(persona)
    main = engine_files.state_path(persona)
    main.write_bytes(b"this is not json {")

    loaded = engine_files.read_state(persona)
    assert loaded.problem is None
    assert loaded.source == "bak1"
    assert loaded.state is not None
