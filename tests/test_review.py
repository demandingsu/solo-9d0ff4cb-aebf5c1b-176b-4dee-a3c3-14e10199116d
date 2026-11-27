"""审片核对纯算法单元测试（app.review，无 FastAPI/SQLite 依赖）。"""

from __future__ import annotations

from app.review import (
    DialogueSlot,
    FactSpec,
    ScheduledSlot,
    SegmentAnnotation,
    UnscheduledSlot,
    review_annotations,
)


def D(number, start, end, dialogue_id=None):
    return DialogueSlot(
        number=number, dialogue_id=dialogue_id or (100 + number), start=start, end=end
    )


def S(oid, start, end, sid=None):
    return ScheduledSlot(segment_id=sid or (10 + oid), order_index=oid, start=start, end=end)


def U(oid, sid=None):
    return UnscheduledSlot(segment_id=sid or (10 + oid), order_index=oid)


def F(fid, reveal_at, dialogue_number):
    return FactSpec(fact_id=fid, reveal_at=reveal_at, dialogue_number=dialogue_number)


def A(oid, facts=(), requisites=()):
    return SegmentAnnotation(
        order_index=oid, fact_ids=tuple(facts), requisite_ids=tuple(requisites)
    )


def by_order(result):
    return {r["order_index"]: r for r in result.segment_reviews}


def problems_of(result, oid):
    return [p for p in result.problems if p["order_index"] == oid]


# ---------------------------------------------------------------------------


def test_all_clean_when_dialogue_finishes_before_segment_opens():
    # 对白 1 [10,16) 讲明 F1；段1 开口 16（首尾相接）-> 已知，且 reveal_at=0 不提前
    result = review_annotations(
        facts=[F("F1", 0, 1)],
        annotations=[A(1, facts=["F1"], requisites=["F1"])],
        dialogues=[D(1, 10, 16)],
        scheduled=[S(1, 16, 22)],
        unscheduled=[],
    )
    r1 = by_order(result)[1]
    assert r1["passed"] is True
    assert r1["satisfied_requisites"] == [
        {"fact_id": "F1", "earliest_source": {
            "kind": "dialogue", "dialogue_number": 1,
            "dialogue_id": 101, "conveyed_at": 16,
        }}
    ]
    assert result.problems == []
    assert result.summary["problem_count"] == 0


def test_dialogue_not_finished_when_segment_opens_is_missing():
    # 对白 [10,16)，段开口 15：对白还没播完 -> 前情缺失
    result = review_annotations(
        facts=[F("F1", 0, 1)],
        annotations=[A(1, requisites=["F1"])],
        dialogues=[D(1, 10, 16)],
        scheduled=[S(1, 15, 19)],
        unscheduled=[],
    )
    r1 = by_order(result)[1]
    assert r1["passed"] is False
    assert r1["missing_requisites"][0]["fact_id"] == "F1"
    assert problems_of(result, 1)[0]["issue_type"] == "missing_requisite"


def test_early_reveal_when_segment_starts_before_reveal_at():
    # reveal_at=30，段2 开口 27 -> 提前 3 秒
    result = review_annotations(
        facts=[F("F2", 30, 1)],
        annotations=[A(2, facts=["F2"])],
        dialogues=[D(1, 10, 16)],
        scheduled=[S(2, 27, 35)],
        unscheduled=[],
    )
    issue = problems_of(result, 2)[0]
    assert issue["issue_type"] == "early_reveal"
    assert issue["reveal_at"] == 30
    assert issue["segment_start"] == 27
    # 等号边界：开口恰好等于 reveal_at 不算提前
    ok = review_annotations(
        facts=[F("F2", 27, 1)],
        annotations=[A(2, facts=["F2"])],
        dialogues=[D(1, 10, 16)],
        scheduled=[S(2, 27, 35)],
        unscheduled=[],
    )
    assert by_order(ok)[2]["passed"] is True


def test_passed_narration_provides_context_with_end_equal_next_start():
    # 段1 [0,6) 讲 F1 且通过；段2 开口 6（== 段1 end）-> F1 已知，来源是解说段1
    result = review_annotations(
        facts=[F("F1", 0, 1)],
        annotations=[
            A(1, facts=["F1"]),
            A(2, requisites=["F1"]),
        ],
        dialogues=[D(1, 20, 24)],  # 对白更晚，最早来源应是段1（at=6 < 24）
        scheduled=[S(1, 0, 6), S(2, 6, 12)],
        unscheduled=[],
    )
    r2 = by_order(result)[2]
    assert r2["passed"] is True
    src = r2["satisfied_requisites"][0]["earliest_source"]
    assert src["kind"] == "narration"
    assert src["order_index"] == 1
    assert src["conveyed_at"] == 6


def test_failed_segment_cannot_provide_context_cascades():
    # 段2 因提前揭晓失败 -> 它讲的 F3 不能给段3 当前情
    # F3 引用一个不存在的对白编号，确保段2 是它唯一可能的来源
    result = review_annotations(
        facts=[
            F("F1", 0, 1),
            F("F2", 30, 1),
            F("F3", 0, 9),
        ],
        annotations=[
            A(1, facts=["F1"]),
            A(2, facts=["F2", "F3"], requisites=["F1"]),  # F2 提前揭晓 -> 失败
            A(3, requisites=["F3"]),                       # F3 只在失败段 -> 缺失
        ],
        dialogues=[D(1, 0, 4)],
        scheduled=[S(1, 4, 10), S(2, 27, 35), S(3, 40, 48)],
        unscheduled=[],
    )
    reviews = by_order(result)
    assert reviews[2]["passed"] is False
    assert reviews[3]["passed"] is False
    missing = reviews[3]["missing_requisites"][0]
    assert missing["fact_id"] == "F3"
    assert missing["reason"] == "only_in_failed_segment"


def test_unscheduled_segment_is_listed_separately_and_provides_no_context():
    # F2 引用失效对白，唯一讲述段是未排期段5
    result = review_annotations(
        facts=[F("F1", 0, 1), F("F2", 0, 9)],
        annotations=[
            A(5, facts=["F2"], requisites=["F1"]),  # 段5 未排期
            A(2, requisites=["F2"]),                 # F2 只在未排期段 -> 缺失
        ],
        dialogues=[D(1, 0, 4)],
        scheduled=[S(2, 20, 26)],
        unscheduled=[U(5)],
    )
    assert result.unscheduled_annotations == [
        {
            "order_index": 5,
            "segment_id": 15,
            "fact_ids": ["F2"],
            "requisite_ids": ["F1"],
            "can_provide_context": False,
        }
    ]
    missing = by_order(result)[2]["missing_requisites"][0]
    assert missing["reason"] == "only_in_unscheduled_segment"


def test_stale_dialogue_ref_listed_and_yields_no_conveyance():
    # 标注引用对白 3，但当前对白表只有 1、2
    result = review_annotations(
        facts=[F("F5", 70, 3), F("F1", 0, 1)],
        annotations=[
            A(1, facts=["F1"]),
            A(4, facts=["F5"], requisites=["F1"]),
        ],
        dialogues=[D(1, 10, 16), D(2, 22, 27)],
        scheduled=[S(1, 0, 6), S(4, 70, 78)],
        unscheduled=[],
    )
    assert result.stale_dialogue_refs == [
        {"fact_id": "F5", "dialogue_number": 3, "reveal_at": 70}
    ]
    # F5 没有任何有效来源（失效对白 + 本段才讲）-> 自引用缺失优先
    r4 = by_order(result)[4]
    assert r4["passed"] is True  # 段4 本身没有前情缺失（F5 是它讲的，不是前情）
    # 另一处把 F5 当前情的段应拿到 stale_dialogue_ref 原因
    result2 = review_annotations(
        facts=[F("F5", 70, 3)],
        annotations=[A(4, requisites=["F5"])],
        dialogues=[D(1, 10, 16), D(2, 22, 27)],
        scheduled=[S(4, 70, 78)],
        unscheduled=[],
    )
    missing = by_order(result2)[4]["missing_requisites"][0]
    assert missing["reason"] == "stale_dialogue_ref"


def test_earliest_source_prefers_dialogue_then_earliest_narration():
    # F1 同时由对白（end=24）和通过段1（end=6）讲明 -> 取更早的段1
    result = review_annotations(
        facts=[F("F1", 0, 1)],
        annotations=[A(1, facts=["F1"]), A(2, requisites=["F1"])],
        dialogues=[D(1, 20, 24)],
        scheduled=[S(1, 0, 6), S(2, 30, 36)],
        unscheduled=[],
    )
    src = by_order(result)[2]["satisfied_requisites"][0]["earliest_source"]
    assert src["kind"] == "narration" and src["conveyed_at"] == 6

    # 对白更早时取对白
    result2 = review_annotations(
        facts=[F("F1", 0, 1)],
        annotations=[A(1, facts=["F1"]), A(2, requisites=["F1"])],
        dialogues=[D(1, 0, 4)],
        scheduled=[S(1, 10, 16), S(2, 30, 36)],
        unscheduled=[],
    )
    src2 = by_order(result2)[2]["satisfied_requisites"][0]["earliest_source"]
    assert src2["kind"] == "dialogue" and src2["conveyed_at"] == 4


def test_later_segment_reason_when_only_later_passed_segment_conveys():
    # F2 由段3 讲（通过），但段2 开口更早且需要 F2 -> later_segment
    # F2 的对白引用失效（编号9），保证段3 是唯一来源
    result = review_annotations(
        facts=[F("F1", 0, 1), F("F2", 0, 9)],
        annotations=[
            A(2, requisites=["F2"]),
            A(3, facts=["F2"], requisites=["F1"]),
        ],
        dialogues=[D(1, 0, 4)],
        scheduled=[S(2, 20, 26), S(3, 40, 48)],
        unscheduled=[],
    )
    missing = by_order(result)[2]["missing_requisites"][0]
    assert missing["reason"] == "later_segment"


def test_self_reference_is_missing_at_open():
    result = review_annotations(
        facts=[F("F1", 0, 1)],
        annotations=[A(1, facts=["F1"], requisites=["F1"])],
        dialogues=[],  # 没有对白来源
        scheduled=[S(1, 10, 16)],
        unscheduled=[],
    )
    missing = by_order(result)[1]["missing_requisites"][0]
    assert missing["reason"] == "self_reference"


def test_no_source_reason():
    result = review_annotations(
        facts=[F("F9", 0, 7)],
        annotations=[A(1, requisites=["F9"])],
        dialogues=[],
        scheduled=[S(1, 10, 16)],
        unscheduled=[],
    )
    # F9 没有任何段讲、对白编号7 在空对白表里失效
    # -> stale_dialogue_ref（失效引用单列；这里同时验证它进 stale 清单）
    assert result.stale_dialogue_refs == [
        {"fact_id": "F9", "dialogue_number": 7, "reveal_at": 0}
    ]
    assert by_order(result)[1]["missing_requisites"][0]["reason"] == "stale_dialogue_ref"


def test_problem_list_flattens_with_segment_and_fact():
    result = review_annotations(
        facts=[F("F2", 30, 1), F("F3", 30, 1)],
        annotations=[A(2, facts=["F2", "F3"], requisites=["F3"])],
        dialogues=[],
        scheduled=[S(2, 27, 35)],
        unscheduled=[],
    )
    types = sorted((p["issue_type"], p["fact_id"]) for p in result.problems)
    assert ("early_reveal", "F2") in types
    assert ("early_reveal", "F3") in types
    assert ("missing_requisite", "F3") in types
    assert result.summary["early_reveal_count"] == 2
    assert result.summary["missing_requisite_count"] == 1
    assert result.summary["problem_segment_count"] == 1


def test_unannotated_scheduled_segment_is_ignored():
    result = review_annotations(
        facts=[F("F1", 0, 1)],
        annotations=[A(3, facts=["F1"])],
        dialogues=[D(1, 0, 4)],
        scheduled=[S(1, 0, 6), S(3, 40, 48)],
        unscheduled=[],
    )
    assert list(by_order(result).keys()) == [3]
    assert by_order(result)[3]["passed"] is True


def test_full_demo_scenario_counts():
    # 复刻 /demo/seed + 内置 OpenAPI 示例的基线期望
    dialogues = [D(1, 10, 16), D(2, 22, 27), D(3, 60, 68)]
    scheduled = [S(1, 0, 6), S(2, 27, 35), S(3, 40, 50), S(4, 70, 78)]
    unscheduled = [U(5)]
    facts = [
        F("F1", 0, 1), F("F2", 30, 1), F("F3", 0, 9),
        F("F4", 0, 2), F("F5", 70, 3), F("F6", 20, 1),
    ]
    annotations = [
        A(1, facts=["F1"]),
        A(2, facts=["F2", "F3"], requisites=["F1"]),
        A(3, facts=["F4", "F6"], requisites=["F3"]),
        A(4, facts=["F5"], requisites=["F4", "F6"]),
        A(5, facts=["F2"], requisites=["F1"]),
    ]
    result = review_annotations(facts, annotations, dialogues, scheduled, unscheduled)
    reviews = by_order(result)
    assert reviews[1]["passed"] is True
    assert reviews[2]["passed"] is False  # F2 提前揭晓（27 < 30）+ F3 失效对白
    assert reviews[3]["passed"] is False  # F3 只在失败段2，级联缺失
    assert reviews[4]["passed"] is True
    assert [u["order_index"] for u in result.unscheduled_annotations] == [5]
    assert [s["fact_id"] for s in result.stale_dialogue_refs] == ["F3"]
    reasons = {m["fact_id"]: m["reason"] for m in reviews[3]["missing_requisites"]}
    assert reasons == {"F3": "only_in_failed_segment"}
    # 段2：F2 提前揭晓；段3：F3 前情缺失（只由失败段2 讲，级联）。
    # F3 的失效对白引用单列在 stale_dialogue_refs，不计入段问题。
    assert result.summary["problem_count"] == 2
    assert result.summary["early_reveal_count"] == 1
    assert result.summary["missing_requisite_count"] == 1
