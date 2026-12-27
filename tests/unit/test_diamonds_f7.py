"""Diamonds-remix F7 (app/CI) regression tests: #970, #895.

Each test fails on the pre-fix code for the reason stated in its docstring.
"""

from __future__ import annotations

import difflib
import importlib.util
import sqlite3
import tracemalloc
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def _load_guard():
    spec = importlib.util.spec_from_file_location(
        "guard_test_growth_rules", REPO / "scripts" / "guard_test_growth_rules.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    import sys

    sys.modules[spec.name] = module  # dataclasses in the guard resolve via sys.modules
    spec.loader.exec_module(module)
    return module


def _reference_duplicates(new, pool, threshold=0.9, min_tokens=20):
    """The pre-fix algorithm (per-pair ``seen`` set), as the behaviour oracle:
    the fix must report exactly the same pairs."""
    found = []
    seen: set[frozenset[str]] = set()
    for a, a_tokens in new.items():
        if len(a_tokens) < min_tokens:
            continue
        for b, b_tokens in pool.items():
            pair = frozenset((a, b))
            if a == b or pair in seen or len(b_tokens) < min_tokens:
                continue
            seen.add(pair)
            sm = difflib.SequenceMatcher(None, a_tokens, b_tokens, autojunk=False)
            if sm.real_quick_ratio() < threshold or sm.quick_ratio() < threshold:
                continue
            ratio = sm.ratio()
            if ratio >= threshold:
                found.append((a, b, ratio))
    return sorted(found, key=lambda t: -t[2])


def _tokens(tag: str, n: int = 25) -> list[str]:
    return [f"{tag}_{i}" for i in range(n)]


# ---------------------------------------------------------------- #970


def test_970_likely_duplicates_reports_the_same_pairs_as_before() -> None:
    """Behaviour preservation: dropping the per-pair seen set must not change
    which duplicate pairs are reported."""
    guard = _load_guard()
    base = _tokens("shared")
    near = base[:24] + ["shared_extra"]  # 24/25 shared -> ratio >= 0.9
    new = {
        "tests/test_a.py::test_dup": near,
        "tests/test_b.py::test_unique": _tokens("unique_b"),
        "tests/test_c.py::test_short": _tokens("short", 5),  # below min_tokens
    }
    pool = {
        "tests/test_old.py::test_orig": base,
        "tests/test_old.py::test_other": _tokens("other"),
        "tests/test_b.py::test_unique": _tokens("unique_b"),  # same key: skipped
    }
    assert guard.likely_duplicates(new, pool) == _reference_duplicates(new, pool)
    assert guard.likely_duplicates(new, pool)  # the near-duplicate is found
    # Same dict on both sides (the pool includes the new tests' own files):
    # the reverse of a pair must not be reported a second time.
    both = {"tests/test_a.py::test_dup": near, "tests/test_old.py::test_orig": base}
    assert guard.likely_duplicates(both, both) == _reference_duplicates(both, both)
    assert [t[:2] for t in guard.likely_duplicates(both, both)] == [
        ("tests/test_a.py::test_dup", "tests/test_old.py::test_orig")
    ]


def test_970_likely_duplicates_memory_does_not_grow_with_pair_count() -> None:
    """Pre-fix, every compared pair (including quick-ratio rejects) was added
    to a ``seen`` set of frozensets, so memory grew with the number of PAIRS
    (~13M on PR #881). With every pair rejected by the quick ratios, the fixed
    function retains almost nothing."""
    guard = _load_guard()
    n = 250
    new = {f"tests/test_new{i}.py::test_x": _tokens(f"new{i}") for i in range(n)}
    pool = {f"tests/test_pool{i}.py::test_y": _tokens(f"pool{i}") for i in range(n)}
    tracemalloc.start()
    try:
        found = guard.likely_duplicates(new, pool)
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert found == []
    # 62,500 rejected pairs: the old seen set alone held several MB of
    # frozensets; the fixed scan should stay far under 2 MB of peak retention.
    assert peak < 2_000_000, f"peak retained memory {peak} bytes for {n * n} rejected pairs"


def test_970_pair_renames_still_pairs_a_renamed_test() -> None:
    """pair_renames is out of scope for the fix and must keep working."""
    guard = _load_guard()
    body = _tokens("renamed")
    vanished = {"tests/test_old.py::test_before": body}
    fresh = {"tests/test_new.py::test_after": list(body), "tests/test_new.py::test_far": _tokens("far")}
    pairs = guard.pair_renames(vanished, fresh)
    assert [(v, f) for v, f, _r in pairs] == [("tests/test_old.py::test_before", "tests/test_new.py::test_after")]


# ---------------------------------------------------------------- #895


def test_895_storage_failures_get_the_storage_error_code() -> None:
    """Pre-fix, _chat_error_code returned provider_failed for every
    unrecognised failure, so a locked/full database told the user to check
    their Claude sign-in."""
    from brain.bridge.server import _chat_error_code

    assert _chat_error_code(sqlite3.OperationalError("database is locked")) == "storage_error"
    assert _chat_error_code(sqlite3.DatabaseError("database disk image is malformed")) == "storage_error"
    assert _chat_error_code(OSError(28, "No space left on device")) == "storage_error"


def test_895_unrecognised_failures_stay_provider_failed() -> None:
    from brain.bridge.server import _chat_error_code

    assert _chat_error_code(RuntimeError("something else entirely")) == "provider_failed"
