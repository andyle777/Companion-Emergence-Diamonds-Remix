"""Regression tests for the Diamonds F2 memory/ingest fix batch.

Issues: 306 (dedupe vs pending queue), 491 (compaction lock two holders),
508 (PendingQueue.claim lock held across fsync), 647 (MemoryStore failed
writes leaving a transaction open), 894 (cluster membership wholesale
rewrite), 605 (archive crash between append and marker), 929 (pass-2 queue
lost on a transient read failure), 1013 (extraction backoff anchor never
moves), 1027 (future-dated extraction cursor hides later turns).
"""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pytest

from brain.chat import pass2_queue
from brain.health import json_io
from brain.ingest import buffer
from brain.memory import embeddings as embeddings_mod
from brain.memory.pending import PendingQueue
from brain.memory.store import Memory, MemoryStore
from brain.utils.file_lock import file_lock


def _mem(content: str, memory_type: str = "monologue") -> Memory:
    return Memory.create_new(content=content, memory_type=memory_type, domain="chat", emotions={})


# --------------------------------------------------------------------- #306

def test_306_pending_candidate_is_seen_by_dedupe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A Pass-2 memory still waiting in the pending queue must dedupe a
    snapshot extraction of the same moment, even with no committed rows."""
    from brain.bridge import model_tier

    provider = embeddings_mod.FakeEmbeddingProvider(dim=384)
    monkeypatch.setattr(embeddings_mod, "build_embedding_provider", lambda: provider)
    monkeypatch.setitem(model_tier.LOCAL_MODEL_IDS, model_tier.TIER_EMBEDDING, provider.model_id())

    store = MemoryStore(tmp_path / "memories.db")
    text = "Nell loves writing and spending time with Hana"
    PendingQueue(tmp_path).enqueue(_mem(text), source="pass2")

    from brain.ingest.dedupe import is_duplicate

    assert is_duplicate(text, store=store) is True


# --------------------------------------------------------------------- #491

def test_491_fresh_empty_compaction_lock_is_not_reaped(tmp_path: Path) -> None:
    """An empty lock file a holder has just created (payload not yet written)
    must not be unlinked by a contender."""
    sid = "sess_f2a"
    path = buffer._compacting_lock_path(tmp_path, sid)
    path.write_text("", encoding="utf-8")  # just created, payload in flight
    assert buffer.acquire_compaction_lock(tmp_path, sid) is False
    assert path.exists() and path.read_text(encoding="utf-8") == ""


def test_491_reap_does_not_unlink_a_fresh_lock_that_replaced_the_stale_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Race: a contender decides the stale lock is reapable, but by the time it
    unlinks, another contender has already replaced it with a fresh live lock.
    The fresh lock must survive and the late contender must lose."""
    sid = "sess_f2b"
    path = buffer._compacting_lock_path(tmp_path, sid)
    path.write_text(json.dumps({"pid": 999_999_999, "ts": "2000-01-01T00:00:00+00:00"}), encoding="utf-8")

    real_read_json = buffer.read_json
    fresh = json.dumps({"pid": os.getpid(), "ts": datetime.now(UTC).isoformat()})
    calls = {"n": 0}

    def racing_read_json(p, **kwargs):
        result = real_read_json(p, **kwargs)
        calls["n"] += 1
        if calls["n"] == 1:
            # The other contender won the reap and installed its live lock.
            path.write_text(fresh, encoding="utf-8")
        return result

    monkeypatch.setattr(buffer, "read_json", racing_read_json)
    assert buffer.acquire_compaction_lock(tmp_path, sid) is False
    assert path.read_text(encoding="utf-8") == fresh


def test_491_migrator_fresh_empty_lock_is_not_taken_over(tmp_path: Path) -> None:
    """#491 migrator half: an empty migrate lock a holder has just created
    (payload not yet written) must not be unlinked by a contender; only an
    empty lock that is also stale by mtime may be taken over."""
    from brain.migrator import cli as migrator_cli

    lock_path = tmp_path / ".target.migrate.lock"
    lock_path.write_text("", encoding="utf-8")  # just created, payload in flight
    with pytest.raises(RuntimeError, match="another migrate is in progress"):
        migrator_cli._acquire_migrate_lock(lock_path)
    assert lock_path.exists() and lock_path.read_text(encoding="utf-8") == ""

    stale = tmp_path / ".stale.migrate.lock"
    stale.write_text("", encoding="utf-8")
    old = datetime.now(UTC).timestamp() - 3600
    os.utime(stale, (old, old))  # a creator that died mid-create, an hour ago
    fd = migrator_cli._acquire_migrate_lock(stale)
    migrator_cli._release_migrate_lock(stale, fd)
    assert not stale.exists()


def test_491_migrator_reap_does_not_unlink_a_fresh_lock_that_replaced_the_stale_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#491 migrator half: a contender decides the stale lock is reapable, but
    by the time it unlinks, another contender has already replaced it with a
    fresh live lock. The fresh lock must survive and the late contender must
    be refused."""
    from brain import process_identity
    from brain.migrator import cli as migrator_cli

    lock_path = tmp_path / ".target.migrate.lock"
    lock_path.write_text("999999999\n2000-01-01T00:00:00+00:00\n\n", encoding="utf-8")
    fresh = f"{os.getpid()}\n{datetime.now(UTC).isoformat()}\n{process_identity.own_token() or ''}\n"

    real_holder_alive = process_identity.holder_alive
    calls = {"n": 0}

    def racing_holder_alive(pid, token):
        calls["n"] += 1
        if calls["n"] == 1:
            # The other contender won the reap and installed its live lock.
            lock_path.write_text(fresh, encoding="utf-8")
            return False  # the STALE lock's holder is dead — the decision stands
        return real_holder_alive(pid, token)

    monkeypatch.setattr(process_identity, "holder_alive", racing_holder_alive)
    with pytest.raises(RuntimeError, match="another migrate is in progress"):
        migrator_cli._acquire_migrate_lock(lock_path)
    assert lock_path.read_text(encoding="utf-8") == fresh


# --------------------------------------------------------------------- #508

def test_508_claim_writes_the_processing_file_without_holding_the_queue_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from brain.memory import pending as pending_mod

    queue = PendingQueue(tmp_path)
    queue.enqueue(_mem("one"), source="test")
    queue.enqueue(_mem("two"), source="test")

    real_write_jsonl = pending_mod.write_jsonl
    probes: list[bool] = []

    def probing_write_jsonl(path, records, **kwargs):
        if Path(path).name.startswith("pending_candidates.processing"):
            with file_lock(queue.path, blocking=False) as acquired:
                probes.append(acquired)
        return real_write_jsonl(path, records, **kwargs)

    monkeypatch.setattr(pending_mod, "write_jsonl", probing_write_jsonl)
    batch = queue.claim()
    assert [e["content"] for e in batch.entries] == ["one", "two"]
    assert probes, "claim never wrote the processing content"
    assert all(probes), "the processing write happened while the queue lock was held"
    assert queue.path.read_text(encoding="utf-8") == ""
    assert len(queue.processing_path.read_text(encoding="utf-8").strip().splitlines()) == 2


# --------------------------------------------------------------------- #647

@pytest.fixture
def store(tmp_path: Path):
    s = MemoryStore(tmp_path / "memories.db")
    yield s
    s.close()


def test_647_failed_write_embedding_leaves_no_open_transaction(store: MemoryStore) -> None:
    m = _mem("embedded")
    store.create(m)
    store._conn.execute(
        f"CREATE TEMP TRIGGER forced_failure BEFORE UPDATE ON memories WHEN NEW.id = '{m.id}' "
        "BEGIN SELECT RAISE(ABORT, 'forced failure'); END"
    )
    with pytest.raises(sqlite3.DatabaseError, match="forced failure"):
        store.write_embedding(m.id, np.zeros(4, dtype=np.float32), "model-x")
    assert not store._conn.in_transaction


def test_647_failed_set_cluster_memberships_leaves_no_open_transaction(store: MemoryStore) -> None:
    m = _mem("clustered")
    store.create(m)
    store._conn.execute(
        "CREATE TEMP TRIGGER forced_failure BEFORE INSERT ON cluster_centroids "
        "BEGIN SELECT RAISE(ABORT, 'forced failure'); END"
    )
    with pytest.raises(sqlite3.DatabaseError, match="forced failure"):
        store.set_cluster_memberships({m.id: 0}, np.zeros((1, 3), dtype=np.float32), model_id="model-x")
    assert not store._conn.in_transaction


def test_647_failed_clear_in_reembed_or_clear_leaves_no_open_transaction(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    m = _mem("reembed me")
    store.create(m)
    store._conn.execute(
        f"CREATE TEMP TRIGGER forced_failure BEFORE UPDATE ON memories WHEN NEW.id = '{m.id}' "
        "BEGIN SELECT RAISE(ABORT, 'forced failure'); END"
    )
    # embed_row fails through the same trigger; the clear path then fails too.
    # The failure is logged (best-effort), but no transaction may stay open.
    store._reembed_or_clear(m.id, m.content)
    assert not store._conn.in_transaction


# --------------------------------------------------------------------- #894

def test_894_identical_cluster_pass_rewrites_nothing(store: MemoryStore) -> None:
    a, b = _mem("a"), _mem("b")
    store.create(a)
    store.create(b)
    centroids = np.array([[1.0, 0.0], [0.0, 1.0]], dtype=np.float32)
    store.set_cluster_memberships({a.id: 0, b.id: 1}, centroids, model_id="model-x")
    before = store._conn.total_changes
    store.set_cluster_memberships({a.id: 0, b.id: 1}, centroids, model_id="model-x")
    assert store._conn.total_changes == before
    assert store.get_cluster_id(a.id) == (0, "model-x")
    assert store.get_cluster_id(b.id) == (1, "model-x")


def test_894_changed_cluster_pass_updates_only_the_change(store: MemoryStore) -> None:
    a, b = _mem("a"), _mem("b")
    store.create(a)
    store.create(b)
    centroids = np.array([[1.0, 0.0], [0.0, 1.0]], dtype=np.float32)
    store.set_cluster_memberships({a.id: 0, b.id: 1}, centroids, model_id="model-x")
    store.set_cluster_memberships({a.id: 1}, centroids, model_id="model-x")
    assert store.get_cluster_id(a.id) == (1, "model-x")
    assert store.get_cluster_id(b.id) is None


# --------------------------------------------------------------------- #605

def _turn(text: str, ts: str) -> dict:
    return {"session_id": "sess_f2", "speaker": "user", "text": text, "ts": ts}


def test_605_crash_after_append_is_not_repeated_on_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    records = [_turn("hello", "2026-01-01T00:00:00+00:00"), _turn("world", "2026-01-01T00:01:00+00:00")]
    real_marker = buffer.write_archive_marker
    state = {"failed": False}

    def flaky_marker(persona_dir, session_id, key):
        if not state["failed"]:
            state["failed"] = True
            raise OSError("simulated crash after the append")
        return real_marker(persona_dir, session_id, key)

    monkeypatch.setattr(buffer, "write_archive_marker", flaky_marker)
    with pytest.raises(OSError, match="simulated crash"):
        buffer.archive_once(tmp_path, "sess_f2", records, new_gen=1)
    assert buffer.read_archive(tmp_path, "sess_f2") == records
    buffer.archive_once(tmp_path, "sess_f2", records, new_gen=1)
    assert buffer.read_archive(tmp_path, "sess_f2") == records


def test_605_retry_with_a_new_turn_after_the_crash_archives_each_turn_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    records = [_turn("hello", "2026-01-01T00:00:00+00:00"), _turn("world", "2026-01-01T00:01:00+00:00")]
    real_marker = buffer.write_archive_marker
    state = {"failed": False}

    def flaky_marker(persona_dir, session_id, key):
        if not state["failed"]:
            state["failed"] = True
            raise OSError("simulated crash after the append")
        return real_marker(persona_dir, session_id, key)

    monkeypatch.setattr(buffer, "write_archive_marker", flaky_marker)
    with pytest.raises(OSError, match="simulated crash"):
        buffer.archive_once(tmp_path, "sess_f2", records, new_gen=1)
    extended = records + [_turn("again", "2026-01-01T00:02:00+00:00")]
    buffer.archive_once(tmp_path, "sess_f2", extended, new_gen=1)
    assert buffer.read_archive(tmp_path, "sess_f2") == extended


def test_605_crash_after_the_marker_is_not_repeated_on_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    records = [_turn("hello", "2026-01-01T00:00:00+00:00")]
    real_delete = buffer.delete_file
    state = {"failed": False}

    def flaky_delete(path, *args, **kwargs):
        if not state["failed"] and Path(path).name.endswith(".archive_journal"):
            state["failed"] = True
            raise OSError("simulated crash after the marker")
        return real_delete(path, *args, **kwargs)

    monkeypatch.setattr(buffer, "delete_file", flaky_delete)
    with pytest.raises(OSError, match="simulated crash"):
        buffer.archive_once(tmp_path, "sess_f2", records, new_gen=1)
    buffer.archive_once(tmp_path, "sess_f2", records, new_gen=1)
    assert buffer.read_archive(tmp_path, "sess_f2") == records


# --------------------------------------------------------------------- #929

def test_929_enqueue_refuses_to_replace_a_queue_it_could_not_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pass2_queue.enqueue({"id": "kept", "kind": "test_probe"}, persona_dir=tmp_path)
    before = (tmp_path / "pass2_queue.json").read_bytes()

    def _refuse(*_args, **_kwargs):
        raise PermissionError("the file is held by another program")

    monkeypatch.setattr(json_io, "read_bytes_stat", _refuse)
    with pytest.raises(OSError):
        pass2_queue.enqueue({"id": "new", "kind": "test_probe"}, persona_dir=tmp_path)
    monkeypatch.undo()
    assert (tmp_path / "pass2_queue.json").read_bytes() == before
    assert pass2_queue.queue_length(tmp_path) == 1


def test_929_corrupt_queue_is_quarantined_before_replacement(tmp_path: Path) -> None:
    (tmp_path / "pass2_queue.json").write_bytes(b"[{not json")
    pass2_queue.enqueue({"id": "new", "kind": "test_probe"}, persona_dir=tmp_path)
    assert pass2_queue.queue_length(tmp_path) == 1
    quarantined = [p for p in tmp_path.iterdir() if "quarantine" in p.name]
    assert quarantined and quarantined[0].read_bytes() == b"[{not json"


# -------------------------------------------------------------------- #1013

def test_1013_failure_after_the_window_starts_a_new_backoff_window(tmp_path: Path) -> None:
    from brain.ingest.pipeline import record_extraction_failure

    sid = "sess_f2"
    old_anchor = (datetime.now(UTC) - timedelta(minutes=11)).isoformat()
    buffer.write_backoff(tmp_path, sid, failures=5, first_failure_at=old_anchor)
    record_extraction_failure(tmp_path, sid)
    state = buffer.read_backoff(tmp_path, sid)
    assert state is not None
    # RECONCILED (27 Dec 2026): #1013's substance is the fresh anchor below —
    # a new backoff window starts, so the guard re-engages. The failure count
    # itself is cumulative (5 + 1), not reset to 1: the poison threshold
    # (extraction_failures_exhausted) reads the count, and resetting it made
    # a chunk failing across a window boundary unable to ever reach three
    # failures and be set aside in poison/ (the extraction-chunking
    # regression). Anchor resets; count carries.
    assert state["failures"] == 6
    anchor = datetime.fromisoformat(state["first_failure_at"].replace("Z", "+00:00"))
    assert (datetime.now(UTC) - anchor).total_seconds() < 60


def test_1013_failure_inside_the_window_keeps_the_anchor(tmp_path: Path) -> None:
    from brain.ingest.pipeline import record_extraction_failure

    sid = "sess_f2"
    anchor = (datetime.now(UTC) - timedelta(minutes=2)).isoformat()
    buffer.write_backoff(tmp_path, sid, failures=2, first_failure_at=anchor)
    record_extraction_failure(tmp_path, sid)
    state = buffer.read_backoff(tmp_path, sid)
    assert state is not None and state["failures"] == 3 and state["first_failure_at"] == anchor


# -------------------------------------------------------------------- #1027

def test_1027_turns_after_a_future_dated_cursor_are_not_skipped(tmp_path: Path) -> None:
    sid = "sess_f2"
    now = datetime.now(UTC)
    buffer.ingest_turn(tmp_path, {"session_id": sid, "speaker": "user", "text": "after the clock fix", "ts": now.isoformat()})
    future_cursor = (now + timedelta(days=3)).isoformat()
    turns = buffer.read_session_after(tmp_path, sid, future_cursor)
    assert [t["text"] for t in turns] == ["after the clock fix"]
