"""Tests for the legato make-up practice workflow.

Covers:
  * circling segments on the current revision (frozen boundary occurrences);
  * registering runs and backfilling the halt step;
  * checklist states passed / needs_practice / needs_reselect;
  * no stitching two runs, halt inside the segment disqualifies it,
    step-by-step occurrence matching;
  * rescoring and halt backfills interleaved with queries: the whole list is
    judged against one point-in-time snapshot of score and runs.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import app


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("REHEARSAL_DB", str(tmp_path / "test.db"))
    monkeypatch.setenv("REHEARSAL_SEED_DEMO", "0")
    with TestClient(app) as c:
        yield c


def make_measures(n: int) -> list[dict]:
    return [{"id": f"m{i}", "label": str(i)} for i in range(1, n + 1)]


def score_payload(sections, measures=10, title="连奏测试谱"):
    return {
        "title": title,
        "measures": make_measures(measures),
        "sections": sections,
    }


NESTED_SECTIONS = [
    {"number": 1, "start_measure": "m2", "end_measure": "m9", "passes": 2},
    {"number": 2, "start_measure": "m4", "end_measure": "m6", "passes": 2},
]


@pytest.fixture()
def score_id(client):
    r = client.post("/scores", json=score_payload(NESTED_SECTIONS))
    assert r.status_code == 201, r.text
    sid = r.json()["score_id"]
    # revision 1 expands to 26 steps.
    perf = client.get(f"/scores/{sid}/performance").json()
    assert perf["total_steps"] == 24
    return sid


def circle(client, sid, start, end, note=None):
    body = {"start_step": start, "end_step": end}
    if note is not None:
        body["note"] = note
    r = client.post(f"/scores/{sid}/legato-segments", json=body)
    assert r.status_code == 201, r.text
    return r.json()


def add_run(client, sid, revision, first, last, stop_after=None, note=None):
    body = {
        "revision": revision,
        "first_step": first,
        "last_step": last,
    }
    if stop_after is not None:
        body["stop_after_step"] = stop_after
    if note is not None:
        body["note"] = note
    r = client.post(f"/scores/{sid}/practice-runs", json=body)
    assert r.status_code == 201, r.text
    return r.json()


def checklist(client, sid):
    r = client.get(f"/scores/{sid}/legato-checklist")
    assert r.status_code == 200, r.text
    return r.json()


def status_map(data):
    return {item["segment_id"]: item["status"] for item in data["items"]}


# --------------------------------------------------------- basic happy paths


def test_segment_circling_freezes_revision_and_occurrences(client, score_id):
    seg = circle(client, score_id, 2, 9, note="A 段第一遍")
    assert seg["revision"] == 1
    assert seg["start_step"] == 2 and seg["end_step"] == 9
    perf = client.get(f"/scores/{score_id}/performance").json()
    assert seg["start_occurrence_id"] == perf["steps"][1]["occurrence_id"]
    assert seg["end_occurrence_id"] == perf["steps"][8]["occurrence_id"]

    listing = client.get(f"/scores/{score_id}/legato-segments").json()
    assert listing["count"] == 1
    assert listing["segments"][0]["id"] == seg["id"]


def test_full_run_passes_segment_and_carries_run_number(client, score_id):
    seg = circle(client, score_id, 2, 9)
    run = add_run(client, score_id, 1, 1, 24, note="整曲完整走一遍")
    data = checklist(client, score_id)
    item = data["items"][0]
    assert item["status"] == "passed"
    assert item["matched_run"]["run_id"] == run["id"]
    assert item["matched_run"]["run_number"] == 1
    # The matched slice is exactly the segment's position in what was played.
    assert item["matched_run"]["played_start_index"] == 2
    assert item["matched_run"]["played_end_index"] == 9
    assert data["counts"] == {"passed": 1, "needs_practice": 0, "needs_reselect": 0}


def test_segment_without_any_run_is_needs_practice(client, score_id):
    circle(client, score_id, 2, 9)
    data = checklist(client, score_id)
    item = data["items"][0]
    assert item["status"] == "needs_practice"
    assert item["reason"] == "no_single_run_covered_full_segment"
    assert data["counts"]["needs_practice"] == 1


# --------------------------------------------------------- halt semantics


def test_halt_inside_segment_disqualifies_run(client, score_id):
    seg = circle(client, score_id, 12, 15)
    # Run registers walking 12..15 but the halt was called after step 13:
    # steps 14-15 were never really played.
    add_run(client, score_id, 1, 12, 15, stop_after=13)
    data = checklist(client, score_id)
    assert data["items"][0]["status"] == "needs_practice"


def test_backfilling_then_clearing_halt_flips_status(client, score_id):
    circle(client, score_id, 12, 15)
    run = add_run(client, score_id, 1, 12, 15)
    # No halt recorded yet: the full walk counts.
    assert checklist(client, score_id)["items"][0]["status"] == "passed"

    # Backfill a halt inside the segment: it immediately becomes incomplete.
    r = client.patch(
        f"/scores/{score_id}/practice-runs/{run['id']}",
        json={"stop_after_step": 13},
    )
    assert r.status_code == 200, r.text
    assert r.json()["stop_after_step"] == 13
    assert checklist(client, score_id)["items"][0]["status"] == "needs_practice"

    # Clear the halt note: treated as never halted, it passes again.
    r = client.patch(
        f"/scores/{score_id}/practice-runs/{run['id']}",
        json={"stop_after_step": None},
    )
    assert r.status_code == 200
    assert r.json()["stop_after_step"] is None
    assert checklist(client, score_id)["items"][0]["status"] == "passed"


def test_halt_at_segment_end_still_passes(client, score_id):
    # A halt recorded exactly at the last segment step means every segment
    # step was played; only what follows was cut.
    circle(client, score_id, 12, 15)
    add_run(client, score_id, 1, 10, 15, stop_after=15)
    assert checklist(client, score_id)["items"][0]["status"] == "passed"


def test_halt_before_segment_does_not_match(client, score_id):
    circle(client, score_id, 12, 15)
    add_run(client, score_id, 1, 1, 11, stop_after=11)
    assert checklist(client, score_id)["items"][0]["status"] == "needs_practice"


# ------------------------------------------------- contiguous / no stitching


def test_two_runs_cannot_be_stitched(client, score_id):
    circle(client, score_id, 2, 9)
    # First run covers the front half, second run the back half.
    add_run(client, score_id, 1, 2, 5)
    add_run(client, score_id, 1, 6, 9)
    data = checklist(client, score_id)
    assert data["items"][0]["status"] == "needs_practice"
    assert "matched_run" not in data["items"][0]


def test_gap_inside_walk_does_not_match(client, score_id):
    # Two disjoint segments; a run spanning past both without the in-between
    # steps cannot accidentally match either one via loose subsequence logic.
    target = circle(client, score_id, 2, 5)
    circle(client, score_id, 8, 9)
    # This run plays steps 2-4 and 6-9 (registered as two runs would), i.e.
    # no single contiguous walk covers steps 2..5.
    add_run(client, score_id, 1, 2, 4)
    add_run(client, score_id, 1, 6, 9)
    data = checklist(client, score_id)
    states = status_map(data)
    assert states[target["id"]] == "needs_practice"


def test_step_by_step_occurrence_identity_is_checked(client, score_id):
    # The same measure ids appear in multiple passes; matching must use the
    # full occurrence identity (measure + section/pass chains), not measure
    # ids alone.  Circle steps 3..6 (m3-m6 in outer pass 1) and walk a later
    # range (steps 14..17) that visits the same measures in outer pass 2.
    perf = client.get(f"/scores/{score_id}/performance").json()
    circled_measures = [s["measure_id"] for s in perf["steps"][2:6]]
    later_measures = [s["measure_id"] for s in perf["steps"][13:17]]
    assert circled_measures == later_measures  # same measures, different passes
    seg = circle(client, score_id, 3, 6)
    add_run(client, score_id, 1, 14, 17)
    data = checklist(client, score_id)
    states = status_map(data)
    assert states[seg["id"]] == "needs_practice"

    # Walking the exact occurrence range (from step 3) does pass.
    add_run(client, score_id, 1, 3, 6)
    data = checklist(client, score_id)
    states = status_map(data)
    assert states[seg["id"]] == "passed"


def test_single_step_segment(client, score_id):
    seg = circle(client, score_id, 7, 7)
    add_run(client, score_id, 1, 7, 7)
    data = checklist(client, score_id)
    assert status_map(data)[seg["id"]] == "passed"


# ------------------------------------------------- cross revision / rescore


def test_run_recorded_on_old_revision_still_matches_when_occurrences_survive(
    client, score_id
):
    # Circle on revision 1 and run it fully on revision 1.
    seg = circle(client, score_id, 1, 4)
    add_run(client, score_id, 1, 1, 4)
    assert status_map(checklist(client, score_id))[seg["id"]] == "passed"

    # Grow the inner section 2 -> 3 passes: early occurrences keep their
    # identity (same measure, same section/pass chains), only their step
    # numbers move.  The revision-1 run must still qualify.
    r = client.put(
        f"/scores/{score_id}",
        json=score_payload([
            {"number": 1, "start_measure": "m2", "end_measure": "m9", "passes": 2},
            {"number": 2, "start_measure": "m4", "end_measure": "m6", "passes": 3},
        ]),
    )
    assert r.status_code == 200
    data = checklist(client, score_id)
    assert data["current_revision"] == 2
    item = next(i for i in data["items"] if i["segment_id"] == seg["id"])
    assert item["status"] == "passed"
    assert item["matched_run"]["run_revision"] == 1


def test_rescore_removing_endpoint_marks_needs_reselect(client, score_id):
    seg = circle(client, score_id, 13, 23)
    add_run(client, score_id, 1, 13, 23)

    # Shrink outer section 2 -> 1 pass: every outer-pass-2 occurrence
    # (including the segment's boundaries) disappears.
    r = client.put(
        f"/scores/{score_id}",
        json=score_payload([
            {"number": 1, "start_measure": "m2", "end_measure": "m9", "passes": 1},
            {"number": 2, "start_measure": "m4", "end_measure": "m6", "passes": 2},
        ]),
    )
    assert r.status_code == 200
    data = checklist(client, score_id)
    item = data["items"][0]
    assert item["status"] == "needs_reselect"
    assert item["reason"] == "start_occurrence_not_in_current_score"
    assert data["counts"]["needs_reselect"] == 1


def test_missing_endpoint_reasons_are_distinguished(client):
    # One-measure section played 3 times; circle the pass-1 -> pass-3 range.
    r = client.post(
        "/scores",
        json=score_payload([
            {"number": 1, "start_measure": "m5", "end_measure": "m5", "passes": 3},
        ]),
    )
    sid = r.json()["score_id"]
    perf = client.get(f"/scores/{sid}/performance").json()
    pass1 = next(i for i, s in enumerate(perf["steps"], start=1)
                 if s["passes"] == [{"number": 1, "pass": 1}])
    pass3 = next(i for i, s in enumerate(perf["steps"], start=1)
                 if s["passes"] == [{"number": 1, "pass": 3}])
    seg = circle(client, sid, pass1, pass3)

    # Shrink to one pass: pass 1 survives, pass 3 disappears -> missing end.
    client.put(
        f"/scores/{sid}",
        json=score_payload([
            {"number": 1, "start_measure": "m5", "end_measure": "m5", "passes": 1},
        ]),
    )
    item = checklist(client, sid)["items"][0]
    assert item["status"] == "needs_reselect"
    assert item["reason"] == "end_occurrence_not_in_current_score"

    # Missing start: circle a pass-2 -> pass-3 range, then drop to one pass.
    r = client.post(
        "/scores",
        json=score_payload([
            {"number": 1, "start_measure": "m5", "end_measure": "m5", "passes": 3},
        ]),
    )
    sid2 = r.json()["score_id"]
    perf2 = client.get(f"/scores/{sid2}/performance").json()
    pass2 = next(i for i, s in enumerate(perf2["steps"], start=1)
                 if s["passes"] == [{"number": 1, "pass": 2}])
    circle(client, sid2, pass2, pass3)
    client.put(
        f"/scores/{sid2}",
        json=score_payload([
            {"number": 1, "start_measure": "m5", "end_measure": "m5", "passes": 1},
        ]),
    )
    item = checklist(client, sid2)["items"][0]
    assert item["status"] == "needs_reselect"
    assert item["reason"] == "start_occurrence_not_in_current_score"
    assert seg["id"]  # fixture sanity


def test_inverted_endpoints_are_flagged_needs_reselect(client):
    # The score language only adds/removes visits (never reorders surviving
    # occurrence identities), so the inverted branch is reached by a segment
    # whose frozen boundary ids resolve in reversed positions: swap the frozen
    # ids at the storage layer and assert the checklist reports the inversion
    # with both current positions.
    r = client.post(
        "/scores",
        json=score_payload([
            {"number": 1, "start_measure": "m5", "end_measure": "m5", "passes": 2},
        ]),
    )
    sid = r.json()["score_id"]
    perf = client.get(f"/scores/{sid}/performance").json()
    p1 = next(i for i, s in enumerate(perf["steps"], start=1)
              if s["passes"] == [{"number": 1, "pass": 1}])
    p2 = next(i for i, s in enumerate(perf["steps"], start=1)
              if s["passes"] == [{"number": 1, "pass": 2}])
    seg = circle(client, sid, p1, p2)

    from app import db
    from app.main import get_db_path

    path = get_db_path()
    with db.transaction(path) as conn:
        conn.execute(
            "UPDATE legato_segments SET start_occurrence_id = ?,"
            " end_occurrence_id = ? WHERE id = ?",
            (
                perf["steps"][p2 - 1]["occurrence_id"],
                perf["steps"][p1 - 1]["occurrence_id"],
                seg["id"],
            ),
        )

    item = checklist(client, sid)["items"][0]
    assert item["status"] == "needs_reselect"
    assert item["reason"] == "endpoints_inverted_in_current_score"
    assert item["current_start_index"] == p2
    assert item["current_end_index"] == p1


def test_interleaved_rescore_and_halt_backfill_use_one_snapshot(client, score_id):
    seg_a = circle(client, score_id, 2, 9)
    seg_b = circle(client, score_id, 12, 15)
    run1 = add_run(client, score_id, 1, 1, 9)
    run2 = add_run(client, score_id, 1, 12, 15)

    # Both segments pass against revision 1.
    states = status_map(checklist(client, score_id))
    assert states == {seg_a["id"]: "passed", seg_b["id"]: "passed"}

    # Interleave a halt backfill: seg_b loses its cover immediately.
    client.patch(
        f"/scores/{score_id}/practice-runs/{run2['id']}",
        json={"stop_after_step": 13},
    )
    states = status_map(checklist(client, score_id))
    assert states[seg_a["id"]] == "passed"
    assert states[seg_b["id"]] == "needs_practice"

    # Interleave a rescore that removes outer pass 2: seg_b's boundaries
    # disappear -> needs_reselect; seg_a's pass-1 occurrences survive and its
    # run-1 cover still counts.
    client.put(
        f"/scores/{score_id}",
        json=score_payload([
            {"number": 1, "start_measure": "m2", "end_measure": "m9", "passes": 1},
            {"number": 2, "start_measure": "m4", "end_measure": "m6", "passes": 2},
        ]),
    )
    data = checklist(client, score_id)
    states = status_map(data)
    assert data["current_revision"] == 2
    assert states[seg_a["id"]] == "passed"
    assert states[seg_b["id"]] == "needs_reselect"
    assert data["counts"] == {"passed": 1, "needs_practice": 0, "needs_reselect": 1}


# ------------------------------------------------------------- validation


def test_segment_step_range_validated(client, score_id):
    total = client.get(f"/scores/{score_id}/performance").json()["total_steps"]
    r = client.post(
        f"/scores/{score_id}/legato-segments",
        json={"start_step": total + 1, "end_step": total + 2},
    )
    assert r.status_code == 422
    r = client.post(
        f"/scores/{score_id}/legato-segments",
        json={"start_step": 9, "end_step": 2},
    )
    assert r.status_code == 422


def test_run_validation_and_numbering(client, score_id):
    r1 = add_run(client, score_id, 1, 1, 5)
    r2 = add_run(client, score_id, 1, 6, 10)
    assert r1["run_number"] == 1 and r2["run_number"] == 2

    r = client.post(
        f"/scores/{score_id}/practice-runs",
        json={"revision": 99, "first_step": 1, "last_step": 2},
    )
    assert r.status_code == 404
    r = client.post(
        f"/scores/{score_id}/practice-runs",
        json={"revision": 1, "first_step": 10, "last_step": 2},
    )
    assert r.status_code == 422
    r = client.post(
        f"/scores/{score_id}/practice-runs",
        json={"revision": 1, "first_step": 1, "last_step": 5, "stop_after_step": 99},
    )
    assert r.status_code == 422


def test_patch_unknown_run_is_404(client, score_id):
    r = client.patch(
        f"/scores/{score_id}/practice-runs/nope",
        json={"stop_after_step": 1},
    )
    assert r.status_code == 404


def test_legato_endpoints_404_for_unknown_score(client):
    assert client.get("/scores/nope/legato-checklist").status_code == 404
    assert client.get("/scores/nope/legato-segments").status_code == 404
    assert client.get("/scores/nope/practice-runs").status_code == 404


def test_demo_reset_includes_legato_data(client):
    r = client.post("/demo/reset")
    assert r.status_code == 201
    sid = r.json()["score_id"]
    data = checklist(client, sid)
    assert data["segments_total"] == 2
    assert data["counts"]["passed"] == 1
    assert data["counts"]["needs_practice"] == 1
    runs = client.get(f"/scores/{sid}/practice-runs").json()
    assert runs["count"] == 2
    assert runs["runs"][1]["stop_after_step"] == 13
    passed = next(i for i in data["items"] if i["status"] == "passed")
    assert passed["matched_run"]["run_number"] == 1
