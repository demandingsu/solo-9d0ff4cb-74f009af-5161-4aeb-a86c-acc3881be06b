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

CREATE INDEX IF NOT EXISTS idx_annotations_score
    ON annotations(score_id);
CREATE INDEX IF NOT EXISTS idx_removed_score
    ON removed_annotations(score_id, removed_revision);
CREATE INDEX IF NOT EXISTS idx_revisions_score
    ON revisions(score_id, revision);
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


def reset_all(path: str | Path) -> None:
    """Delete every score and its dependent rows (demo reset)."""

    with transaction(path) as conn:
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
    return score_detail(path, score_id)
