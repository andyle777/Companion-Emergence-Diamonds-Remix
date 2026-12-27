"""One way to open a store's SQLite connection (consolidation C9 of #465).

MemoryStore, SoulStore, HebbianMatrix, KindledLinkStore and WorksStore each used
to carry their own copy of the same open sequence. It lives here once, in the
order the stores have always run it:

    connect -> integrity check (optional) -> WAL -> busy_timeout -> store setup

The order is semantic. The pragmas come after the integrity check so that a
corrupt file raises `BrainIntegrityError`, not a pragma error, and the integrity
rows are read before any `row_factory` exists, so they are plain tuples.

A named `OpenProfile` holds the two things that differ between stores: the busy
timeout and whether a WAL failure is swallowed. Whether to run the integrity
check is NOT part of a profile: it is a required keyword on every call, so this
module decides no check cadence (each store passes its own, as it always did).

Each store keeps its schema, migrations and `row_factory`; it hands them over as
the `setup` callable, which runs inside the close guard. If anything after the
connect raises, the connection is closed and the same exception propagates.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from brain import dev_constants
from brain.health import integrity_retry

logger = logging.getLogger(__name__)


class PrivateTextConnection(sqlite3.Connection):
    """The ``factory=`` of every ``sqlite3.connect`` in the brain (#930, #939).

    For a text that is not valid UTF-8, the driver raises an error that quotes it. That text is a memory, and the error is
    written to logs, `/health`, tool results and records. Here it is the same error type without the text.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.text_factory = _decode_text


def _decode_text(raw: bytes) -> str:
    try:
        return str(raw, "utf-8")
    except UnicodeDecodeError:
        pass  # raised outside the handler: Python's own error holds the text too, and would be kept as the context
    del raw  # a traceback that shows local variables would show it
    raise DamagedTextError("Could not decode to UTF-8 (text left out)")


class DamagedTextError(sqlite3.OperationalError):
    """A stored text is not valid UTF-8. The driver's own error type, told apart because no later read can heal it (#992)."""


def _decode_text_lenient(raw: bytes) -> str:
    """The fallback text factory (#968): invalid UTF-8 becomes U+FFFD instead of raising."""
    return str(raw, "utf-8", errors="replace")


_damaged_text_fallbacks = 0


def damaged_text_fallback_count() -> int:
    """How many reads have been salvaged by the damaged-text fallback (#968)."""
    return _damaged_text_fallbacks


def fetchall_with_damaged_text_fallback(
    conn: sqlite3.Connection, sql: str, parameters: tuple = ()
) -> list:
    """Run a read and return all its rows, salvaging damaged text (#968).

    The hot-path factory stays strict: the first attempt raises
    `DamagedTextError` exactly as before. Only on that error is the read
    retried ONCE with the lenient factory (invalid bytes become U+FFFD, so
    the row comes back degraded instead of failing every read that meets
    it); the connection's original factory is restored afterwards and the
    salvage is counted (`damaged_text_fallback_count`) and logged without
    the damaged text. Callers opt in per read; nothing about other reads
    on the connection changes.
    """
    global _damaged_text_fallbacks
    try:
        return conn.execute(sql, parameters).fetchall()
    except DamagedTextError:
        pass
    original = conn.text_factory
    conn.text_factory = _decode_text_lenient
    try:
        rows = conn.execute(sql, parameters).fetchall()
    finally:
        conn.text_factory = original
    _damaged_text_fallbacks += 1
    logger.warning("damaged text salvaged with replacement characters on a fallback read")
    return rows


@dataclass(frozen=True)
class OpenProfile:
    """What differs between stores: the busy timeout and the WAL-failure policy."""

    busy_timeout_s: float
    # True: a failing `PRAGMA journal_mode = WAL` is ignored (in-memory databases
    # reject WAL). False: the failure propagates.
    wal_fallback: bool = True


# Built when a store opens, not at import, so the dev constant is read on every open (#528), as
# `memories_profile()` already does for MemoryStore.
def default_profile() -> OpenProfile:
    return OpenProfile(dev_constants.SQLITE_STORE_BUSY_TIMEOUT_S)


def strict_wal_profile() -> OpenProfile:
    return OpenProfile(dev_constants.SQLITE_STORE_BUSY_TIMEOUT_S, wal_fallback=False)


@contextmanager
def close_on_error(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Close `conn` and re-raise the same exception if the body raises anything.

    `BaseException`, so a KeyboardInterrupt during an open releases the handle too.
    A second `close()` on a closed sqlite3 connection does nothing, so this is safe
    after a path that already closed it. A `sqlite3.Error` from the close itself is
    swallowed (and logged at debug, so a leaked handle can be found) so it cannot
    replace the exception being propagated.
    """
    try:
        yield conn
    except BaseException:
        try:
            conn.close()
        except sqlite3.Error:
            logger.debug("closing the connection after a failed open also failed", exc_info=True)
        raise


def _validate_freelist(conn: sqlite3.Connection, db_path: str | Path) -> None:
    """Own freelist validation (#1021), independent of `PRAGMA integrity_check`.

    Some SQLite builds skip freelist verification inside integrity_check, so
    a damaged freelist that names live pages (or the same page twice) can
    pass it — and a later save then hands a live page to a new row and
    overwrites a memory. Here the freelist is walked from the database
    file's own header and trunk pages: every freelist page must be in
    range, appear exactly once, total the header's freelist count, and not
    be a live page (per dbstat, falling back to sqlite_master root pages).

    File-backed databases only; anything unreadable or header-less (an
    in-memory database, a not-yet-written file) is skipped, as is a
    database with no freelist.
    """
    import struct

    path = Path(db_path)
    if str(db_path) == ":memory:" or not path.is_file():
        return
    try:
        data = path.read_bytes()
    except OSError:
        return
    if len(data) < 100:
        return
    page_size = struct.unpack(">H", data[16:18])[0]
    if page_size == 1:
        page_size = 65536
    if page_size <= 0 or len(data) % page_size:
        return
    page_count = len(data) // page_size
    first_trunk = struct.unpack(">I", data[32:36])[0]
    freelist_count = struct.unpack(">I", data[36:40])[0]
    if first_trunk == 0 and freelist_count == 0:
        return

    from brain.health.anomaly import BrainIntegrityError

    def bad(detail: str) -> BrainIntegrityError:
        return BrainIntegrityError(str(db_path), f"freelist validation: {detail}")

    seen: set[int] = set()
    trunk = first_trunk
    while trunk:
        if trunk < 2 or trunk > page_count:
            raise bad(f"trunk page {trunk} out of range 2..{page_count}")
        if trunk in seen:
            raise bad(f"page {trunk} appears twice in the freelist")
        seen.add(trunk)
        off = (trunk - 1) * page_size
        next_trunk, leaf_count = struct.unpack(">II", data[off : off + 8])
        if leaf_count > (page_size - 8) // 4:
            raise bad(f"freelist leaf count {leaf_count} too large on page {trunk}")
        for i in range(leaf_count):
            leaf = struct.unpack(">I", data[off + 8 + 4 * i : off + 12 + 4 * i])[0]
            if leaf < 2 or leaf > page_count:
                raise bad(f"freelist page {leaf} out of range 2..{page_count}")
            if leaf in seen:
                raise bad(f"page {leaf} appears twice in the freelist")
            seen.add(leaf)
        trunk = next_trunk
    if len(seen) != freelist_count:
        raise bad(f"header freelist count is {freelist_count} but the chain holds {len(seen)} pages")
    try:
        live = {int(row[0]) for row in conn.execute("SELECT pageno FROM dbstat")}
    except sqlite3.Error:
        live = {
            int(row[0])
            for row in conn.execute("SELECT rootpage FROM sqlite_master WHERE rootpage > 0")
        }
    overlap = seen & live
    if overlap:
        raise bad(f"freelist names live page(s) {sorted(overlap)}")


def check_integrity(conn: sqlite3.Connection, db_path: str | Path, *, caller: str) -> None:
    """Run `PRAGMA integrity_check` (with the transient-error retry) and raise
    `BrainIntegrityError` if the result is not `[("ok",)]`.

    Does not close `conn`; the caller's close guard does. Exported so that a
    scheduler can run the same check without copying this block.
    """
    result = integrity_retry.run_integrity_check_with_retry(conn, db_path, caller=caller)
    if result != [("ok",)]:
        detail = "; ".join(str(row[0]) for row in result)
        from brain.health.anomaly import BrainIntegrityError

        raise BrainIntegrityError(str(db_path), detail)
    _validate_freelist(conn, db_path)


def open_store_connection(
    db_path: str | Path,
    *,
    caller: str,
    integrity_check: bool,
    profile: OpenProfile | None = None,
    setup: Callable[[sqlite3.Connection], None] | None = None,
) -> sqlite3.Connection:
    """Open `db_path` and return the connection; on any failure close it and re-raise.

    `caller` names the store in the integrity-retry log line. `integrity_check` has
    no default on purpose (see the module docstring). `setup(conn)` is the store's own
    tail (row factory, schema, migrations, commits) and runs last, inside the guard.
    No `profile` means `default_profile()`, built now.
    """
    if profile is None:
        profile = default_profile()
    conn = sqlite3.connect(str(db_path), timeout=profile.busy_timeout_s, factory=PrivateTextConnection)
    with close_on_error(conn):
        if integrity_check:
            check_integrity(conn, db_path, caller=caller)
        if profile.wal_fallback:
            try:
                conn.execute("PRAGMA journal_mode = WAL")
            except sqlite3.OperationalError:
                pass
        else:
            conn.execute("PRAGMA journal_mode = WAL")
        conn.execute(f"PRAGMA busy_timeout = {int(profile.busy_timeout_s * 1000)}")
        if setup is not None:
            setup(conn)
    return conn
