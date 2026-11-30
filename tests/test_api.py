"""Tests for repeat expansion, validation, and annotation reconciliation."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app.domain import normalize_score
from app.main import app


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("REHEARSAL_DB", str(tmp_path / "test.db"))
    monkeypatch.setenv("REHEARSAL_SEED_DEMO", "0")
    with TestClient(app) as c:
        yield c


def make_measures(n: int) -> list[dict]:
    return [{"id": f"m{i}", "label": str(i)} for i in range(1, n + 1)]


def score_payload(sections, measures=10, title="测试谱"):
    return {
        "title": title,
        "measures": make_measures(measures),
        "sections": sections,
    }


def expanded(client, score_id, revision=None):
    params = {}
    if revision is not None:
        params["revision"] = revision
    r = client.get(f"/scores/{score_id}/performance", params=params)
    assert r.status_code == 200, r.text
    return r.json()


def ids(data):
    return [step["measure_id"] for step in data["steps"]]


# ---------------------------------------------------------------- expansion


def test_flat_repeat_order():
    score = normalize_score(
        "t", make_measures(5),
        [{"number": 1, "start_measure": "m2", "end_measure": "m3", "passes": 3}],
    )
    from app.domain import iter_occurrences

    assert [f"m{i+1}" for i, _ in iter_occurrences(score)] == [
        "m1", "m2", "m3", "m2", "m3", "m2", "m3", "m4", "m5",
    ]


def test_nested_outer_restart_resets_inner_passes():
    score = normalize_score(
        "t", make_measures(10),
        [
            {"number": 1, "start_measure": "m2", "end_measure": "m9", "passes": 2},
            {"number": 2, "start_measure": "m4", "end_measure": "m6", "passes": 3},
        ],
    )
    from app.domain import iter_occurrences

    occ = [("m" + str(i + 1), chain) for i, chain in iter_occurrences(score)]
    # Every outer pass restarts the inner section at pass 1.
    inner = [
        (m, chain)
        for m, chain in occ
        if len(chain) == 2
    ]
    assert len(inner) == 2 * 3 * 3
    assert {chain for _, chain in inner} == {
        ((1, 1), (2, 1)), ((1, 1), (2, 2)), ((1, 1), (2, 3)),
        ((1, 2), (2, 1)), ((1, 2), (2, 2)), ((1, 2), (2, 3)),
    }
    outer_only = [(m, chain) for m, chain in occ if m in {"m2", "m3", "m7", "m8", "m9"}]
    assert [chain for _, chain in outer_only] == [
        ((1, 1),), ((1, 1),), ((1, 1),), ((1, 1),), ((1, 1),),
        ((1, 2),), ((1, 2),), ((1, 2),), ((1, 2),), ((1, 2),),
    ]


def test_performance_endpoint_reports_passes(client):
    payload = score_payload([
        {"number": 1, "start_measure": "m2", "end_measure": "m9", "passes": 2},
        {"number": 2, "start_measure": "m4", "end_measure": "m6", "passes": 3},
    ])
    created = client.post("/scores", json=payload).json()
    data = expanded(client, created["score_id"])
    assert data["total_steps"] == 30
    assert data["steps"][0]["measure_id"] == "m1"
    conv = next(s for s in data["steps"] if s["measure_id"] == "m5" and
                s["passes"] == [{"number": 1, "pass": 2}, {"number": 2, "pass": 3}])
    assert conv["index"] == 25


# ---------------------------------------------------------------- validation


@pytest.mark.parametrize(
    "sections, needle",
    [
        (
            [{"number": 1, "start_measure": "m2", "end_measure": "m4", "passes": 0}],
            "passes",
        ),
        (
            [{"number": 1, "start_measure": "m2", "end_measure": "m4", "passes": 5}],
            "passes",
        ),
        (
            [
                {"number": 1, "start_measure": "m2", "end_measure": "m6", "passes": 2},
                {"number": 2, "start_measure": "m4", "end_measure": "m8", "passes": 2},
            ],
            "交叉",
        ),
        (
            [
                {"number": 1, "start_measure": "m2", "end_measure": "m6", "passes": 2},
                {"number": 2, "start_measure": "m2", "end_measure": "m6", "passes": 2},
            ],
            "相同",
        ),
        (
            [
                {"number": 1, "start_measure": "m1", "end_measure": "m9", "passes": 2},
                {"number": 2, "start_measure": "m2", "end_measure": "m8", "passes": 2},
                {"number": 3, "start_measure": "m3", "end_measure": "m7", "passes": 2},
            ],
            "第 3 层",
        ),
        (
            [{"number": 1, "start_measure": "mx", "end_measure": "m6", "passes": 2}],
            "不在小节清单",
        ),
        (
            [{"number": 1, "start_measure": "m5", "end_measure": "m3", "passes": 2}],
            "之前",
        ),
        (
            [{"number": 1, "start_measure": "m2", "end_measure": "m6", "passes": 2},
             {"number": 1, "start_measure": "m7", "end_measure": "m8", "passes": 2}],
            "编号 1 重复",
        ),
    ],
)
def test_invalid_scores_rejected(client, sections, needle):
    r = client.post("/scores", json=score_payload(sections))
    assert r.status_code == 422, r.text
    blob = json.dumps(r.json(), ensure_ascii=False)
    assert needle in blob


def test_two_level_nesting_exact_boundaries_allowed(client):
    # Equal start (disjoint end) and equal end (disjoint start) both allowed.
    r = client.post("/scores", json=score_payload([
        {"number": 1, "start_measure": "m2", "end_measure": "m6", "passes": 2},
        {"number": 2, "start_measure": "m2", "end_measure": "m4", "passes": 2},
    ]))
    assert r.status_code == 201
    r = client.post("/scores", json=score_payload([
        {"number": 1, "start_measure": "m2", "end_measure": "m6", "passes": 2},
        {"number": 2, "start_measure": "m4", "end_measure": "m6", "passes": 2},
    ]))
    assert r.status_code == 201


# ---------------------------------------------------------------- annotations


def _nested_score(client, inner_passes=3):
    r = client.post("/scores", json=score_payload([
        {"number": 1, "start_measure": "m2", "end_measure": "m9", "passes": 2},
        {"number": 2, "start_measure": "m4", "end_measure": "m6", "passes": inner_passes},
    ]))
    assert r.status_code == 201, r.text
    return r.json()["score_id"]


def test_annotation_roundtrip(client):
    sid = _nested_score(client)
    data = expanded(client, sid)
    step = next(s for s in data["steps"] if s["measure_id"] == "m5")
    r = client.post(f"/scores/{sid}/annotations", json={
        "base_revision": 1,
        "annotations": [{"occurrence_id": step["occurrence_id"], "text": "轻一点"}],
    })
    assert r.status_code == 201, r.text
    assert r.json()["accepted_count"] == 1
    got = client.get(f"/scores/{sid}/annotations").json()
    assert got["count"] == 1
    assert got["annotations"][0]["occurrence"]["measure_id"] == "m5"


def test_retained_occurrence_keeps_annotation_after_passes_change(client):
    sid = _nested_score(client, inner_passes=3)
    data = expanded(client, sid)
    # m5, outer pass 2, inner pass 3.
    step = next(
        s for s in data["steps"]
        if s["measure_id"] == "m5"
        and s["passes"] == [{"number": 1, "pass": 2}, {"number": 2, "pass": 3}]
    )
    r = client.post(f"/scores/{sid}/annotations", json={
        "base_revision": 1,
        "annotations": [{"occurrence_id": step["occurrence_id"], "text": "铜管收住"}],
    })
    assert r.status_code == 201
    old_annotation_id = r.json()["accepted"][0]["annotation"]["id"]

    # Shrink outer passes 2 -> 1: outer pass 2 disappears, so this occurrence
    # vanishes.  Then keep inner passes at 3 but restore outer to 2: the
    # occurrence returns, yet must NOT auto re-attach.
    r = client.put(f"/scores/{sid}", json=score_payload([
        {"number": 1, "start_measure": "m2", "end_measure": "m9", "passes": 1},
        {"number": 2, "start_measure": "m4", "end_measure": "m6", "passes": 3},
    ]))
    assert r.status_code == 200, r.text
    removed = r.json()["removed_annotations"]
    assert [a["text"] for a in removed] == ["铜管收住"]
    ledger = client.get(f"/scores/{sid}/annotations/removed").json()
    assert ledger["count"] == 1

    r = client.put(f"/scores/{sid}", json=score_payload([
        {"number": 1, "start_measure": "m2", "end_measure": "m9", "passes": 2},
        {"number": 2, "start_measure": "m4", "end_measure": "m6", "passes": 3},
    ]))
    assert r.status_code == 200
    assert r.json()["kept_annotations"] == []
    still_removed = client.get(f"/scores/{sid}/annotations/removed").json()
    assert still_removed["count"] == 1
    assert still_removed["removed_annotations"][0]["annotation_id"] == old_annotation_id


def test_kept_annotation_moves_with_occurrence(client):
    sid = _nested_score(client, inner_passes=2)
    data = expanded(client, sid)
    step = next(
        s for s in data["steps"]
        if s["measure_id"] == "m7"
        and s["passes"] == [{"number": 1, "pass": 2}]
    )
    old_index = step["index"]
    r = client.post(f"/scores/{sid}/annotations", json={
        "base_revision": 1,
        "annotations": [{"occurrence_id": step["occurrence_id"], "text": "副歌渐强"}],
    })
    assert r.status_code == 201

    # Growing the inner section 2 -> 4 inserts visits *before* m7 inside each
    # outer pass, so the annotated occurrence's index shifts later while its
    # identity (m7, outer pass 2) persists.
    r = client.put(f"/scores/{sid}", json=score_payload([
        {"number": 1, "start_measure": "m2", "end_measure": "m9", "passes": 2},
        {"number": 2, "start_measure": "m4", "end_measure": "m6", "passes": 4},
    ]))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["changed"] is True
    assert [a["text"] for a in body["kept_annotations"]] == ["副歌渐强"]
    assert body["removed_annotations"] == []

    new_data = expanded(client, sid)
    new_step = next(
        s for s in new_data["steps"]
        if s["measure_id"] == "m7"
        and s["passes"] == [{"number": 1, "pass": 2}]
    )
    assert new_step["index"] != old_index
    anns = client.get(f"/scores/{sid}/annotations").json()
    assert anns["count"] == 1
    assert anns["annotations"][0]["occurrence"]["measure_id"] == "m7"


def test_submit_against_old_order_uses_write_time_score(client):
    sid = _nested_score(client, inner_passes=3)
    old = expanded(client, sid, revision=1)
    # Step 25 in revision 1 is m5 / outer 2 / inner 3.
    assert old["steps"][24]["measure_id"] == "m5"

    # Edit: inner passes 3 -> 2 removes that occurrence.
    r = client.put(f"/scores/{sid}", json=score_payload([
        {"number": 1, "start_measure": "m2", "end_measure": "m9", "passes": 2},
        {"number": 2, "start_measure": "m4", "end_measure": "m6", "passes": 2},
    ]))
    assert r.status_code == 200

    # Conductor submits using the old ordering.
    r = client.post(f"/scores/{sid}/annotations", json={
        "base_revision": 1,
        "annotations": [
            {"step_index": 25, "text": "旧顺序第 25 步"},
            {"step_index": 1, "text": "开头"},
        ],
    })
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["accepted_count"] == 1
    assert body["rejected_count"] == 1
    assert body["rejected"][0]["reason"] == "occurrence_not_in_current_score"
    assert body["accepted"][0]["annotation"]["occurrence"]["measure_id"] == "m1"


def test_submit_with_current_occurrence_id_works_with_old_base(client):
    sid = _nested_score(client, inner_passes=2)
    step = expanded(client, sid)["steps"][0]
    # Even when base_revision is a stale revision, the write-time score is
    # authoritative: an occurrence that still exists is accepted.
    r = client.post(f"/scores/{sid}/annotations", json={
        "base_revision": 1,
        "annotations": [{"occurrence_id": step["occurrence_id"], "text": "起拍"}],
    })
    assert r.status_code == 201
    assert r.json()["accepted_count"] == 1


def test_unknown_and_malformed_references_rejected(client):
    sid = _nested_score(client)
    r = client.post(f"/scores/{sid}/annotations", json={
        "annotations": [
            {"occurrence_id": "not-a-real-id", "text": "x"},
            {"measure_id": "m5", "passes": [{"number": 1, "pass": 2},
                                            {"number": 2, "pass": 3}], "text": "y"},
            {"measure_id": "m4", "passes": [{"number": 9, "pass": 1}], "text": "z"},
        ],
    })
    assert r.status_code == 201
    body = r.json()
    assert body["accepted_count"] == 1  # the m5/1.2+2.3 reference is valid
    reasons = {r["reason"] for r in body["rejected"]}
    assert "occurrence_not_in_current_score" in reasons


def test_repeating_the_same_occurrence_updates_not_duplicates(client):
    sid = _nested_score(client)
    step = expanded(client, sid)["steps"][0]
    for text in ["第一版", "第二版"]:
        r = client.post(f"/scores/{sid}/annotations", json={
            "annotations": [{"occurrence_id": step["occurrence_id"], "text": text}],
        })
        assert r.status_code == 201
    assert r.json()["accepted"][0]["action"] == "updated"
    anns = client.get(f"/scores/{sid}/annotations").json()
    assert anns["count"] == 1
    assert anns["annotations"][0]["text"] == "第二版"


def test_performance_can_include_annotations(client):
    sid = _nested_score(client)
    step = expanded(client, sid)["steps"][0]
    client.post(f"/scores/{sid}/annotations", json={
        "annotations": [{"occurrence_id": step["occurrence_id"], "text": "起拍"}],
    })
    r = client.get(f"/scores/{sid}/performance", params={"include_annotations": True})
    assert r.status_code == 200
    assert r.json()["steps"][0]["annotations"][0]["text"] == "起拍"


def test_old_revision_performance_is_served(client):
    sid = _nested_score(client, inner_passes=2)
    client.put(f"/scores/{sid}", json=score_payload([
        {"number": 1, "start_measure": "m2", "end_measure": "m9", "passes": 2},
        {"number": 2, "start_measure": "m4", "end_measure": "m6", "passes": 3},
    ]))
    rev1 = expanded(client, sid, revision=1)
    rev2 = expanded(client, sid)
    assert rev1["total_steps"] < rev2["total_steps"]
    assert rev1["is_current"] is False
    assert rev2["is_current"] is True


def test_unchanged_rescore_is_noop(client):
    sid = _nested_score(client)
    payload = score_payload([
        {"number": 1, "start_measure": "m2", "end_measure": "m9", "passes": 2},
        {"number": 2, "start_measure": "m4", "end_measure": "m6", "passes": 3},
    ])
    r = client.put(f"/scores/{sid}", json=payload)
    assert r.status_code == 200
    assert r.json()["changed"] is False
    assert r.json()["revision"] == 1


def test_demo_seed_and_docs(client):
    assert client.get("/docs").status_code == 200
    assert client.get("/openapi.json").status_code == 200
    r = client.post("/demo/reset")
    assert r.status_code == 201
    sid = r.json()["score_id"]
    detail = client.get(f"/scores/{sid}").json()
    assert detail["current_revision"] == 2
    assert detail["active_annotations"] == 2
    assert detail["removed_annotations"] == 1
    removed = client.get(f"/scores/{sid}/annotations/removed").json()
    assert removed["removed_annotations"][0]["text"] == "内层第三遍：铜管收住"


# ------------------------------------------------------- more edge behaviour


def test_three_level_nesting_is_maximum_two(client):
    # A section nested in a section nested in a section = depth 3, rejected.
    r = client.post("/scores", json=score_payload([
        {"number": 1, "start_measure": "m1", "end_measure": "m10", "passes": 2},
        {"number": 2, "start_measure": "m2", "end_measure": "m9", "passes": 2},
        {"number": 3, "start_measure": "m3", "end_measure": "m8", "passes": 2},
    ]))
    assert r.status_code == 422
    assert "第 3 层" in json.dumps(r.json(), ensure_ascii=False)


def test_sibling_sections_do_not_nest(client):
    r = client.post("/scores", json=score_payload([
        {"number": 1, "start_measure": "m2", "end_measure": "m4", "passes": 2},
        {"number": 2, "start_measure": "m6", "end_measure": "m8", "passes": 2},
    ]))
    assert r.status_code == 201
    sid = r.json()["score_id"]
    data = expanded(client, sid)
    # m1 | m2-m4 x2 | m5 | m6-m8 x2 | m9 m10 = 1 + 6 + 1 + 6 + 2 = 16
    assert data["total_steps"] == 16
    assert ids(data) == [
        "m1", "m2", "m3", "m4", "m2", "m3", "m4",
        "m5", "m6", "m7", "m8", "m6", "m7", "m8", "m9", "m10",
    ]


def test_single_pass_section_is_identity(client):
    r = client.post("/scores", json=score_payload([
        {"number": 1, "start_measure": "m3", "end_measure": "m4", "passes": 1},
    ]))
    assert r.status_code == 201
    data = expanded(client, r.json()["score_id"])
    assert data["total_steps"] == 10
    assert data["steps"][2]["passes"] == [{"number": 1, "pass": 1}]


def test_same_measure_alone_in_section(client):
    r = client.post("/scores", json=score_payload([
        {"number": 1, "start_measure": "m5", "end_measure": "m5", "passes": 4},
    ]))
    assert r.status_code == 201
    data = expanded(client, r.json()["score_id"])
    assert ids(data).count("m5") == 4


def test_rescore_rejects_invalid_definition_atomically(client):
    sid = _nested_score(client)
    before = client.get(f"/scores/{sid}").json()
    r = client.put(f"/scores/{sid}", json=score_payload([
        {"number": 1, "start_measure": "m2", "end_measure": "m6", "passes": 2},
        {"number": 2, "start_measure": "m4", "end_measure": "m8", "passes": 2},
    ]))
    assert r.status_code == 422
    after = client.get(f"/scores/{sid}").json()
    assert after["current_revision"] == before["current_revision"]
    assert after["definition"] == before["definition"]


def test_removed_ledger_records_each_removal_once(client):
    sid = _nested_score(client, inner_passes=3)
    step = next(
        s for s in expanded(client, sid)["steps"]
        if s["measure_id"] == "m5"
        and s["passes"] == [{"number": 1, "pass": 2}, {"number": 2, "pass": 3}]
    )
    client.post(f"/scores/{sid}/annotations", json={
        "annotations": [{"occurrence_id": step["occurrence_id"], "text": "仅内层第三遍"}],
    })
    for inner_passes in (2, 1):
        r = client.put(f"/scores/{sid}", json=score_payload([
            {"number": 1, "start_measure": "m2", "end_measure": "m9", "passes": 2},
            {"number": 2, "start_measure": "m4", "end_measure": "m6", "passes": inner_passes},
        ]))
        assert r.status_code == 200
    ledger = client.get(f"/scores/{sid}/annotations/removed").json()
    assert ledger["count"] == 1


def test_annotation_on_non_repeated_measure_survives_rescore(client):
    sid = _nested_score(client)
    step = next(s for s in expanded(client, sid)["steps"] if s["measure_id"] == "m1")
    client.post(f"/scores/{sid}/annotations", json={
        "annotations": [{"occurrence_id": step["occurrence_id"], "text": "全曲开头"}],
    })
    r = client.put(f"/scores/{sid}", json=score_payload([
        {"number": 1, "start_measure": "m2", "end_measure": "m9", "passes": 3},
        {"number": 2, "start_measure": "m4", "end_measure": "m6", "passes": 2},
    ]))
    assert r.status_code == 200
    assert [a["text"] for a in r.json()["kept_annotations"]] == ["全曲开头"]


def test_submissions_are_audited(client):
    sid = _nested_score(client)
    step = expanded(client, sid)["steps"][0]
    client.post(f"/scores/{sid}/annotations", json={
        "base_revision": 1,
        "annotations": [{"occurrence_id": step["occurrence_id"], "text": "x"}],
    })
    log = client.get(f"/scores/{sid}/submissions").json()
    assert log["count"] == 1
    assert log["submissions"][0]["base_revision"] == 1
    assert log["submissions"][0]["accepted_count"] == 1


def test_step_index_without_base_revision_is_rejected(client):
    sid = _nested_score(client)
    r = client.post(f"/scores/{sid}/annotations", json={
        "annotations": [{"step_index": 1, "text": "x"}],
    })
    assert r.status_code == 201
    assert r.json()["rejected"][0]["reason"] == "step_index_requires_base_revision"


def test_step_index_out_of_range(client):
    sid = _nested_score(client)
    r = client.post(f"/scores/{sid}/annotations", json={
        "base_revision": 1,
        "annotations": [{"step_index": 999, "text": "x"}],
    })
    assert r.status_code == 201
    assert r.json()["rejected"][0]["reason"] == "step_index_out_of_range"


def test_bad_base_revision_is_422(client):
    sid = _nested_score(client)
    r = client.post(f"/scores/{sid}/annotations", json={
        "base_revision": 9,
        "annotations": [{"measure_id": "m1", "passes": [], "text": "x"}],
    })
    assert r.status_code == 422


def test_unknown_score_404(client):
    assert client.get("/scores/nope").status_code == 404


def test_pydantic_validation_of_annotation_requires_reference(client):
    sid = _nested_score(client)
    r = client.post(f"/scores/{sid}/annotations", json={
        "annotations": [{"text": "无定位"}],
    })
    assert r.status_code == 422


def test_empty_annotation_text_rejected(client):
    sid = _nested_score(client)
    step = expanded(client, sid)["steps"][0]
    r = client.post(f"/scores/{sid}/annotations", json={
        "annotations": [{"occurrence_id": step["occurrence_id"], "text": "   "}],
    })
    assert r.status_code == 422


def test_duplicate_measure_ids_rejected(client):
    r = client.post("/scores", json={
        "title": "t",
        "measures": [{"id": "m1"}, {"id": "m1"}],
        "sections": [],
    })
    assert r.status_code == 422
    assert "重复" in json.dumps(r.json(), ensure_ascii=False)


def test_measure_passes_must_be_int(client):
    r = client.post("/scores", json=score_payload([
        {"number": 1, "start_measure": "m2", "end_measure": "m6", "passes": "2"},
    ]))
    assert r.status_code == 422
