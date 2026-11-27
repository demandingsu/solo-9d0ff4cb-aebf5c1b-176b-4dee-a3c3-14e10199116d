"""请求 / 响应模型。

为方便演示与对接，输入模型对常见字段名做了别名兼容
（例如 duration / length / duration_seconds 都表示时长）。
输出字段保持唯一、规范，并额外给出布尔/中文状态，避免歧义。
"""

from __future__ import annotations

import re
from typing import Annotated, Any, Optional

from pydantic import (
    AliasChoices,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    model_validator,
)


# ---------------------------------------------------------------------------
# 整秒：接受整数、整数值浮点、整数字符串；拒绝小数与布尔
# ---------------------------------------------------------------------------

def _to_whole_second(v: Any) -> int:
    if isinstance(v, bool):
        raise ValueError("时间必须是整秒，不能是布尔值")
    if isinstance(v, int):
        return v
    if isinstance(v, float):
        if v != v or v in (float("inf"), float("-inf")) or not v.is_integer():
            raise ValueError("时间必须是整秒")
        return int(v)
    if isinstance(v, str):
        s = v.strip()
        if re.fullmatch(r"[+-]?\d+", s):
            return int(s)
        try:
            f = float(s)
        except ValueError as exc:
            raise ValueError("时间必须是整数秒") from exc
        if not f.is_integer():
            raise ValueError("时间必须是整秒（小数秒不接受）")
        return int(f)
    raise ValueError("时间必须是整秒")


Second = Annotated[int, BeforeValidator(_to_whole_second)]


class _FlexibleModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")


# ---------------------------------------------------------------------------
# 短片
# ---------------------------------------------------------------------------

class FilmCreate(_FlexibleModel):
    title: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("title", "name", "film_title"),
    )
    duration: Second = Field(
        ge=1,
        le=600,
        validation_alias=AliasChoices(
            "duration", "duration_seconds", "length", "length_seconds"
        ),
        description="片长（整秒），不超过 600 秒（10 分钟）",
    )


class FilmUpdate(_FlexibleModel):
    title: Optional[str] = None


# ---------------------------------------------------------------------------
# 对白
# ---------------------------------------------------------------------------

class DialogueIn(_FlexibleModel):
    start: Second = Field(
        ge=0,
        validation_alias=AliasChoices(
            "start", "start_sec", "start_second", "start_time", "from"
        ),
    )
    end: Second = Field(
        validation_alias=AliasChoices(
            "end", "end_sec", "end_second", "end_time", "to"
        ),
    )
    speaker: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("speaker", "role", "character"),
    )
    text: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices(
            "text", "content", "label", "subtitle"
        ),
    )

    @model_validator(mode="after")
    def _check_order(self) -> "DialogueIn":
        # 与业务层一致的基本顺序校验（片长上界在业务层拿 film 后再查）
        if self.end <= self.start:
            raise ValueError("对白时段必须满足 0 <= start < end（半开整秒区间）")
        return self


class DialogueBatch(_FlexibleModel):
    """接受 {'dialogues': [...]}、裸数组、单个对白对象三种形态。"""

    dialogues: list[DialogueIn]

    @model_validator(mode="before")
    @classmethod
    def _wrap(cls, data: Any) -> Any:
        if isinstance(data, list):
            return {"dialogues": data}
        if isinstance(data, dict):
            if "dialogues" in data and isinstance(data["dialogues"], list):
                return data
            for key in ("dialogs", "items", "data"):
                if isinstance(data.get(key), list):
                    return {"dialogues": data[key]}
            # 单个对白对象
            if "start" in data or "start_sec" in data:
                return {"dialogues": [data]}
        return data


# ---------------------------------------------------------------------------
# 解说段
# ---------------------------------------------------------------------------

class SegmentIn(_FlexibleModel):
    order_index: Optional[int] = Field(
        default=None,
        validation_alias=AliasChoices(
            "order_index", "order", "index", "seq", "sequence", "no"
        ),
        description="剧情顺序（从 1 开始）；省略时按数组顺序",
    )
    window_start: Second = Field(
        ge=0,
        validation_alias=AliasChoices(
            "window_start", "win_start", "start_window", "window_start_sec", "ws"
        ),
    )
    window_end: Second = Field(
        validation_alias=AliasChoices(
            "window_end", "win_end", "end_window", "window_end_sec", "we"
        ),
    )
    duration: Second = Field(
        ge=1,
        validation_alias=AliasChoices(
            "duration", "length", "dur", "duration_seconds"
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def _unfold_window(cls, data: Any) -> Any:
        """支持 window=[start,end] 或 window={'start':..,'end':..}。"""
        if not isinstance(data, dict):
            return data
        d = dict(data)
        w = None
        for key in ("window", "time_window", "playable_window", "range"):
            if key in d:
                w = d.pop(key)
                break
        if w is not None and "window_start" not in d and "win_start" not in d:
            if isinstance(w, (list, tuple)) and len(w) == 2:
                d.setdefault("window_start", w[0])
                d.setdefault("window_end", w[1])
            elif isinstance(w, dict):
                d.setdefault("window_start", w.get("start", w.get("window_start")))
                d.setdefault("window_end", w.get("end", w.get("window_end")))
        return d

    @model_validator(mode="after")
    def _check(self) -> "SegmentIn":
        if self.window_end <= self.window_start:
            raise ValueError("可播窗口必须满足 window_start < window_end")
        return self


class SegmentBatch(_FlexibleModel):
    """接受 {'segments': [...]}、裸数组、单个解说对象。"""

    segments: list[SegmentIn]

    @model_validator(mode="before")
    @classmethod
    def _wrap(cls, data: Any) -> Any:
        if isinstance(data, list):
            return {"segments": data}
        if isinstance(data, dict):
            for key in ("segments", "narrations", "descriptions", "items", "ads"):
                if isinstance(data.get(key), list):
                    return {"segments": data[key]}
            if any(k in data for k in ("duration", "window_start", "window")):
                return {"segments": [data]}
        return data


# ---------------------------------------------------------------------------
# 一次性录入（对白 + 解说）
# ---------------------------------------------------------------------------

class IntakeIn(_FlexibleModel):
    dialogues: list[DialogueIn] = Field(default_factory=list)
    segments: list[SegmentIn] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _normalize_keys(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        d = dict(data)
        if "dialogues" not in d:
            for k in ("dialogs",):
                if k in d:
                    d["dialogues"] = d[k]
                    break
        if "segments" not in d:
            for k in ("narrations", "descriptions", "items", "ads"):
                if isinstance(d.get(k), list):
                    d["segments"] = d[k]
                    break
        return d


# ---------------------------------------------------------------------------
# 实录 / 锁定
# ---------------------------------------------------------------------------

class RecordingIn(_FlexibleModel):
    recorded_start: Second = Field(
        validation_alias=AliasChoices(
            "recorded_start", "start", "actual_start", "recording_start"
        ),
    )
    recorded_end: Second = Field(
        validation_alias=AliasChoices(
            "recorded_end", "end", "actual_end", "recording_end"
        ),
    )

    @model_validator(mode="after")
    def _check(self) -> "RecordingIn":
        if self.recorded_end <= self.recorded_start:
            raise ValueError("实录时段必须满足 start < end")
        return self


# ---------------------------------------------------------------------------
# 审片标注（事实揭晓表 + 逐解说段标注）
# ---------------------------------------------------------------------------


def _str_list(v: Any) -> list[str]:
    """字符串 -> 单元素列表；列表元素统一转成去空白的非空字符串。"""
    if v is None:
        return []
    if isinstance(v, str):
        v = [v]
    if not isinstance(v, (list, tuple)):
        raise ValueError("必须是字符串或字符串数组")
    out = [str(x).strip() for x in v]
    if any(not x for x in out):
        raise ValueError("事实 id 不能为空字符串")
    return out


FactIdList = Annotated[list[str], BeforeValidator(_str_list)]


class FactIn(_FlexibleModel):
    """剧情事实：最早可由解说揭晓的秒数 + 讲明它的对白编号（1 起始）。"""

    fact_id: str = Field(
        validation_alias=AliasChoices("fact_id", "id", "fact", "key"),
    )
    reveal_at: Second = Field(
        ge=0,
        validation_alias=AliasChoices(
            "reveal_at", "earliest_reveal_at", "reveal_second",
            "earliest_second", "reveal_time",
        ),
        description="该事实最早可由解说揭晓的秒数；解说开口早于它即提前揭晓",
    )
    dialogue_number: int = Field(
        ge=1,
        validation_alias=AliasChoices(
            "dialogue_number", "dialogue_no", "dialogue_ref",
            "dialogue_index", "dialogue_id_ref", "dialogue",
        ),
        description="讲明该事实的对白编号（当前对白表的 1 起始顺序号）",
    )

    @model_validator(mode="after")
    def _check_id(self) -> "FactIn":
        self.fact_id = self.fact_id.strip()
        if not self.fact_id:
            raise ValueError("fact_id 不能为空")
        return self


class SegmentAnnotationIn(_FlexibleModel):
    """逐解说段标注：要讲哪些事实、开口前观众得知道哪些前情。"""

    order_index: int = Field(
        ge=1,
        validation_alias=AliasChoices(
            "order_index", "order", "segment_order", "index", "seq", "no",
        ),
        description="解说段的剧情顺序号（与排期段 order_index 对应）",
    )
    fact_ids: FactIdList = Field(
        default_factory=list,
        validation_alias=AliasChoices(
            "fact_ids", "facts", "fact", "tells", "conveys",
        ),
    )
    requisite_ids: FactIdList = Field(
        default_factory=list,
        validation_alias=AliasChoices(
            "requisite_ids", "requisites", "prerequisites",
            "prerequisite_fact_ids", "requires", "context",
        ),
    )


class ScriptReviewIn(_FlexibleModel):
    """审片员提交的整份标注。"""

    facts: list[FactIn] = Field(default_factory=list)
    annotations: list[SegmentAnnotationIn] = Field(
        default_factory=list,
        validation_alias=AliasChoices(
            "annotations", "segment_annotations", "segments", "notes",
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def _normalize_keys(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        d = dict(data)
        if "facts" not in d:
            for k in ("fact_sheet", "fact_list", "plot_facts"):
                if isinstance(d.get(k), list):
                    d["facts"] = d[k]
                    break
        if "annotations" not in d:
            for k in ("segment_annotations", "segment_notes", "ads"):
                if isinstance(d.get(k), list):
                    d["annotations"] = d[k]
                    break
        return d
