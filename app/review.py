"""审片核对纯算法：检查「解说稿事实标注」是否与当前对白表和排期相容。

背景口径（与 API 文档、README 保持一致）
----------------------------------------
1. 时间均为整秒，半开区间 ``[start, end)``；对白或**通过检查的解说段**
   完整播完，它所讲明的事实才算观众已知。
2. 若通过检查的解说段结束时刻恰好等于下一段解说的起点（``end == next_start``），
   该事实在下一段开口时也算已知（首尾相接允许）。
3. 解说段开口时刻 ``start`` 早于它要讲的任一事实的最早揭晓时刻
   ``reveal_at``（即 ``start < reveal_at``），属于提前揭晓问题。
4. 解说段开口时还缺任一前情（requisite），属于前情缺失问题；
   出问题的段不能算通过，它所讲的事实也**不能**为后面的段提供前情。
5. 未排期的解说段不参与时间线核对，单列 ``unscheduled_annotations``，
   它们不能讲明事实、也不能提供前情。
6. 标注里引用了对白表中已不存在的对白编号（整表替换/删除导致），
   单列 ``stale_dialogue_refs``；失效引用不产生任何讲明事件，
   因此对应事实在开口前没有有效来源时按前情缺失处理。

本模块只做纯计算（输入是普通 dataclass / dict 友好的数据），
不依赖 FastAPI、SQLite，便于单元测试。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional


# ---------------------------------------------------------------------------
# 输入数据结构
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DialogueSlot:
    """当前对白表中的一条对白；``number`` 为 1 起始的对白编号（即 ord+1）。"""

    number: int
    dialogue_id: int
    start: int
    end: int


@dataclass(frozen=True)
class ScheduledSlot:
    """当前已排期的一个解说段。"""

    segment_id: int
    order_index: int
    start: int
    end: int


@dataclass(frozen=True)
class UnscheduledSlot:
    """当前未排期的一个解说段。"""

    segment_id: int
    order_index: int


@dataclass(frozen=True)
class FactSpec:
    """剧情事实：最早可由解说揭晓的秒数 + 讲明它的对白编号。"""

    fact_id: str
    reveal_at: int
    dialogue_number: int


@dataclass(frozen=True)
class SegmentAnnotation:
    """审片员对一段解说的标注：要讲哪些事实、开口前观众得知道哪些前情。"""

    order_index: int
    fact_ids: tuple[str, ...]
    requisite_ids: tuple[str, ...]


# ---------------------------------------------------------------------------
# 输出数据结构
# ---------------------------------------------------------------------------

#: 前情缺失原因码 -> 中文说明
MISSING_REASON_TEXT = {
    "stale_dialogue_ref": "事实的讲明对白引用已不存在，且没有其它有效来源",
    "only_in_failed_segment": "事实只由未通过检查的解说段讲明，不能提供前情",
    "only_in_unscheduled_segment": "事实只由未排期的解说段讲明，不能提供前情",
    "later_segment": "事实最早由开口更晚的解说段讲明，开口前来不及",
    "no_source": "事实没有任何对白或已通过解说段讲明",
    "self_reference": "前情在本段才讲到，开口前观众还不知道",
}

#: 问题类型码 -> 中文说明
ISSUE_TYPE_TEXT = {
    "early_reveal": "解说开口早于事实允许揭晓的时刻",
    "missing_requisite": "开口时观众还缺少必需前情",
}


@dataclass
class SegmentReview:
    order_index: int
    segment_id: int
    start: int
    end: int
    fact_ids: list[str] = field(default_factory=list)
    requisite_ids: list[str] = field(default_factory=list)
    passed: bool = True
    issues: list[dict[str, Any]] = field(default_factory=list)
    #: 已满足的前情 -> 最早讲明它的对白/解说来源
    satisfied_requisites: list[dict[str, Any]] = field(default_factory=list)
    #: 未满足的前情（原因在全部段处理完后补全）
    missing_requisites: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class ReviewResult:
    conventions: list[str]
    dialogues: list[dict[str, Any]]
    stale_dialogue_refs: list[dict[str, Any]]
    unscheduled_annotations: list[dict[str, Any]]
    segment_reviews: list[dict[str, Any]]
    problems: list[dict[str, Any]]
    summary: dict[str, int]


# ---------------------------------------------------------------------------
# 来源描述
# ---------------------------------------------------------------------------


def _dialogue_source(number: int, dialogue_id: int, at: int) -> dict[str, Any]:
    return {
        "kind": "dialogue",
        "dialogue_number": number,
        "dialogue_id": dialogue_id,
        "conveyed_at": at,
    }


def _segment_source(order_index: int, segment_id: int, at: int) -> dict[str, Any]:
    return {
        "kind": "narration",
        "order_index": order_index,
        "segment_id": segment_id,
        "conveyed_at": at,
    }


def _source_rank(src: dict[str, Any]) -> tuple[int, int, int]:
    """同一时刻多来源时的确定性排序：先对白后解说，再按编号。"""
    if src["kind"] == "dialogue":
        return (src["conveyed_at"], 0, src["dialogue_number"])
    return (src["conveyed_at"], 1, src["order_index"])


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------


def review_annotations(
    facts: list[FactSpec],
    annotations: list[SegmentAnnotation],
    dialogues: list[DialogueSlot],
    scheduled: list[ScheduledSlot],
    unscheduled: list[UnscheduledSlot],
) -> ReviewResult:
    """按模块头的口径核对整份标注，返回结构化核对结果。

    参数均假定已通过服务层的结构校验（事实 id 唯一、引用的事实存在、
    标注的段号存在等）；本函数只负责时间线语义。
    """
    fact_by_id = {f.fact_id: f for f in facts}
    fact_ids = set(fact_by_id)

    dialogue_by_number = {d.number: d for d in dialogues}
    valid_dialogue_numbers = set(dialogue_by_number)

    scheduled_by_order = {s.order_index: s for s in scheduled}
    unscheduled_orders = {u.order_index for u in unscheduled}

    # 每个事实由哪些段的标注讲到（按段号排序，取最早的有效段）
    fact_mention_orders: dict[str, list[int]] = {fid: [] for fid in fact_ids}
    for ann in sorted(annotations, key=lambda a: a.order_index):
        for fid in ann.fact_ids:
            if fid in fact_mention_orders:
                fact_mention_orders[fid].append(ann.order_index)

    # ------------------------------------------------------------
    # 1) 已不存在的对白引用（整表删除/替换后失效），单列且不产生讲明事件
    # ------------------------------------------------------------
    stale_refs: list[dict[str, Any]] = []
    stale_pairs: set[tuple[str, int]] = set()
    for f in facts:
        if f.dialogue_number not in valid_dialogue_numbers:
            pair = (f.fact_id, f.dialogue_number)
            if pair in stale_pairs:
                continue
            stale_pairs.add(pair)
            stale_refs.append(
                {
                    "fact_id": f.fact_id,
                    "dialogue_number": f.dialogue_number,
                    "reveal_at": f.reveal_at,
                }
            )

    # 对白讲明事件：事实 -> 来源（仅有效编号）
    dialogue_source: dict[str, dict[str, Any]] = {}
    for f in facts:
        d = dialogue_by_number.get(f.dialogue_number)
        if d is not None:
            dialogue_source[f.fact_id] = _dialogue_source(d.number, d.dialogue_id, d.end)

    # ------------------------------------------------------------
    # 2) 未排期段的标注：单列，不能讲明事实/提供前情
    # ------------------------------------------------------------
    unscheduled_annotations: list[dict[str, Any]] = []
    for ann in sorted(annotations, key=lambda a: a.order_index):
        if ann.order_index in unscheduled_orders:
            slot = next(u for u in unscheduled if u.order_index == ann.order_index)
            unscheduled_annotations.append(
                {
                    "order_index": ann.order_index,
                    "segment_id": slot.segment_id,
                    "fact_ids": list(ann.fact_ids),
                    "requisite_ids": list(ann.requisite_ids),
                    "can_provide_context": False,
                }
            )

    # ------------------------------------------------------------
    # 3) 按排期时间线逐段核对（已排期且有标注的段）
    # ------------------------------------------------------------
    ann_by_order = {a.order_index: a for a in annotations}
    reviews: list[SegmentReview] = []
    # 已通过检查的解说段讲明的事实 -> 来源（段播完时才成立）
    narration_source: dict[str, dict[str, Any]] = {}
    passed_orders: set[int] = set()

    def earliest_source(fid: str) -> Optional[dict[str, Any]]:
        """事实 fid 在当前已构建的事件里的最早有效来源；无来源返回 None。"""
        candidates = []
        if fid in dialogue_source:
            candidates.append(dialogue_source[fid])
        if fid in narration_source:
            candidates.append(narration_source[fid])
        if not candidates:
            return None
        return min(candidates, key=_source_rank)

    for slot in sorted(scheduled, key=lambda s: s.start):
        ann = ann_by_order.get(slot.order_index)
        if ann is None:
            # 已排期但没有标注的段：无稿可核，不参与（也不产生任何事件）
            continue

        review = SegmentReview(
            order_index=slot.order_index,
            segment_id=slot.segment_id,
            start=slot.start,
            end=slot.end,
            fact_ids=list(ann.fact_ids),
            requisite_ids=list(ann.requisite_ids),
        )

        # 3a) 提前揭晓：开口早于任一事实允许揭晓的时刻
        for fid in ann.fact_ids:
            spec = fact_by_id[fid]
            if slot.start < spec.reveal_at:
                review.issues.append(
                    {
                        "type": "early_reveal",
                        "type_zh": ISSUE_TYPE_TEXT["early_reveal"],
                        "fact_id": fid,
                        "segment_start": slot.start,
                        "reveal_at": spec.reveal_at,
                        "seconds_early": spec.reveal_at - slot.start,
                    }
                )

        # 3b) 前情：开口前观众必须已经知道；end == start（首尾相接）也算已知
        for fid in ann.requisite_ids:
            src = earliest_source(fid)
            if src is not None and src["conveyed_at"] <= slot.start:
                review.satisfied_requisites.append(
                    {
                        "fact_id": fid,
                        "earliest_source": src,
                    }
                )
            else:
                review.missing_requisites.append(
                    {
                        "fact_id": fid,
                        "reason": None,  # 全部段处理完后补全
                        "reason_zh": None,
                    }
                )
                review.issues.append(
                    {
                        "type": "missing_requisite",
                        "type_zh": ISSUE_TYPE_TEXT["missing_requisite"],
                        "fact_id": fid,
                        "segment_start": slot.start,
                    }
                )

        review.passed = not review.issues
        if review.passed:
            # 只有通过检查的段，播完后才能为后面的段提供前情
            passed_orders.add(slot.order_index)
            for fid in ann.fact_ids:
                src = _segment_source(slot.order_index, slot.segment_id, slot.end)
                old = narration_source.get(fid)
                if old is None or _source_rank(src) < _source_rank(old):
                    narration_source[fid] = src
        reviews.append(review)

    # ------------------------------------------------------------
    # 4) 补全缺失前情的原因码（此时全部段的通过/未排状态都已知）
    # ------------------------------------------------------------
    for review in reviews:
        for item in review.missing_requisites:
            fid = item["fact_id"]
            spec = fact_by_id.get(fid)
            reason = _classify_missing(
                fid=fid,
                spec=spec,
                review=review,
                valid_dialogue_numbers=valid_dialogue_numbers,
                dialogue_source=dialogue_source,
                fact_mention_orders=fact_mention_orders,
                scheduled_by_order=scheduled_by_order,
                unscheduled_orders=unscheduled_orders,
                passed_orders=passed_orders,
            )
            item["reason"] = reason
            item["reason_zh"] = MISSING_REASON_TEXT[reason]
        # 同步补全 issues 里的同条缺失记录，保证扁平问题列表自带原因
        missing_by_fact = {m["fact_id"]: m for m in review.missing_requisites}
        for issue in review.issues:
            if issue["type"] == "missing_requisite":
                m = missing_by_fact[issue["fact_id"]]
                issue["reason"] = m["reason"]
                issue["reason_zh"] = m["reason_zh"]

    # ------------------------------------------------------------
    # 5) 组装输出
    # ------------------------------------------------------------
    segment_reviews = [_review_to_dict(r) for r in reviews]
    problems = _build_problems(reviews)

    review_order_set = {r.order_index for r in reviews}
    summary = {
        "fact_count": len(facts),
        "annotated_segment_count": len(annotations),
        "scheduled_annotated_count": len(review_order_set),
        "unscheduled_annotated_count": len(unscheduled_annotations),
        "passed_segment_count": sum(1 for r in reviews if r.passed),
        "problem_segment_count": sum(1 for r in reviews if not r.passed),
        "early_reveal_count": sum(
            1 for r in reviews for i in r.issues if i["type"] == "early_reveal"
        ),
        "missing_requisite_count": sum(
            1 for r in reviews for i in r.issues if i["type"] == "missing_requisite"
        ),
        "stale_dialogue_ref_count": len(stale_refs),
        "problem_count": len(problems),
    }

    return ReviewResult(
        conventions=[
            "对白编号按当前对白表的 1 起始顺序（ord+1）；整表替换/删除后旧编号可能失效。",
            "事实在对白播完（end 时刻）或通过检查的解说段播完后才算讲明；"
            "解说段 end 等于下一段 start（首尾相接）时，下一段开口即视为已知。",
            "未通过检查的解说段、未排期的解说段都不能为后续段提供前情。",
            "引用了已不存在对白编号的事实单列在 stale_dialogue_refs，失效引用不产生讲明事件。",
        ],
        dialogues=[
            {
                "number": d.number,
                "order_index": d.number - 1,
                "dialogue_id": d.dialogue_id,
                "start": d.start,
                "end": d.end,
            }
            for d in sorted(dialogues, key=lambda x: x.number)
        ],
        stale_dialogue_refs=stale_refs,
        unscheduled_annotations=unscheduled_annotations,
        segment_reviews=segment_reviews,
        problems=problems,
        summary=summary,
    )


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------


def _classify_missing(
    *,
    fid: str,
    spec: Optional[FactSpec],
    review: SegmentReview,
    valid_dialogue_numbers: set[int],
    dialogue_source: dict[str, dict[str, Any]],
    fact_mention_orders: dict[str, list[int]],
    scheduled_by_order: dict[int, ScheduledSlot],
    unscheduled_orders: set[int],
    passed_orders: set[int],
) -> str:
    """判定一条前情为什么在本段开口前未知。"""
    # 自引用：本段自己就要讲这个事实（开口的瞬间还没讲）
    if fid in set(review.fact_ids):
        return "self_reference"

    mentions = fact_mention_orders.get(fid, [])

    # 有讲述段时，优先按“讲述段为什么没兜住”分类
    if mentions:
        unsched_mentions = [o for o in mentions if o in unscheduled_orders]
        sched_mentions = [o for o in mentions if o in scheduled_by_order]

        # 只在未排期段里讲到
        if unsched_mentions and not sched_mentions:
            return "only_in_unscheduled_segment"

        # 已排期的讲述段里没有任何一个通过检查（失败段不能提供前情）
        if sched_mentions and not any(o in passed_orders for o in sched_mentions):
            return "only_in_failed_segment"

        # 有通过的讲述段，但都在本段开口之后才播完
        if sched_mentions and all(
            scheduled_by_order[o].start >= review.start
            for o in sched_mentions
            if o in passed_orders
        ):
            return "later_segment"

    # 没有任何能兜住的讲述段：对白引用失效则归 stale，否则无来源
    if (
        spec is not None
        and spec.dialogue_number not in valid_dialogue_numbers
        and fid not in dialogue_source
    ):
        return "stale_dialogue_ref"
    return "no_source"


def _review_to_dict(r: SegmentReview) -> dict[str, Any]:
    return {
        "order_index": r.order_index,
        "segment_id": r.segment_id,
        "start": r.start,
        "end": r.end,
        "fact_ids": r.fact_ids,
        "requisite_ids": r.requisite_ids,
        "passed": r.passed,
        "issues": r.issues,
        "satisfied_requisites": r.satisfied_requisites,
        "missing_requisites": r.missing_requisites,
    }


def _build_problems(reviews: list[SegmentReview]) -> list[dict[str, Any]]:
    """扁平问题清单：按段号、问题类型列出段号与事实。"""
    problems: list[dict[str, Any]] = []
    for r in sorted(reviews, key=lambda x: x.order_index):
        for issue in r.issues:
            problems.append(
                {
                    "order_index": r.order_index,
                    "segment_id": r.segment_id,
                    "fact_id": issue["fact_id"],
                    "issue_type": issue["type"],
                    "issue_zh": issue["type_zh"],
                    "reason": issue.get("reason"),
                    "reason_zh": issue.get("reason_zh"),
                    "segment_start": r.start,
                    "reveal_at": issue.get("reveal_at"),
                }
            )
    return problems
