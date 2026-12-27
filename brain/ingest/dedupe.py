"""SP-4 DEDUPE stage — cosine-similarity check against existing memories.

Sources vectors off the memories row / warm matrix (F1 #259).

  - EXISTING vectors: every active, currently-embedded row in `store`'s
    memories.db, via the process-wide warm matrix
    (`build_embedding_matrix(store.db_path).snapshot()`). Pre-migration /
    pre-backfill most rows have `embedding IS NULL`, so this set can be
    sparse — dedup then simply finds fewer semantic near-dups, the same
    graceful degradation semantic recall has while the backfill catches up.
    We deliberately do NOT embed-on-read to fill gaps here.
  - CANDIDATE vector: the transient, not-yet-committed `text` is embedded
    DIRECTLY via `get_ready_embedding_provider().embed(text)`, so there is no
    cache row to write (and therefore nothing to undo if the item's commit
    later fails). In the bridge, while the model is not built (its download
    runs on one background thread, #833) the item is let through.

Both the matrix and the provider key off the SAME current model id
(`model_tier.model_for_tier(TIER_EMBEDDING)`), so a row left over from a
prior/different embedding model is never loaded into the comparison — the
matrix's own build query already filters to the current model id.

Any exception during the process (matrix build, provider embed, etc.) is
caught and logged; we return False on failure (safe default — at worst we
commit a near-duplicate) rather than crashing the pipeline.
"""

from __future__ import annotations

import logging

from brain.memory import embeddings as embeddings_mod
from brain.memory.embedding_matrix import build_embedding_matrix
from brain.memory.embeddings import cosine_similarity
from brain.memory.store import MemoryStore

logger = logging.getLogger(__name__)

DEFAULT_DEDUP_THRESHOLD = 0.88


def _entry_session(entry: dict) -> str | None:
    """The session a pending-queue entry was extracted from, when the entry
    records one. The pipeline's marker is the memory's own provenance:
    ``commit_item`` stamps ``metadata["source_summary"]`` with
    ``"conversation:<session_id>"`` and ``Memory.to_dict`` carries metadata
    into the queue entry verbatim. (A ``session=<id>`` marker in ``_source``
    or a direct ``session_id`` field is also honoured.) Entries enqueued by
    other paths (Pass 2, gate-deferred) carry no session marker and
    return None."""
    direct = entry.get("session_id")
    if isinstance(direct, str) and direct:
        return direct
    metadata = entry.get("metadata")
    if isinstance(metadata, dict):
        nested = metadata.get("session_id")
        if isinstance(nested, str) and nested:
            return nested
        # commit_item stamps every pipeline-committed memory with
        # metadata["source_summary"] == "conversation:<session_id>", and
        # Memory.to_dict carries metadata into the queue entry verbatim.
        summary = metadata.get("source_summary")
        if isinstance(summary, str) and summary.startswith("conversation:"):
            return summary[len("conversation:"):] or None
    for key in ("_source", "source"):
        raw = entry.get(key)
        if isinstance(raw, str) and raw.startswith("session="):
            return raw[len("session="):] or None
    return None


def _pending_candidate_texts(store: MemoryStore, session_id: str | None = None) -> list[str]:
    """The content of every candidate waiting in the persona's pending queue
    (#306): the queue file plus the unsettled entries of a claimed batch.
    An in-memory store has no persona directory and therefore no queue.

    When ``session_id`` is given, the comparison is scoped to that session
    (#524: ingest dedup is per-session-and-per-text — the same text extracted
    in a different session is a different candidate). Entries that record no
    session (Pass 2's, gate-deferred) are always included: #306's double-
    commit scenario is exactly a marker-less Pass-2 memory meeting the
    snapshot path, so an unmarked entry must still be seen."""
    from brain.memory.pending import PendingQueue

    try:
        queue = PendingQueue(store.persona_dir)
    except ValueError:
        return []
    texts: list[str] = []
    for entry in queue.candidate_entries():
        if session_id is not None:
            entry_session = _entry_session(entry)
            if entry_session is not None and entry_session != session_id:
                continue
        content = entry.get("content")
        if isinstance(content, str) and content:
            texts.append(content)
    return texts


def is_duplicate(
    text: str,
    *,
    store: MemoryStore,
    threshold: float = DEFAULT_DEDUP_THRESHOLD,
    session_id: str | None = None,
) -> bool:
    """Cosine-similarity check against the persona's existing row-embedded memories.

    1. Snapshot the warm matrix's currently-embedded vectors for this store.
       If none exist yet (cold-start / pre-backfill), return False.
    2. Embed ``text`` directly through the production provider (no cache
       row written).
    3. Return True if max cosine similarity against the snapshot >= threshold.

    Any exception during the process is caught and logged; we return False
    on failure (safe default — at worst we commit a near-duplicate).
    """
    try:
        existing = build_embedding_matrix(store.db_path).snapshot()

        # #306: a Pass-2 memory still waiting in the pending queue is not a
        # committed row, so the matrix snapshot cannot see it — the same
        # moment extracted by the snapshot path would be committed twice.
        # Compare against the queue's candidate texts too, scoped to the
        # caller's session when one is given (#524).
        pending_texts = _pending_candidate_texts(store, session_id=session_id)
        if not existing and not pending_texts:
            return False

        # Looked up via the MODULE (not a bare imported name) so a test's
        # monkeypatch on `embeddings.build_embedding_provider` is honored —
        # mirrors `MemoryStore.embed_row`'s identical dynamic lookup.
        # In the bridge this never waits for the model's download: not built yet raises at once (#833).
        provider = embeddings_mod.get_ready_embedding_provider()
        candidate = provider.embed(text).astype("float32")

        max_sim = 0.0
        for stored_vec in existing.values():
            sim = cosine_similarity(candidate, stored_vec)
            if sim > max_sim:
                max_sim = sim
            if max_sim >= threshold:
                return True
        for pending_text in pending_texts:
            sim = cosine_similarity(candidate, provider.embed(pending_text).astype("float32"))
            if sim > max_sim:
                max_sim = sim
            if max_sim >= threshold:
                return True

        return max_sim >= threshold

    except embeddings_mod.EmbeddingNotReadyError:
        logger.debug("is_duplicate: the embedding model is not built yet, letting item through")
        return False
    except Exception as exc:  # noqa: BLE001
        logger.warning("is_duplicate: error during similarity check, letting item through: %s", exc)
        return False
