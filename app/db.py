"""SQLite persistence for scores, immutable revision snapshots, and annotations.

Every score edit inserts a new revision snapshot.  Annotations live in their
own table keyed by the *current* occurrence id; when an edit removes an
occurrence, its annotation is moved row-for-row into ``removed_annotations``
and is never re-attached automatically if the edit is later reverted.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from .domain import (
    NormalizedScore,
    build_performance,
    canonical_json,
    find_contiguous_sublist,
    normalize_definition,
    occurrence_id,
    occurrence_map,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS scores (
    id               TEXT PRIMARY KEY,
    title            TEXT NOT NULL,
    current_revision INTEGER NOT NULL,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS revisions (
    score_id      TEXT NOT NULL REFERENCES scores(id) ON DELETE CASCADE,
    revision      INTEGER NOT NULL,
    title         TEXT NOT NULL,
    definition    TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    PRIMARY KEY (score_id, revision)
);

CREATE TABLE IF NOT EXISTS annotations (
    id              TEXT PRIMARY KEY,
    score_id        TEXT NOT NULL REFERENCES scores(id) ON DELETE CASCADE,
    occurrence_id   TEXT NOT NULL,
    measure_id      TEXT NOT NULL,
    text            TEXT NOT NULL,
    base_revision   INTEGER,
    created_revision INTEGER NOT NULL,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    UNIQUE (score_id, occurrence_id)
);

CREATE TABLE IF NOT EXISTS removed_annotations (
    id                TEXT PRIMARY KEY,
    score_id          TEXT NOT NULL REFERENCES scores(id) ON DELETE CASCADE,
    annotation_id     TEXT NOT NULL,
    occurrence_id     TEXT NOT NULL,
    measure_id        TEXT NOT NULL,
    text              TEXT NOT NULL,
    removed_revision  INTEGER NOT NULL,
    reason            TEXT NOT NULL,
    removed_at        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS submissions (
    id                TEXT PRIMARY KEY,
    score_id          TEXT NOT NULL REFERENCES scores(id) ON DELETE CASCADE,
    base_revision     INTEGER,
    applied_revision  INTEGER NOT NULL,
    accepted_count    INTEGER NOT NULL,
    rejected_count    INTEGER NOT NULL,
    rejected_json     TEXT NOT NULL,
    created_at        TEXT NOT NULL
);

-- 指挥圈定的连奏补练段：按圈定时的谱版本（revision）与首尾展开步号登记，
-- 同时固化两端的 occurrence_id，改谱后用它在当前谱中找回原来的经过。
CREATE TABLE IF NOT EXISTS legato_segments (
    id                  TEXT PRIMARY KEY,
    score_id            TEXT NOT NULL REFERENCES scores(id) ON DELETE CASCADE,
    revision            INTEGER NOT NULL,
    start_step          INTEGER NOT NULL,
    end_step            INTEGER NOT NULL,
    start_occurrence_id TEXT NOT NULL,
    end_occurrence_id   TEXT NOT NULL,
    note                TEXT,
    created_at          TEXT NOT NULL
);

-- 每次实练：登记实际用的谱版本与走过的首尾步号；喊停步号可事后补记。
CREATE TABLE IF NOT EXISTS practice_runs (
    id                 TEXT PRIMARY KEY,
    score_id           TEXT NOT NULL REFERENCES scores(id) ON DELETE CASCADE,
    run_number         INTEGER NOT NULL,
    revision           INTEGER NOT NULL,
    first_step         INTEGER NOT NULL,
    last_step          INTEGER NOT NULL,
    stop_after_step    INTEGER,
    note               TEXT,
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL,
    UNIQUE (score_id, run_number)
);

CREATE INDEX IF NOT EXISTS idx_annotations_score
    ON annotations(score_id);
CREATE INDEX IF NOT EXISTS idx_removed_score
    ON removed_annotations(score_id, removed_revision);
CREATE INDEX IF NOT EXISTS idx_revisions_score
    ON revisions(score_id, revision);
CREATE INDEX IF NOT EXISTS idx_legato_segments_score
    ON legato_segments(score_id);
CREATE INDEX IF NOT EXISTS idx_practice_runs_score
    ON practice_runs(score_id);
"""

_initialized: set[str] = set()


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def new_id() -> str:
    return str(uuid.uuid4())


def _resolve(path: str | Path) -> str:
    return str(Path(path).expanduser().resolve())


def connect(path: str | Path) -> sqlite3.Connection:
    target = _resolve(path)
    Path(target).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(target, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def init_db(path: str | Path) -> None:
    target = _resolve(path)
    if target in _initialized:
        return
    conn = connect(target)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)
    finally:
        conn.close()
    _initialized.add(target)


@contextmanager
def transaction(path: str | Path) -> Iterator[sqlite3.Connection]:
    conn = connect(path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


@contextmanager
def read_snapshot(path: str | Path) -> Iterator[sqlite3.Connection]:
    """Pin one read transaction so a whole answer sees one point-in-time view.

    The checklist must judge every segment against the *same* current score
    revision and the *same* set of practice runs, even when rescoring and
    stop-note edits interleave with queries.  SQLite's deferred read
    transaction holds a snapshot from its first read for its whole life.
    """

    conn = connect(path)
    try:
        conn.execute("BEGIN")
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def _row_to_annotation(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "occurrence_id": row["occurrence_id"],
        "measure_id": row["measure_id"],
        "text": row["text"],
        "base_revision": row["base_revision"],
        "created_revision": row["created_revision"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _row_to_removed(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "annotation_id": row["annotation_id"],
        "occurrence_id": row["occurrence_id"],
        "measure_id": row["measure_id"],
        "text": row["text"],
        "removed_revision": row["removed_revision"],
        "reason": row["reason"],
        "removed_at": row["removed_at"],
    }


def _definition_of(current: NormalizedScore) -> str:
    return canonical_json(current.definition())


def _load_score(conn: sqlite3.Connection, score_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM scores WHERE id = ?", (score_id,)).fetchone()
    if row is None:
        raise KeyError(score_id)
    return row


def _load_revision(
    conn: sqlite3.Connection, score_id: str, revision: int
) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM revisions WHERE score_id = ? AND revision = ?",
        (score_id, revision),
    ).fetchone()
    if row is None:
        raise KeyError((score_id, revision))
    return row


def _annotation_map(conn: sqlite3.Connection, score_id: str) -> dict[str, list[dict[str, Any]]]:
    rows = conn.execute(
        "SELECT * FROM annotations WHERE score_id = ? ORDER BY created_at, id",
        (score_id,),
    ).fetchall()
    result: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        result.setdefault(row["occurrence_id"], []).append(_row_to_annotation(row))
    return result


def create_score(
    path: str | Path,
    definition: NormalizedScore,
) -> dict[str, Any]:
    score_id = new_id()
    stamp = now()
    with transaction(path) as conn:
        conn.execute(
            "INSERT INTO scores (id, title, current_revision, created_at, updated_at)"
            " VALUES (?, ?, 1, ?, ?)",
            (score_id, definition.title, stamp, stamp),
        )
        conn.execute(
            "INSERT INTO revisions (score_id, revision, title, definition, created_at)"
            " VALUES (?, 1, ?, ?, ?)",
            (score_id, definition.title, _definition_of(definition), stamp),
        )
    return score_detail(path, score_id)


def list_scores(path: str | Path) -> list[dict[str, Any]]:
    conn = connect(path)
    try:
        rows = conn.execute(
            "SELECT * FROM scores ORDER BY created_at DESC, id"
        ).fetchall()
        result = []
        for row in rows:
            counts = conn.execute(
                "SELECT (SELECT COUNT(*) FROM annotations a WHERE a.score_id = s.id)"
                " AS active,"
                " (SELECT COUNT(*) FROM removed_annotations r WHERE r.score_id = s.id)"
                " AS removed"
                " FROM scores s WHERE s.id = ?",
                (row["id"],),
            ).fetchone()
            result.append(
                {
                    "score_id": row["id"],
                    "title": row["title"],
                    "current_revision": row["current_revision"],
                    "created_at": row["created_at"],
                    "updated_at": row["updated_at"],
                    "active_annotations": counts["active"],
                    "removed_annotations": counts["removed"],
                }
            )
        return result
    finally:
        conn.close()


def score_detail(path: str | Path, score_id: str) -> dict[str, Any]:
    conn = connect(path)
    try:
        row = _load_score(conn, score_id)
        revision_row = _load_revision(conn, score_id, row["current_revision"])
        score = normalize_definition(
            json.loads(revision_row["definition"])
        )
        revisions = conn.execute(
            "SELECT revision, created_at FROM revisions"
            " WHERE score_id = ? ORDER BY revision",
            (score_id,),
        ).fetchall()
        active = conn.execute(
            "SELECT COUNT(*) AS c FROM annotations WHERE score_id = ?",
            (score_id,),
        ).fetchone()["c"]
        removed = conn.execute(
            "SELECT COUNT(*) AS c FROM removed_annotations WHERE score_id = ?",
            (score_id,),
        ).fetchone()["c"]
        return {
            "score_id": row["id"],
            "title": row["title"],
            "current_revision": row["current_revision"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "definition": score.definition(),
            "sections": score.public_sections(),
            "revisions": [
                {"revision": r["revision"], "created_at": r["created_at"]}
                for r in revisions
            ],
            "active_annotations": active,
            "removed_annotations": removed,
        }
    finally:
        conn.close()


def get_performance(
    path: str | Path,
    score_id: str,
    revision: int | None = None,
    include_annotations: bool = False,
) -> dict[str, Any]:
    conn = connect(path)
    try:
        score_row = _load_score(conn, score_id)
        target_revision = revision or score_row["current_revision"]
        revision_row = _load_revision(conn, score_id, target_revision)
        score = normalize_definition(
            json.loads(revision_row["definition"])
        )
        annotations = (
            _annotation_map(conn, score_id) if include_annotations else None
        )
        performance = build_performance(
            score,
            score_id=score_id,
            revision=target_revision,
            is_current=target_revision == score_row["current_revision"],
            annotations_by_occurrence=annotations,
            include_annotations=include_annotations,
        )
        performance["sections"] = score.public_sections()
        return performance
    finally:
        conn.close()


def rescore(
    path: str | Path,
    score_id: str,
    new_definition: NormalizedScore,
) -> dict[str, Any]:
    """Replace the score, reconciling live annotations by occurrence id."""

    with transaction(path) as conn:
        score_row = _load_score(conn, score_id)
        old_row = _load_revision(conn, score_id, score_row["current_revision"])
        old_definition = old_row["definition"]
        new_definition_json = _definition_of(new_definition)
        stamp = now()

        if old_definition == new_definition_json:
            annotations = _annotation_map(conn, score_id)
            performance = build_performance(
                new_definition,
                score_id=score_id,
                revision=score_row["current_revision"],
                is_current=True,
            )
            return {
                "score_id": score_id,
                "revision": score_row["current_revision"],
                "previous_revision": score_row["current_revision"],
                "changed": False,
                "total_steps": performance["total_steps"],
                "kept_annotations": [
                    a for bucket in annotations.values() for a in bucket
                ],
                "removed_annotations": [],
            }

        new_map = occurrence_map(new_definition)
        new_revision = score_row["current_revision"] + 1

        conn.execute(
            "INSERT INTO revisions (score_id, revision, title, definition, created_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (score_id, new_revision, new_definition.title, new_definition_json, stamp),
        )
        conn.execute(
            "UPDATE scores SET title = ?, current_revision = ?, updated_at = ?"
            " WHERE id = ?",
            (new_definition.title, new_revision, stamp, score_id),
        )

        rows = conn.execute(
            "SELECT * FROM annotations WHERE score_id = ? ORDER BY created_at, id",
            (score_id,),
        ).fetchall()
        kept: list[dict[str, Any]] = []
        removed: list[dict[str, Any]] = []
        for row in rows:
            oid = row["occurrence_id"]
            if oid in new_map:
                kept.append(_row_to_annotation(row))
                continue
            removed_row = {
                "id": new_id(),
                "annotation_id": row["id"],
                "occurrence_id": oid,
                "measure_id": row["measure_id"],
                "text": row["text"],
                "removed_revision": new_revision,
                "reason": "occurrence_removed",
                "removed_at": stamp,
            }
            conn.execute(
                "INSERT INTO removed_annotations"
                " (id, score_id, annotation_id, occurrence_id, measure_id, text,"
                "  removed_revision, reason, removed_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    removed_row["id"],
                    score_id,
                    removed_row["annotation_id"],
                    removed_row["occurrence_id"],
                    removed_row["measure_id"],
                    removed_row["text"],
                    removed_row["removed_revision"],
                    removed_row["reason"],
                    removed_row["removed_at"],
                ),
            )
            conn.execute(
                "DELETE FROM annotations WHERE id = ?", (row["id"],)
            )
            removed.append(removed_row)

        performance = build_performance(
            new_definition,
            score_id=score_id,
            revision=new_revision,
            is_current=True,
        )
        return {
            "score_id": score_id,
            "revision": new_revision,
            "previous_revision": score_row["current_revision"],
            "changed": True,
            "title": new_definition.title,
            "total_steps": performance["total_steps"],
            "kept_annotations": kept,
            "removed_annotations": removed,
        }


def get_annotations(path: str | Path, score_id: str) -> dict[str, Any]:
    conn = connect(path)
    try:
        score_row = _load_score(conn, score_id)
        revision_row = _load_revision(conn, score_id, score_row["current_revision"])
        score = normalize_definition(
            json.loads(revision_row["definition"])
        )
        occurrences = occurrence_map(score)
        rows = conn.execute(
            "SELECT * FROM annotations WHERE score_id = ? ORDER BY created_at, id",
            (score_id,),
        ).fetchall()
        items = []
        for row in rows:
            item = _row_to_annotation(row)
            item["occurrence"] = occurrences.get(row["occurrence_id"])
            items.append(item)
        return {
            "score_id": score_id,
            "revision": score_row["current_revision"],
            "count": len(items),
            "annotations": items,
        }
    finally:
        conn.close()


def get_removed_annotations(path: str | Path, score_id: str) -> dict[str, Any]:
    conn = connect(path)
    try:
        _load_score(conn, score_id)
        rows = conn.execute(
            "SELECT * FROM removed_annotations WHERE score_id = ?"
            " ORDER BY removed_revision, removed_at, id",
            (score_id,),
        ).fetchall()
        return {
            "score_id": score_id,
            "count": len(rows),
            "removed_annotations": [_row_to_removed(row) for row in rows],
        }
    finally:
        conn.close()


def get_submissions(path: str | Path, score_id: str) -> dict[str, Any]:
    conn = connect(path)
    try:
        _load_score(conn, score_id)
        rows = conn.execute(
            "SELECT * FROM submissions WHERE score_id = ?"
            " ORDER BY created_at, id",
            (score_id,),
        ).fetchall()
        items = []
        for row in rows:
            items.append(
                {
                    "id": row["id"],
                    "base_revision": row["base_revision"],
                    "applied_revision": row["applied_revision"],
                    "accepted_count": row["accepted_count"],
                    "rejected_count": row["rejected_count"],
                    "rejected": json.loads(row["rejected_json"]),
                    "created_at": row["created_at"],
                }
            )
        return {"score_id": score_id, "count": len(items), "submissions": items}
    finally:
        conn.close()


def _resolve_occurrence(
    score: NormalizedScore,
    current_map: dict[str, dict[str, Any]],
    base_occurrences: list[dict[str, Any]] | None,
    item: dict[str, Any],
) -> tuple[str | None, dict[str, Any] | None, str | None]:
    """Resolve an annotation reference to a current occurrence id.

    ``current_map`` is the score exactly as it exists at write time.
    ``base_occurrences`` (from ``base_revision``) is only used to translate an
    old-order ``step_index`` into an occurrence id.  Either way the resulting
    occurrence must still exist in the current score, otherwise it is rejected.

    Returns (occurrence_id, occurrence_payload, rejection_reason).
    """

    oid = item.get("occurrence_id")
    passes = item.get("passes")
    chain = None
    if passes is not None:
        chain = tuple((int(p["number"]), int(p["pass"])) for p in passes)

    step_index = item.get("step_index")
    if step_index is not None:
        if base_occurrences is None:
            return None, None, "step_index_requires_base_revision"
        if step_index > len(base_occurrences):
            return None, None, "step_index_out_of_range"
        oid = base_occurrences[step_index - 1]["occurrence_id"]
        payload = current_map.get(oid)
        if payload is None:
            return None, None, "occurrence_not_in_current_score"
        return oid, payload, None

    if oid is not None:
        payload = current_map.get(oid)
        if payload is None:
            return None, None, "occurrence_not_in_current_score"
        if item.get("measure_id") is not None and item["measure_id"] != payload["measure_id"]:
            return None, None, "occurrence_payload_mismatch"
        if chain is not None:
            expected = tuple((p["number"], p["pass"]) for p in payload["passes"])
            if chain != expected:
                return None, None, "occurrence_payload_mismatch"
        return oid, payload, None

    measure_id = item.get("measure_id")
    if measure_id is None or chain is None:
        return None, None, "missing_occurrence_reference"
    if measure_id not in {m.id for m in score.measures}:
        return None, None, "unknown_measure"
    derived = occurrence_id(measure_id, chain)
    payload = current_map.get(derived)
    if payload is None:
        return None, None, "occurrence_not_in_current_score"
    return derived, payload, None


def submit_annotations(
    path: str | Path,
    score_id: str,
    items: list[dict[str, Any]],
    base_revision: int | None = None,
) -> dict[str, Any]:
    """Accept annotations against the *current* score revision.

    The optional base_revision records which old ordering the conductor was
    looking at.  It is audit metadata only: acceptance always checks the
    score as it exists now ("以写入时的谱为准").
    """

    with transaction(path) as conn:
        score_row = _load_score(conn, score_id)
        current_revision = score_row["current_revision"]
        if base_revision is not None:
            if base_revision < 1 or base_revision > current_revision:
                raise ValueError(
                    f"base_revision {base_revision} 不在 1..{current_revision}"
                )
            _load_revision(conn, score_id, base_revision)

        score = normalize_definition(
            json.loads(
                _load_revision(conn, score_id, current_revision)["definition"]
            )
        )
        current_map = occurrence_map(score)

        base_occurrences = None
        if base_revision is not None:
            base_score = normalize_definition(
                json.loads(
                    _load_revision(conn, score_id, base_revision)["definition"]
                )
            )
            base_occurrences = build_performance(
                base_score,
                score_id=score_id,
                revision=base_revision,
                is_current=base_revision == current_revision,
            )["steps"]

        stamp = now()
        accepted: list[dict[str, Any]] = []
        rejected: list[dict[str, Any]] = []
        for index, item in enumerate(items):
            oid, payload, reason = _resolve_occurrence(
                score, current_map, base_occurrences, item
            )
            if reason is not None:
                rejected.append(
                    {
                        "index": index,
                        "occurrence_id": item.get("occurrence_id"),
                        "measure_id": item.get("measure_id"),
                        "step_index": item.get("step_index"),
                        "reason": reason,
                    }
                )
                continue

            existing = conn.execute(
                "SELECT * FROM annotations WHERE score_id = ? AND occurrence_id = ?",
                (score_id, oid),
            ).fetchone()
            if existing is None:
                annotation_id = new_id()
                conn.execute(
                    "INSERT INTO annotations"
                    " (id, score_id, occurrence_id, measure_id, text, base_revision,"
                    "  created_revision, created_at, updated_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        annotation_id,
                        score_id,
                        oid,
                        payload["measure_id"],
                        item["text"],
                        base_revision,
                        current_revision,
                        stamp,
                        stamp,
                    ),
                )
                action = "created"
            else:
                annotation_id = existing["id"]
                conn.execute(
                    "UPDATE annotations SET text = ?, updated_at = ? WHERE id = ?",
                    (item["text"], stamp, annotation_id),
                )
                action = "updated"

            row = conn.execute(
                "SELECT * FROM annotations WHERE id = ?", (annotation_id,)
            ).fetchone()
            accepted_item = _row_to_annotation(row)
            accepted_item["occurrence"] = payload
            accepted.append(
                {
                    "index": index,
                    "occurrence_id": oid,
                    "action": action,
                    "annotation": accepted_item,
                }
            )

        submission_id = new_id()
        conn.execute(
            "INSERT INTO submissions"
            " (id, score_id, base_revision, applied_revision, accepted_count,"
            "  rejected_count, rejected_json, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                submission_id,
                score_id,
                base_revision,
                current_revision,
                len(accepted),
                len(rejected),
                canonical_json(rejected),
                stamp,
            ),
        )
        return {
            "submission_id": submission_id,
            "score_id": score_id,
            "base_revision": base_revision,
            "applied_revision": current_revision,
            "accepted_count": len(accepted),
            "rejected_count": len(rejected),
            "all_rejected": len(accepted) == 0 and len(rejected) > 0,
            "accepted": accepted,
            "rejected": rejected,
        }


def _revision_steps(
    conn: sqlite3.Connection, score_id: str, revision: int
) -> list[dict[str, Any]]:
    """Expand one immutable revision snapshot into ordered performance steps."""

    revision_row = _load_revision(conn, score_id, revision)
    score = normalize_definition(json.loads(revision_row["definition"]))
    return build_performance(
        score,
        score_id=score_id,
        revision=revision,
        is_current=False,
    )["steps"]


def _row_to_segment(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "score_id": row["score_id"],
        "revision": row["revision"],
        "start_step": row["start_step"],
        "end_step": row["end_step"],
        "start_occurrence_id": row["start_occurrence_id"],
        "end_occurrence_id": row["end_occurrence_id"],
        "note": row["note"],
        "created_at": row["created_at"],
    }


def _row_to_run(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "score_id": row["score_id"],
        "run_number": row["run_number"],
        "revision": row["revision"],
        "first_step": row["first_step"],
        "last_step": row["last_step"],
        "stop_after_step": row["stop_after_step"],
        "note": row["note"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def create_legato_segment(
    path: str | Path,
    score_id: str,
    start_step: int,
    end_step: int,
    note: str | None = None,
) -> dict[str, Any]:
    """Circle a legato segment by step range on the *current* revision.

    Both boundary step numbers are validated on the current score and their
    occurrence ids are frozen, so later edits can be reconciled by identity
    rather than by ordinal position.
    """

    with transaction(path) as conn:
        score_row = _load_score(conn, score_id)
        revision = score_row["current_revision"]
        steps = _revision_steps(conn, score_id, revision)
        total = len(steps)
        if start_step < 1 or start_step > total:
            raise ValueError(f"start_step 必须在 1..{total} 之间")
        if end_step < 1 or end_step > total:
            raise ValueError(f"end_step 必须在 1..{total} 之间")
        if start_step > end_step:
            raise ValueError("start_step 不能晚于 end_step（首尾倒置）")

        segment_id = new_id()
        stamp = now()
        conn.execute(
            "INSERT INTO legato_segments"
            " (id, score_id, revision, start_step, end_step,"
            "  start_occurrence_id, end_occurrence_id, note, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                segment_id,
                score_id,
                revision,
                start_step,
                end_step,
                steps[start_step - 1]["occurrence_id"],
                steps[end_step - 1]["occurrence_id"],
                note,
                stamp,
            ),
        )
        row = conn.execute(
            "SELECT * FROM legato_segments WHERE id = ?", (segment_id,)
        ).fetchone()
        return _row_to_segment(row)


def list_legato_segments(path: str | Path, score_id: str) -> dict[str, Any]:
    conn = connect(path)
    try:
        _load_score(conn, score_id)
        rows = conn.execute(
            "SELECT * FROM legato_segments WHERE score_id = ?"
            " ORDER BY created_at, id",
            (score_id,),
        ).fetchall()
        return {
            "score_id": score_id,
            "count": len(rows),
            "segments": [_row_to_segment(row) for row in rows],
        }
    finally:
        conn.close()


def create_practice_run(
    path: str | Path,
    score_id: str,
    revision: int,
    first_step: int,
    last_step: int,
    note: str | None = None,
    stop_after_step: int | None = None,
) -> dict[str, Any]:
    """Register one actual run: which revision was played and which steps it
    actually walked (first/last).  The stop note may be supplied now or later.
    """

    with transaction(path) as conn:
        _load_score(conn, score_id)
        steps = _revision_steps(conn, score_id, revision)
        total = len(steps)
        if first_step < 1 or first_step > total:
            raise ValueError(f"first_step 必须在 1..{total} 之间")
        if last_step < 1 or last_step > total:
            raise ValueError(f"last_step 必须在 1..{total} 之间")
        if first_step > last_step:
            raise ValueError("first_step 不能晚于 last_step")
        if stop_after_step is not None:
            if stop_after_step < 1 or stop_after_step > total:
                raise ValueError(f"stop_after_step 必须在 1..{total} 之间")

        next_number = conn.execute(
            "SELECT COALESCE(MAX(run_number), 0) + 1 AS n"
            " FROM practice_runs WHERE score_id = ?",
            (score_id,),
        ).fetchone()["n"]
        run_id = new_id()
        stamp = now()
        conn.execute(
            "INSERT INTO practice_runs"
            " (id, score_id, run_number, revision, first_step, last_step,"
            "  stop_after_step, note, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                run_id,
                score_id,
                next_number,
                revision,
                first_step,
                last_step,
                stop_after_step,
                note,
                stamp,
                stamp,
            ),
        )
        row = conn.execute(
            "SELECT * FROM practice_runs WHERE id = ?", (run_id,)
        ).fetchone()
        return _row_to_run(row)


def list_practice_runs(path: str | Path, score_id: str) -> dict[str, Any]:
    conn = connect(path)
    try:
        _load_score(conn, score_id)
        rows = conn.execute(
            "SELECT * FROM practice_runs WHERE score_id = ?"
            " ORDER BY run_number",
            (score_id,),
        ).fetchall()
        return {
            "score_id": score_id,
            "count": len(rows),
            "runs": [_row_to_run(row) for row in rows],
        }
    finally:
        conn.close()


def update_practice_run_stop(
    path: str | Path,
    score_id: str,
    run_id: str,
    stop_after_step: int | None,
) -> dict[str, Any]:
    """Backfill (or clear) the step after which the conductor called a halt."""

    with transaction(path) as conn:
        _load_score(conn, score_id)
        row = conn.execute(
            "SELECT * FROM practice_runs WHERE id = ? AND score_id = ?",
            (run_id, score_id),
        ).fetchone()
        if row is None:
            raise KeyError(run_id)
        total = len(_revision_steps(conn, score_id, row["revision"]))
        if stop_after_step is not None and not (
            1 <= stop_after_step <= total
        ):
            raise ValueError(f"stop_after_step 必须在 1..{total} 之间")
        stamp = now()
        conn.execute(
            "UPDATE practice_runs SET stop_after_step = ?, updated_at = ?"
            " WHERE id = ?",
            (stop_after_step, stamp, run_id),
        )
        return _row_to_run(
            conn.execute(
                "SELECT * FROM practice_runs WHERE id = ?", (run_id,)
            ).fetchone()
        )


def _run_played_ids(
    run: dict[str, Any], steps_by_revision: dict[int, list[dict[str, Any]]]
) -> list[str]:
    """Occurrence ids this run actually played in order, honoring the halt.

    A halt recorded after step S truncates the run at S: nothing beyond S was
    really played, so a segment reaching past S can never be covered by it.
    """

    steps = steps_by_revision[run["revision"]]
    last = run["last_step"]
    if run["stop_after_step"] is not None:
        last = min(last, run["stop_after_step"])
    return [s["occurrence_id"] for s in steps[run["first_step"] - 1 : last]]


def legato_checklist(path: str | Path, score_id: str) -> dict[str, Any]:
    """Judge every circled segment against one point-in-time snapshot.

    Reconciliation rules:
      * the segment's frozen boundary occurrences must both still exist in the
        current score, otherwise it is "needs_reselect"
        (missing start / missing end / inverted after re-resolution);
      * otherwise one single run must cover the whole segment as a contiguous
        slice of the steps it really played (no halt inside the segment, every
        step matching measure id and full section/pass chains);
      * two runs are never stitched; a passing item carries the run number.
    """

    with read_snapshot(path) as conn:
        score_row = _load_score(conn, score_id)
        current_revision = score_row["current_revision"]
        current_steps = _revision_steps(conn, score_id, current_revision)
        current_index: dict[str, int] = {
            step["occurrence_id"]: idx
            for idx, step in enumerate(current_steps)
        }

        segment_rows = conn.execute(
            "SELECT * FROM legato_segments WHERE score_id = ?"
            " ORDER BY created_at, id",
            (score_id,),
        ).fetchall()
        run_rows = conn.execute(
            "SELECT * FROM practice_runs WHERE score_id = ? ORDER BY run_number",
            (score_id,),
        ).fetchall()

        needed_revisions = {current_revision}
        needed_revisions.update(run["revision"] for run in run_rows)
        steps_by_revision = {
            rev: _revision_steps(conn, score_id, rev)
            for rev in needed_revisions
        }
        runs = [_row_to_run(row) for row in run_rows]
        run_played = {
            run["id"]: _run_played_ids(run, steps_by_revision) for run in runs
        }

        items: list[dict[str, Any]] = []
        for row in segment_rows:
            segment = _row_to_segment(row)
            start_pos = current_index.get(segment["start_occurrence_id"])
            end_pos = current_index.get(segment["end_occurrence_id"])

            item: dict[str, Any] = {
                "segment_id": segment["id"],
                "circled_revision": segment["revision"],
                "start_step": segment["start_step"],
                "end_step": segment["end_step"],
                "start_occurrence_id": segment["start_occurrence_id"],
                "end_occurrence_id": segment["end_occurrence_id"],
                "note": segment["note"],
                "created_at": segment["created_at"],
            }

            if start_pos is None:
                item["status"] = "needs_reselect"
                item["reason"] = "start_occurrence_not_in_current_score"
                items.append(item)
                continue
            if end_pos is None:
                item["status"] = "needs_reselect"
                item["reason"] = "end_occurrence_not_in_current_score"
                items.append(item)
                continue
            if start_pos > end_pos:
                item["status"] = "needs_reselect"
                item["reason"] = "endpoints_inverted_in_current_score"
                item["current_start_index"] = start_pos + 1
                item["current_end_index"] = end_pos + 1
                items.append(item)
                continue

            segment_ids = [
                s["occurrence_id"]
                for s in current_steps[start_pos : end_pos + 1]
            ]
            matched: dict[str, Any] | None = None
            for run in runs:
                played = run_played[run["id"]]
                hit = find_contiguous_sublist(played, segment_ids)
                if hit is None:
                    continue
                # The matched slice must contain no halt between its steps.
                # _run_played_ids already truncates at the halt, so a full
                # contiguous match here guarantees the halt was not inside.
                matched = {
                    "run_id": run["id"],
                    "run_number": run["run_number"],
                    "run_revision": run["revision"],
                    "played_start_index": hit + 1,
                    "played_end_index": hit + len(segment_ids),
                }
                break

            if matched is not None:
                item["status"] = "passed"
                item["reason"] = None
                item["matched_run"] = matched
            else:
                item["status"] = "needs_practice"
                item["reason"] = "no_single_run_covered_full_segment"
            items.append(item)

        counts = {"passed": 0, "needs_practice": 0, "needs_reselect": 0}
        for item in items:
            counts[item["status"]] += 1

        return {
            "score_id": score_id,
            "current_revision": current_revision,
            "segments_total": len(items),
            "counts": counts,
            "items": items,
        }


def reset_all(path: str | Path) -> None:
    """Delete every score and its dependent rows (demo reset)."""

    with transaction(path) as conn:
        conn.execute("DELETE FROM practice_runs")
        conn.execute("DELETE FROM legato_segments")
        conn.execute("DELETE FROM submissions")
        conn.execute("DELETE FROM removed_annotations")
        conn.execute("DELETE FROM annotations")
        conn.execute("DELETE FROM revisions")
        conn.execute("DELETE FROM scores")


def seed_demo(path: str | Path) -> dict[str, Any]:
    """Create a demo score with two-level nesting and sample annotations."""

    from .domain import normalize_score

    definition = normalize_score(
        title="排练示范：主歌与副歌",
        measures=[
            {"id": f"m{i}", "label": f"{i}"} for i in range(1, 11)
        ],
        sections=[
            {"number": 1, "start_measure": "m2", "end_measure": "m9", "passes": 2,
             "label": "A 段"},
            {"number": 2, "start_measure": "m4", "end_measure": "m6", "passes": 3,
             "label": "B 段（内层）"},
        ],
    )
    detail = create_score(path, definition)
    score_id = detail["score_id"]
    performance = get_performance(path, score_id, include_annotations=False)
    first = performance["steps"][0]
    # Annotate one retained occurrence and one that disappears on rescore.
    submit_annotations(
        path,
        score_id,
        [
            {"occurrence_id": first["occurrence_id"], "text": "开头轻一点"},
            {
                "measure_id": "m5",
                "passes": [
                    {"number": 1, "pass": 2},
                    {"number": 2, "pass": 3},
                ],
                "text": "内层第三遍：铜管收住",
            },
            {
                "measure_id": "m2",
                "passes": [{"number": 1, "pass": 2}],
                "text": "A 段第二遍进入",
            },
        ],
        base_revision=1,
    )
    # Drop the inner section's third pass: the m5 annotation must be removed.
    rescore(
        path,
        score_id,
        normalize_score(
            title="排练示范：主歌与副歌",
            measures=[{"id": f"m{i}", "label": f"{i}"} for i in range(1, 11)],
            sections=[
                {"number": 1, "start_measure": "m2", "end_measure": "m9", "passes": 2,
                 "label": "A 段"},
                {"number": 2, "start_measure": "m4", "end_measure": "m6", "passes": 2,
                 "label": "B 段（内层）"},
            ],
        ),
    )

    # Legato demo on revision 2 (26 expanded steps).
    # Segment on steps 2..9: run 1 plays steps 1..9 without halting -> passed.
    create_legato_segment(path, score_id, 2, 9, note="连奏段一：A 段第一遍")
    # Segment on steps 12..15: run 2 starts there but is halted after step 13,
    # so no single run covers the whole segment -> needs practice.
    create_legato_segment(path, score_id, 12, 15, note="连奏段二：外段第二遍的内层入口")
    create_practice_run(
        path, score_id, revision=2, first_step=1, last_step=9,
        note="第一次合练，从头走到 A 段第一遍结束",
    )
    create_practice_run(
        path, score_id, revision=2, first_step=12, last_step=15,
        stop_after_step=13, note="第二次合练，m5 之后喊停",
    )
    return score_detail(path, score_id)
