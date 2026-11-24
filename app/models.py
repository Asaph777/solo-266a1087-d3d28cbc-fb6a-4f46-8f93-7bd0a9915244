"""请求 / 响应模型。"""

from __future__ import annotations

from typing import Any, List, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator

# SQLite INTEGER 为 64 位有符号整数，坐标上限据此约束
MAX_COORD = 2**63 - 1

MAX_RULES = 40  # 每版最多 40 条规则

MAX_COUNTS = 256  # 一份汇总最多填写的等级条目数


class IntervalIn(BaseModel):
    """非负整数闭区间。"""

    min: int = Field(ge=0, le=MAX_COORD, description="下界（含）")
    max: int = Field(ge=0, le=MAX_COORD, description="上界（含）")

    @model_validator(mode="after")
    def _ordered(self) -> "IntervalIn":
        if self.min > self.max:
            raise ValueError("区间下界不能大于上界")
        return self


class RuleIn(BaseModel):
    """一条分级规则：两个闭区间 + 一个等级。"""

    thickness: IntervalIn = Field(description="厚度闭区间（微米）")
    strength: IntervalIn = Field(description="抗折强度闭区间（千帕）")
    grade: str = Field(min_length=1, max_length=64, description="命中时判定的等级")


class TableIn(BaseModel):
    """首版登记请求。"""

    rules: List[RuleIn] = Field(default_factory=list, max_length=MAX_RULES)


class SwapIn(BaseModel):
    """换版请求：所见版号 + 新表 + 允许改判的厚度、强度闭区间。"""

    seen_version: int = Field(ge=1, description="客户端所见的现行版号")
    rules: List[RuleIn] = Field(max_length=MAX_RULES, description="新分级表")
    allowed_thickness: IntervalIn = Field(description="允许改判的厚度闭区间（微米）")
    allowed_strength: IntervalIn = Field(description="允许改判的强度闭区间（千帕）")


class VersionOut(BaseModel):
    version: int


class TableOut(BaseModel):
    version: int
    rules: List[RuleIn]


class GradeOut(BaseModel):
    """分级查询结果：所用版号 + 等级（grade 为 null 表示未分级）。"""

    version: int
    thickness: int
    strength: int
    grade: Optional[str]
    graded: bool


# ---------------------------------------------------------------------------
# 批次对账
# ---------------------------------------------------------------------------

# 字典形式的件数汇总里，这些键视为"未分级"（对应 grade = null）
_UNGRADED_DICT_KEYS = {
    "",
    "null",
    "none",
    "ungraded",
    "ungraded_count",
    "未分级",
    "未评级",
}


def _dict_key_to_grade(key: Any) -> Optional[str]:
    if key is None:
        return None
    if isinstance(key, str) and key.strip().lower() in _UNGRADED_DICT_KEYS:
        return None
    return str(key)


class GradeCountIn(BaseModel):
    """一个等级的件数；grade 为 null（或省略）表示未分级。"""

    model_config = ConfigDict(extra="ignore")

    grade: Optional[str] = Field(default=None, max_length=64, description="等级名；null 表示未分级")
    count: int = Field(ge=0, le=MAX_COORD, description="非负整数件数")

    @model_validator(mode="before")
    @classmethod
    def _accept_field_aliases(cls, data: Any) -> Any:
        """兼容 {name/grade_name, quantity/pieces/...} 等常见字段命名。"""
        if isinstance(data, (list, tuple)) and len(data) == 2:
            return {"grade": data[0], "count": data[1]}
        if not isinstance(data, dict):
            return data
        normalized = dict(data)
        if "grade" not in normalized:
            for key in ("name", "grade_name", "level", "g"):
                if key in normalized:
                    normalized["grade"] = normalized[key]
                    break
        # 空白字符串等级按"未分级"处理（与 grade=null 等价）
        grade = normalized.get("grade")
        if isinstance(grade, str) and grade.strip() == "":
            normalized["grade"] = None
        if "count" not in normalized:
            for key in (
                "quantity",
                "pieces",
                "piece_count",
                "num",
                "n",
                "total",
                "value",
                "c",
            ):
                if key in normalized:
                    normalized["count"] = normalized[key]
                    break
        return normalized


class SummaryIn(BaseModel):
    """一份等级件数汇总：已发布分级表版号 + 各级非负整数件数。

    counts 既可传 ``[{"grade": ..., "count": ...}]``（grade=null 为未分级），
    也可传 ``{"等级": 件数}`` 字典；未填的等级按零计。
    """

    model_config = ConfigDict(extra="ignore")

    table_version: int = Field(ge=1, description="已发布的分级表版号")
    counts: List[GradeCountIn] = Field(
        default_factory=list, max_length=MAX_COUNTS, description="各等级件数"
    )
    # 仅为兼容顶层 /reconciliations 路由把批号放在请求体里的写法
    batch_id: Optional[str] = Field(default=None, min_length=1, max_length=128)
    batch: Optional[str] = Field(default=None, min_length=1, max_length=128)
    # 待核汇总凭所见原汇总修订号提交；放在基类里一起做别名归一化
    seen_original_revision: Optional[int] = Field(default=None, ge=1)

    @model_validator(mode="before")
    @classmethod
    def _normalize_request(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        normalized = dict(data)

        # 兼容 {"summary": {...}} / {"pending_summary": {...}} 等嵌套写法
        for wrap_key in (
            "summary",
            "original_summary",
            "pending_summary",
            "pending",
            "candidate",
            "data",
            "payload",
        ):
            inner = normalized.get(wrap_key)
            if isinstance(inner, dict) and any(
                key in inner for key in ("counts", "grades", "items", "grade_counts")
            ):
                merged = dict(inner)
                for key, value in normalized.items():
                    if key != wrap_key:
                        merged.setdefault(key, value)
                normalized = merged
                break

        if "table_version" not in normalized:
            # 待核汇总风格的别名优先，其次通用别名，最后原汇总风格别名
            for key in (
                "pending_table_version",
                "candidate_table_version",
                "new_table_version",
                "new_version",
                "version",
                "grading_table_version",
                "table_ver",
                "tv",
                "original_table_version",
                "old_table_version",
            ):
                if key in normalized and normalized[key] is not None:
                    normalized["table_version"] = normalized[key]
                    break

        if "counts" not in normalized:
            for key in (
                "pending_counts",
                "new_counts",
                "candidate_counts",
                "grade_counts",
                "counts_by_grade",
                "grades",
                "items",
                "entries",
                "original_counts",
                "old_counts",
            ):
                if key in normalized:
                    normalized["counts"] = normalized[key]
                    break

        counts = normalized.get("counts")
        if isinstance(counts, dict):
            entries = []
            for grade_key, value in counts.items():
                grade = _dict_key_to_grade(grade_key)
                if isinstance(value, dict):
                    value = value.get(
                        "count",
                        value.get("quantity", value.get("pieces", value.get("value", 0))),
                    )
                entries.append({"grade": grade, "count": value})
            normalized["counts"] = entries
        elif counts is None:
            normalized["counts"] = []

        # 兼容旁置的未分级件数字段：ungraded / ungraded_count / ...
        entries = normalized["counts"]

        def _entry_grade(entry: Any) -> Any:
            if isinstance(entry, dict):
                return entry.get("grade")
            if isinstance(entry, (list, tuple)) and entry:
                return entry[0]
            return None

        has_null_grade = any(_entry_grade(e) in (None, "") for e in entries)
        if not has_null_grade:
            for key in (
                "ungraded",
                "ungraded_count",
                "ungraded_pieces",
                "ungraded_total",
            ):
                if key in normalized and normalized[key] is not None:
                    entries.append({"grade": None, "count": normalized[key]})
                    break

        if "seen_original_revision" not in normalized:
            for key in (
                "seen_revision",
                "original_revision",
                "base_revision",
                "seen_original_rev",
                "expected_revision",
                "revision",
                "rev",
            ):
                if key in normalized and normalized[key] is not None:
                    normalized["seen_original_revision"] = normalized[key]
                    break

        if not normalized.get("batch_id") and normalized.get("batch"):
            normalized["batch_id"] = normalized["batch"]

        return normalized

    @model_validator(mode="after")
    def _unique_grade_entries(self) -> "SummaryIn":
        seen = set()
        for entry in self.counts:
            if entry.grade in seen:
                raise ValueError(f"等级 {entry.grade!r} 的件数重复填写，请合并为一条")
            seen.add(entry.grade)
        return self


class OriginalSummaryIn(SummaryIn):
    """登记 / 更正原汇总的请求体。"""


class PendingSummaryIn(SummaryIn):
    """交待核汇总：必须带所见的原汇总修订号。"""

    seen_original_revision: int = Field(
        ge=1, description="客户端所见的原汇总修订号"
    )
