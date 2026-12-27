"""Diamonds-remix F6 (link/misc) regression tests: #971, #896, #497, #500,
#544, #968, #1021, #410, #317.

Each test fails on the pre-fix code for the reason stated in its docstring.
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
import struct
from datetime import UTC, datetime
from pathlib import Path

import pytest

NOW = datetime(2026, 6, 24, 12, 0, tzinfo=UTC)
REPO = Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------- #971


def _kindled_store(tmp_path: Path):
    from brain.kindled_link.store import KindledLinkStore

    store = KindledLinkStore(tmp_path / "k.db")
    store.upsert_peer(
        peer_id="peer1",
        identity_pub_hex="ab" * 32,
        fingerprint="fp",
        consent_state="paired",
        relay_url=None,
        now=NOW,
    )
    return store


def _corrupt_peer_field(store, column: str, value: str) -> None:
    store._conn.execute(f"UPDATE peers SET {column} = ? WHERE peer_id = 'peer1'", (value,))
    store._conn.commit()


def test_971_unknown_consent_state_blocks_inbound(tmp_path) -> None:
    """A corrupted consent_state must fail CLOSED at the inbound gate: the
    item is dropped as consent-blocked, not processed as a message."""
    from brain.kindled_link.identity import KindledIdentity
    from brain.kindled_link.transport import poll_and_ingest

    store = _kindled_store(tmp_path)
    _corrupt_peer_field(store, "consent_state", "garbled-state")
    identity = KindledIdentity.load_or_create(tmp_path)

    acked: list[str] = []

    class _Relay:
        def fetch(self):
            return [
                {
                    "id": "env1",
                    "envelope": {"sender_key_id": "peer1", "session_id": "s1"},
                }
            ]

        def ack(self, ids):
            acked.extend(ids)

        def push(self, env):  # pragma: no cover - must not be reached
            raise AssertionError("inbound from a blocked peer must not be processed")

    out = poll_and_ingest(store, identity, _Relay(), now=NOW, persona_dir=tmp_path)
    assert out["accepted"] == {}
    assert acked == ["env1"]
    log = (tmp_path / "kindled_link" / "transport.jsonl").read_text(encoding="utf-8")
    assert "inbound_consent_blocked" in log


def test_971_user_can_reblock_a_peer_with_unknown_consent_state(tmp_path) -> None:
    """set_consent raised KeyError on an unknown current state, so the user
    could not re-block. Transitions to blocked/revoked/paused must be allowed
    from an unknown current state."""
    from brain.kindled_link.store import ConsentTransitionError

    store = _kindled_store(tmp_path)
    _corrupt_peer_field(store, "consent_state", "garbled-state")
    store.set_consent("peer1", "blocked", NOW)
    assert store.get_peer("peer1")["consent_state"] == "blocked"
    # A non-cutoff transition from an unknown state is still refused.
    _corrupt_peer_field(store, "consent_state", "garbled-again")
    with pytest.raises(ConsentTransitionError):
        store.set_consent("peer1", "paired", NOW)


def test_971_unknown_relationship_stage_does_not_raise_or_burn_budget(tmp_path) -> None:
    """STAGES.index(state.stage) raised ValueError on an unknown stage inside
    run_relationship_reflection. An unknown stage is treated as 'stranger'."""
    from brain.kindled_link.relationship import run_relationship_reflection
    from brain.kindled_link.store import KindledLinkStore

    store = KindledLinkStore(tmp_path / "k.db")
    store.upsert_relationship_row(
        peer_id="kid_a",
        stage="garbled-stage",
        trust_score=0.5,
        affinity_tags_json="[]",
        boundaries_json="[]",
        repair_history_json="[]",
        evidence_json="[]",
        now=NOW,
    )

    class _Grant:
        @contextlib.contextmanager
        def background_slot(self, *, now=None):
            yield True

    class _Calm:
        def complete(self, prompt):
            return (
                '{"proposed_stage":"stranger","trust_score":0.5,'
                '"affinity_tags":[],"boundaries_seen":[],"evidence":[],'
                '"hard_breach":false}'
            )

    st = run_relationship_reflection(
        store=store,
        provider=_Calm(),
        peer_id="kid_a",
        transcript="peer: hello there, nice to meet you today",
        now=datetime(2026, 6, 20, 12, 0, tzinfo=UTC),
        today="2026-06-20",
        throttle=_Grant(),
    )
    assert st.stage == "stranger"


# ---------------------------------------------------------------- #896


def _og_input(tmp_path: Path, body: str = "[]") -> Path:
    src = tmp_path / "og"
    src.mkdir(exist_ok=True)
    (src / "memories_v2.json").write_text(body, encoding="utf-8")
    return src


def test_896_migrate_output_inside_personas_is_refused_and_deletes_nothing(
    tmp_path, monkeypatch
) -> None:
    """`nell migrate --output <persona dir> --force` used to delete every
    child of a live Kindled's folder (memories.db is a marker file)."""
    from brain.migrator.cli import MigrateArgs, run_migrate

    home = tmp_path / "home"
    monkeypatch.setenv("KINDLED_HOME", str(home))
    victim = home / "personas" / "Victim"
    victim.mkdir(parents=True)
    (victim / "memories.db").write_bytes(b"live-db")
    (victim / "sentinel.txt").write_text("do not delete", encoding="utf-8")

    with pytest.raises((FileExistsError, ValueError, RuntimeError)):
        run_migrate(
            MigrateArgs(
                input_dir=_og_input(tmp_path),
                output_dir=victim,
                install_as=None,
                force=True,
            )
        )
    assert (victim / "sentinel.txt").read_text(encoding="utf-8") == "do not delete"
    assert (victim / "memories.db").read_bytes() == b"live-db"


def test_896_migrate_output_in_use_is_refused_and_deletes_nothing(tmp_path) -> None:
    """refuse_if_in_use was only called on the --install-as path, never for
    --output, so a running Kindled's folder could be clobbered."""
    from brain.bridge.daemon import acquire_lock, release_lock
    from brain.migrator.cli import MigrateArgs, run_migrate
    from brain.migrator.install_swap import PersonaInUseError

    out = tmp_path / "elsewhere"
    out.mkdir()
    (out / "memories.db").write_bytes(b"live-db")
    (out / "sentinel.txt").write_text("keep", encoding="utf-8")
    fd = acquire_lock(out)
    assert fd is not None
    try:
        with pytest.raises(PersonaInUseError):
            run_migrate(
                MigrateArgs(
                    input_dir=_og_input(tmp_path),
                    output_dir=out,
                    install_as=None,
                    force=True,
                )
            )
    finally:
        release_lock(out, fd)
    assert (out / "sentinel.txt").read_text(encoding="utf-8") == "keep"


def test_896_migrate_validates_input_before_clobbering_output(tmp_path) -> None:
    """The input was only read AFTER _ensure_clobber_safe deleted the output
    folder, so a bad input destroyed the target and then failed."""
    from brain.migrator.cli import MigrateArgs, run_migrate

    out = tmp_path / "out"
    out.mkdir()
    (out / "memories.db").write_bytes(b"prior")
    (out / "sentinel.txt").write_text("keep", encoding="utf-8")
    bad = _og_input(tmp_path, body="{not a json list")
    with pytest.raises(Exception):
        run_migrate(
            MigrateArgs(input_dir=bad, output_dir=out, install_as=None, force=True)
        )
    assert (out / "sentinel.txt").read_text(encoding="utf-8") == "keep"


def test_896_emergence_kit_output_inside_personas_is_refused(tmp_path, monkeypatch) -> None:
    from brain.migrator.emergence_kit import EmergenceKitMigrateArgs, migrate_emergence_kit

    home = tmp_path / "home"
    monkeypatch.setenv("KINDLED_HOME", str(home))
    victim = home / "personas" / "Victim"
    victim.mkdir(parents=True)
    (victim / "memories.db").write_bytes(b"live-db")
    kit = tmp_path / "kit"
    kit.mkdir()
    (kit / "memories_v2.json").write_text("[]", encoding="utf-8")

    with pytest.raises((FileExistsError, ValueError, RuntimeError)):
        migrate_emergence_kit(
            EmergenceKitMigrateArgs(
                input_dir=kit, output_dir=victim, install_as=None, force=True
            )
        )
    assert (victim / "memories.db").read_bytes() == b"live-db"


def test_896_force_help_text_does_not_promise_a_backup_for_output() -> None:
    from brain.migrator.cli import build_parser

    help_text = build_parser().format_help()
    assert "(with backup)" not in help_text


# ---------------------------------------------------------------- #497


def test_497_wal_applies_to_a_real_path_containing_memory_substring(tmp_path) -> None:
    """The substring test `':memory:' not in str(path)` skipped WAL +
    busy_timeout for any real file whose path contains ':memory:'."""
    from brain.initiate.resonance import MemoryActivationBaseline

    db = tmp_path / "odd:memory:name.db"
    with MemoryActivationBaseline(db) as baseline:
        mode = baseline._conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert mode == "wal"


# ---------------------------------------------------------------- #500


def test_500_damaged_blob_is_repaired_on_save(tmp_path) -> None:
    """save_blob_once returned early when the target existed, so a truncated
    or corrupted blob at the content-addressed name was trusted forever."""
    from brain.utils.atomic_write import save_blob_once

    target = tmp_path / "blob"
    target.write_bytes(b"da")  # truncated
    save_blob_once(target, b"data")
    assert target.read_bytes() == b"data"

    target.write_bytes(b"xxxx")  # same size, wrong bytes
    save_blob_once(target, b"data")
    assert target.read_bytes() == b"data"


# ---------------------------------------------------------------- #544


def test_544_brain_config_dir_gets_claude_ai_sync_isolation_settings(
    tmp_path, monkeypatch
) -> None:
    """The dedicated brain CLAUDE_CONFIG_DIR never received the settings that
    stop the user's claude.ai skills/plugins/connectors syncing into it."""
    from brain.bridge import provider

    home = tmp_path / "home"
    monkeypatch.setenv("KINDLED_HOME", str(home))
    cfg = home / "claude-config"
    cfg.mkdir(parents=True)
    (cfg / ".brain-authed").write_text("ok", encoding="utf-8")
    (cfg / "settings.json").write_text(
        json.dumps({"someOtherKey": True}), encoding="utf-8"
    )

    assert provider._brain_claude_config_dir() == str(cfg)
    settings = json.loads((cfg / "settings.json").read_text(encoding="utf-8"))
    assert settings["syncClaudeAiSkills"] is False
    assert settings["syncClaudeAiPlugins"] is False
    assert settings["disableClaudeAiConnectors"] is True
    assert settings["someOtherKey"] is True  # existing keys preserved


def test_544_setup_script_writes_the_isolation_settings() -> None:
    script = (REPO / "scripts" / "setup_brain_claude_login.sh").read_text(encoding="utf-8")
    assert "settings.json" in script
    assert "syncClaudeAiSkills" in script
    assert "syncClaudeAiPlugins" in script
    assert "disableClaudeAiConnectors" in script


# ---------------------------------------------------------------- #968


def _db_with_damaged_text(tmp_path: Path) -> Path:
    db = tmp_path / "damaged.db"
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE t (x TEXT)")
    conn.execute("INSERT INTO t VALUES ('a secret line')")
    conn.commit()
    conn.execute("UPDATE t SET x = CAST('a secret line' || x'ff' AS TEXT)")
    conn.commit()
    conn.close()
    return db


def test_968_fallback_read_returns_the_row_degraded(tmp_path) -> None:
    """One invalid-UTF-8 text made every read meeting that row raise
    DamagedTextError. The fallback read mode retries with errors='replace'
    and counts the damaged row."""
    from brain.utils import sqlite_open
    from brain.utils.sqlite_open import DamagedTextError, PrivateTextConnection

    db = _db_with_damaged_text(tmp_path)
    conn = sqlite3.connect(str(db), factory=PrivateTextConnection)
    try:
        with pytest.raises(DamagedTextError):
            conn.execute("SELECT x FROM t").fetchall()  # hot path unchanged
        before = sqlite_open.damaged_text_fallback_count()
        rows = sqlite_open.fetchall_with_damaged_text_fallback(conn, "SELECT x FROM t")
        assert len(rows) == 1
        assert rows[0][0].startswith("a secret line")
        assert "�" in rows[0][0]
        assert sqlite_open.damaged_text_fallback_count() == before + 1
    finally:
        conn.close()


# ---------------------------------------------------------------- #1021


def _freelist_db(tmp_path: Path) -> Path:
    db = tmp_path / "free.db"
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE big (x TEXT)")
    for _ in range(20):
        conn.execute("INSERT INTO big VALUES (printf('%.*c', 2000, 'y'))")
    conn.commit()
    conn.execute("DELETE FROM big")
    conn.commit()
    assert conn.execute("PRAGMA freelist_count").fetchone()[0] > 2
    conn.close()
    return db


def test_1021_freelist_validation_catches_a_duplicated_freelist_page(tmp_path) -> None:
    """check_integrity relied solely on PRAGMA integrity_check; the added
    freelist validation independently walks the freelist chain and raises on
    a page listed twice (which a later save would hand out twice)."""
    from brain.health.anomaly import BrainIntegrityError
    from brain.utils import sqlite_open

    db = _freelist_db(tmp_path)
    conn = sqlite3.connect(str(db))
    try:
        sqlite_open._validate_freelist(conn, db)  # clean: no raise
    finally:
        conn.close()

    data = bytearray(db.read_bytes())
    page_size = struct.unpack(">H", data[16:18])[0]
    if page_size == 1:
        page_size = 65536
    trunk = struct.unpack(">I", data[32:36])[0]
    off = (trunk - 1) * page_size
    first_leaf = bytes(data[off + 8 : off + 12])
    data[off + 12 : off + 16] = first_leaf  # duplicate a freelist leaf page
    db.write_bytes(bytes(data))

    conn = sqlite3.connect(str(db))
    try:
        with pytest.raises(BrainIntegrityError):
            sqlite_open._validate_freelist(conn, db)
        with pytest.raises(BrainIntegrityError):
            sqlite_open.check_integrity(conn, db, caller="F6Test")
    finally:
        conn.close()


def test_1021_freelist_validation_catches_freelist_naming_a_live_page(tmp_path) -> None:
    from brain.health.anomaly import BrainIntegrityError
    from brain.utils import sqlite_open

    db = _freelist_db(tmp_path)
    data = bytearray(db.read_bytes())
    page_size = struct.unpack(">H", data[16:18])[0]
    if page_size == 1:
        page_size = 65536
    trunk = struct.unpack(">I", data[32:36])[0]
    off = (trunk - 1) * page_size
    data[off + 8 : off + 12] = struct.pack(">I", 2)  # sqlite_master/btree root page
    db.write_bytes(bytes(data))

    conn = sqlite3.connect(str(db))
    try:
        with pytest.raises(BrainIntegrityError):
            sqlite_open._validate_freelist(conn, db)
    finally:
        conn.close()


# ---------------------------------------------------------------- #410


def test_410_run_recover_stops_and_restarts_the_bridge() -> None:
    """The in-app Restore path ran `nell recover` with force=false while the
    app's own bridge was live, so the CLI always refused. The Tauri command
    must stop the bridge cleanly first, recover, then restart it — without
    passing --force."""
    src = (REPO / "app" / "src-tauri" / "src" / "lib.rs").read_text(encoding="utf-8")
    # The clean stop helper runs the plain supervisor stop (not --kill).
    helper = src[src.index("async fn stop_bridge_cleanly(") :]
    helper = helper[: helper.index("\n}\n")]
    assert '"supervisor", "stop"' in helper
    assert "--kill" not in helper
    # The command itself: stop first, then the recover run, then restart —
    # in that order, in the wrapper's own body.
    start = src.index("async fn run_recover(")
    body = src[start : start + 2500]
    stop_at = body.index("stop_bridge_cleanly")
    recover_at = body.index("run_recover_inner")
    restart_at = body.index("ensure_bridge_running")
    assert stop_at < recover_at < restart_at


# ---------------------------------------------------------------- #317


def test_317_search_tool_tokenises_non_latin_scripts(tmp_path) -> None:
    """The search_memories tool's keyword token set was built with
    [A-Za-z0-9]+, so a Cyrillic/accented query produced no keyword words.
    (name_rules.WORD_RE deliberately stays ASCII: the known-names keying
    design pins it — see test_non_latin_names.py.)"""
    from brain.tools.impls.search_memories import _keyword_words

    words = _keyword_words("привет café", tmp_path)
    assert "привет" in words
    assert "café" in words


def test_317_fts_match_keeps_unicode_terms() -> None:
    from brain.memory.store import _to_fts_match

    assert _to_fts_match("привет") == '"привет"'
    assert "café" in _to_fts_match("café au lait")


def test_317_cjk_substring_search_via_trigram_index() -> None:
    """A space-less CJK run is one unicode61 token, so a substring query
    never matched. The trigram FTS table makes substring search work."""
    from brain.memory.store import Memory, MemoryStore

    store = MemoryStore(":memory:")
    try:
        mem = Memory.create_new(
            content="彼女は東京で新しい生活を始めた",
            memory_type="conversation",
            domain="us",
            importance=5.0,
        )
        store.create(mem)
        hits = store.search_fts_scored("東京で新しい")
        assert [m.id for m, _ in hits] == [mem.id]
    finally:
        store.close()


def test_317_cyrillic_keyword_search_finds_memory() -> None:
    from brain.memory.store import Memory, MemoryStore

    store = MemoryStore(":memory:")
    try:
        mem = Memory.create_new(
            content="Мы говорили про приветствие и Москву",
            memory_type="conversation",
            domain="us",
            importance=5.0,
        )
        store.create(mem)
        hits = store.search_fts_scored("Москву")
        assert [m.id for m, _ in hits] == [mem.id]
    finally:
        store.close()
