"""审片 API 端到端测试：POST /films/{id}/script-review。

覆盖：提前揭晓、前情满足与最早来源、失败段不提供前情的级联、
未排期段单列、失效对白引用单列、删对白后重查、结构校验 422、只读不写库。
"""

from __future__ import annotations

import os
import tempfile

import pytest

os.environ.setdefault("AD_DB_PATH", os.path.join(tempfile.gettempdir(), "ad_pytest_app.db"))

from fastapi.testclient import TestClient  # noqa: E402

from app.main import create_app  # noqa: E402


@pytest.fixture()
def client(tmp_path):
    db = tmp_path / "test_review.db"
    app = create_app(str(db))
    with TestClient(app) as c:
        yield c


def _seed(client):
    r = client.post("/demo/seed")
    assert r.status_code == 200, r.text
    fid = r.json()["film_id"]
    return fid


# 与 main.py 内置 OpenAPI 示例一致
REVIEW_PAYLOAD = {
    "facts": [
        {"fact_id": "F1", "reveal_at": 0, "dialogue_number": 1},
        {"fact_id": "F2", "reveal_at": 30, "dialogue_number": 1},
        {"fact_id": "F3", "reveal_at": 0, "dialogue_number": 9},
        {"fact_id": "F4", "reveal_at": 0, "dialogue_number": 2},
        {"fact_id": "F5", "reveal_at": 70, "dialogue_number": 3},
        {"fact_id": "F6", "reveal_at": 20, "dialogue_number": 1},
    ],
    "annotations": [
        {"order_index": 1, "fact_ids": ["F1"], "requisite_ids": []},
        {"order_index": 2, "fact_ids": ["F2", "F3"], "requisite_ids": ["F1"]},
        {"order_index": 3, "fact_ids": ["F4", "F6"], "requisite_ids": ["F3"]},
        {"order_index": 4, "fact_ids": ["F5"], "requisite_ids": ["F4", "F6"]},
        {"order_index": 5, "fact_ids": ["F2"], "requisite_ids": ["F1"]},
    ],
}


def test_script_review_baseline_flags_problem_segments(client):
    fid = _seed(client)
    r = client.post(f"/films/{fid}/script-review", json=REVIEW_PAYLOAD)
    assert r.status_code == 200, r.text
    body = r.json()

    assert body["film_id"] == fid
    assert body["checked_at"]
    assert len(body["dialogues"]) == 3  # 当前对白快照（1 起始编号）
    assert [d["number"] for d in body["dialogues"]] == [1, 2, 3]

    by_order = {s["order_index"]: s for s in body["segment_reviews"]}
    # 段1 通过；F1 的来源信息
    assert by_order[1]["passed"] is True
    # 段2：F2 在 27 秒开口，reveal_at=30 -> 提前揭晓
    assert by_order[2]["passed"] is False
    seg2_issues = {(i["type"], i["fact_id"]) for i in by_order[2]["issues"]}
    assert ("early_reveal", "F2") in seg2_issues
    # 段2 的前情 F1 已满足，最早来源是段1 解说（end=6 <= 27）
    sat = {x["fact_id"]: x["earliest_source"] for x in by_order[2]["satisfied_requisites"]}
    assert sat["F1"]["kind"] == "narration"
    assert sat["F1"]["order_index"] == 1
    assert sat["F1"]["conveyed_at"] == 6
    # 段3：F3 只由失败的段2 讲 -> 级联缺失
    assert by_order[3]["passed"] is False
    missing = {m["fact_id"]: m["reason"] for m in by_order[3]["missing_requisites"]}
    assert missing == {"F3": "only_in_failed_segment"}
    # 段4 通过：F4/F6 都已在开口（70 秒）前讲明；
    # F4 对白2 [22,27) 更早 -> 来源对白；F6 对白1 [10,16) 更早 -> 来源对白
    assert by_order[4]["passed"] is True
    sat4 = {x["fact_id"]: x["earliest_source"]["kind"] for x in by_order[4]["satisfied_requisites"]}
    assert sat4 == {"F4": "dialogue", "F6": "dialogue"}

    # 扁平问题清单：段号 + 事实
    assert {(p["order_index"], p["fact_id"], p["issue_type"]) for p in body["problems"]} == {
        (2, "F2", "early_reveal"),
        (3, "F3", "missing_requisite"),
    }
    # 未排期段5 单列，不能提供前情
    assert [u["order_index"] for u in body["unscheduled_annotations"]] == [5]
    assert body["unscheduled_annotations"][0]["can_provide_context"] is False
    # F3 引用了不存在的对白9，单列
    assert body["stale_dialogue_refs"] == [
        {"fact_id": "F3", "dialogue_number": 9, "reveal_at": 0}
    ]
    # 汇总
    assert body["summary"] == {
        "fact_count": 6,
        "annotated_segment_count": 5,
        "scheduled_annotated_count": 4,
        "unscheduled_annotated_count": 1,
        "passed_segment_count": 2,
        "problem_segment_count": 2,
        "early_reveal_count": 1,
        "missing_requisite_count": 1,
        "stale_dialogue_ref_count": 1,
        "problem_count": 2,
    }


def test_dialogue_conveys_fact_at_its_end_and_touch_boundary(client):
    # 自建短片：对白 [0,10) 讲 F1；解说段窗口 [10,40)，排期起点正好 10（首尾相接）
    fid = client.post("/films", json={"title": "边界", "duration": 60}).json()["id"]
    client.post(
        f"/films/{fid}/intake",
        json={
            "dialogues": [{"start": 0, "end": 10, "text": "D1"}],
            "segments": [
                {"order_index": 1, "window_start": 10, "window_end": 40, "duration": 6}
            ],
        },
    )
    seg = client.get(f"/films/{fid}/segments").json()["segments"][0]
    assert (seg["scheduled_start"], seg["scheduled_end"]) == (10, 16)

    payload = {
        "facts": [{"fact_id": "F1", "reveal_at": 0, "dialogue_number": 1}],
        "annotations": [
            {"order_index": 1, "fact_ids": ["F1"], "requisite_ids": ["F1"]}
        ],
    }
    body = client.post(f"/films/{fid}/script-review", json=payload).json()
    r1 = body["segment_reviews"][0]
    assert r1["passed"] is True
    src = r1["satisfied_requisites"][0]["earliest_source"]
    assert src == {
        "kind": "dialogue",
        "dialogue_number": 1,
        "dialogue_id": body["dialogues"][0]["dialogue_id"],
        "conveyed_at": 10,
    }

    # 对照：同样的段若窗口允许落在对白区间内，排期会整体避开对白（10 秒开口）
    fid2 = client.post("/films", json={"title": "边界2", "duration": 60}).json()["id"]
    client.post(
        f"/films/{fid2}/intake",
        json={
            "dialogues": [{"start": 0, "end": 10, "text": "D1"}],
            "segments": [
                {"order_index": 1, "window_start": 5, "window_end": 40, "duration": 6}
            ],
        },
    )
    seg2 = client.get(f"/films/{fid2}/segments").json()["segments"][0]
    # [5,11) 会与对白 [0,10) 严格重叠，最早合法起点是 10（首尾相接）
    assert seg2["scheduled_start"] == 10
    body2 = client.post(f"/films/{fid2}/script-review", json=payload).json()
    # 10 秒开口时对白恰好播完 -> 仍然满足
    assert body2["segment_reviews"][0]["passed"] is True

    # 真正的“对白没播完就开口”：对白 [0,10)，解说段排在 [10,16) 之后不可能更早；
    # 构造对白 [4,10)、段窗口 [0,4) 时长4 -> 排期 [0,4)，段播完时对白才刚到起点
    fid3 = client.post("/films", json={"title": "边界3", "duration": 60}).json()["id"]
    client.post(
        f"/films/{fid3}/intake",
        json={
            "dialogues": [{"start": 4, "end": 10, "text": "D1"}],
            "segments": [
                {"order_index": 1, "window_start": 0, "window_end": 4, "duration": 4}
            ],
        },
    )
    seg3 = client.get(f"/films/{fid3}/segments").json()["segments"][0]
    assert (seg3["scheduled_start"], seg3["scheduled_end"]) == (0, 4)
    body3 = client.post(f"/films/{fid3}/script-review", json=payload).json()
    # 段开口 0 秒时对白 [4,10) 还没播 -> F1 缺失
    assert body3["segment_reviews"][0]["passed"] is False
    assert body3["segment_reviews"][0]["missing_requisites"][0]["fact_id"] == "F1"


def test_recheck_after_deleting_dialogue_lists_stale_refs(client):
    fid = _seed(client)
    # 基线：F5 引用对白3，尚无失效引用
    first = client.post(f"/films/{fid}/script-review", json=REVIEW_PAYLOAD).json()
    assert all(s["fact_id"] != "F5" for s in first["stale_dialogue_refs"])

    # 删掉对白3（[60,68) 主角对白），整表替换为剩下两条
    client.put(
        f"/films/{fid}/dialogues",
        json={
            "dialogues": [
                {"start": 10, "end": 16, "speaker": "旁白", "text": "初始对白 A"},
                {"start": 22, "end": 27, "speaker": "配角", "text": "补标对白 C（新增）"},
            ]
        },
    )
    second = client.post(f"/films/{fid}/script-review", json=REVIEW_PAYLOAD).json()

    # F5 的对白3 引用失效，单列；F5 是段4 要讲的事实，不构成段4 的前情问题
    stale = {(s["fact_id"], s["dialogue_number"]) for s in second["stale_dialogue_refs"]}
    assert ("F5", 3) in stale
    assert ("F3", 9) in stale  # 原本就失效的仍在
    by_order = {s["order_index"]: s for s in second["segment_reviews"]}
    # 段4 本身仍通过（它的前情 F4/F6 由对白1/2 讲明）；F5 无有效对白来源仅在 stale 清单
    assert by_order[4]["passed"] is True
    told_by_4 = set(by_order[4]["fact_ids"])
    assert "F5" in told_by_4
    # 对白快照只剩两条
    assert [d["number"] for d in second["dialogues"]] == [1, 2]

    # 若某段把 F5 当前情（而不是自己讲），则拿到 stale_dialogue_ref 原因。
    # 用全新短片做这个分支断言：
    fid2 = client.post("/films", json={"title": "stale", "duration": 120}).json()["id"]
    client.post(
        f"/films/{fid2}/intake",
        json={
            "dialogues": [{"start": 10, "end": 16}],
            "segments": [
                {"order_index": 1, "window_start": 20, "window_end": 60, "duration": 6}
            ],
        },
    )
    r2 = client.post(
        f"/films/{fid2}/script-review",
        json={
            "facts": [{"fact_id": "F5", "reveal_at": 0, "dialogue_number": 3}],
            "annotations": [
                {"order_index": 1, "fact_ids": ["F5"], "requisite_ids": ["F5"]}
            ],
        },
    )
    assert r2.status_code == 200
    missing = r2.json()["segment_reviews"][0]["missing_requisites"][0]
    assert missing["fact_id"] == "F5"
    assert missing["reason"] == "self_reference"  # 本段既讲又需：自引用优先
    # 去掉自引用，仅作为前情 -> stale_dialogue_ref
    r3 = client.post(
        f"/films/{fid2}/script-review",
        json={
            "facts": [{"fact_id": "F5", "reveal_at": 0, "dialogue_number": 3}],
            "annotations": [{"order_index": 1, "requisite_ids": ["F5"]}],
        },
    )
    missing3 = r3.json()["segment_reviews"][0]["missing_requisites"][0]
    assert missing3["reason"] == "stale_dialogue_ref"


def test_review_is_read_only(client):
    fid = _seed(client)
    before = client.get(f"/films/{fid}").json()
    client.post(f"/films/{fid}/script-review", json=REVIEW_PAYLOAD)
    after = client.get(f"/films/{fid}").json()
    assert before == after


def test_validation_errors_422(client):
    fid = _seed(client)

    # 重复事实 id
    dup = {
        "facts": [
            {"fact_id": "F1", "reveal_at": 0, "dialogue_number": 1},
            {"fact_id": "F1", "reveal_at": 1, "dialogue_number": 1},
        ],
        "annotations": [],
    }
    r = client.post(f"/films/{fid}/script-review", json=dup)
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "duplicate_fact_id"

    # 标注引用了未定义事实
    unknown_fact = {
        "facts": [{"fact_id": "F1", "reveal_at": 0, "dialogue_number": 1}],
        "annotations": [{"order_index": 1, "fact_ids": ["FX"]}],
    }
    r = client.post(f"/films/{fid}/script-review", json=unknown_fact)
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "unknown_fact_id"

    # 标注了不存在的解说段号
    unknown_seg = {
        "facts": [],
        "annotations": [{"order_index": 99, "fact_ids": []}],
    }
    r = client.post(f"/films/{fid}/script-review", json=unknown_seg)
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "unknown_segment_order"

    # reveal_at 超过片长
    beyond = {
        "facts": [{"fact_id": "F1", "reveal_at": 999, "dialogue_number": 1}],
        "annotations": [],
    }
    r = client.post(f"/films/{fid}/script-review", json=beyond)
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "reveal_at_beyond_duration"

    # 段标注重复
    dup_ann = {
        "facts": [],
        "annotations": [
            {"order_index": 1},
            {"order_index": 1},
        ],
    }
    r = client.post(f"/films/{fid}/script-review", json=dup_ann)
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "duplicate_annotation_order"


def test_flexible_aliases_and_prefix(client):
    fid = _seed(client)
    # 别名：facts 用裸字符串、segments 包装、dialogue 字段别名
    payload = {
        "facts": [
            {"id": "F1", "earliest_second": 0, "dialogue": 1},
            {"id": "F2", "earliest_second": 30, "dialogue": 1},
        ],
        "segments": [
            {"order": 1, "facts": "F1", "prerequisites": []},
            {"order": 2, "facts": ["F2"], "prerequisites": "F1"},
        ],
    }
    r = client.post(f"/api/v1/films/{fid}/script-review", json=payload)
    assert r.status_code == 200, r.text
    body = r.json()
    by_order = {s["order_index"]: s for s in body["segment_reviews"]}
    assert by_order[1]["fact_ids"] == ["F1"]
    assert by_order[2]["passed"] is False  # F2 提前揭晓
    assert body["summary"]["fact_count"] == 2


def test_404_for_unknown_film(client):
    r = client.post("/films/9999/script-review", json={"facts": [], "annotations": []})
    assert r.status_code == 404


def test_empty_annotation_is_valid_and_clean(client):
    fid = _seed(client)
    r = client.post(f"/films/{fid}/script-review", json={"facts": [], "annotations": []})
    assert r.status_code == 200
    body = r.json()
    assert body["problems"] == []
    assert body["segment_reviews"] == []
    assert body["summary"]["annotated_segment_count"] == 0
