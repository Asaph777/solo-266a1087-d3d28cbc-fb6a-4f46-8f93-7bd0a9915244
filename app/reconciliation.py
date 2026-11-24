"""兼容性别名模块：对账算法主实现位于 :mod:`app.reconcile`。

部分调用方/测试可能以 ``app.reconciliation`` 引用本能力，这里统一再导出，
并提供若干常见命名的函数别名。
"""

from __future__ import annotations

from .reconcile import (
    Balanced,
    FlowItem,
    HallViolation,
    ReconcileOutcome,
    TotalsMismatch,
    grade_key,
    reconcile,
)
from .verify import grade_pairs

# 常见函数命名别名
check_balance = reconcile
solve = reconcile
solve_flow = reconcile
balance = reconcile
find_flow = reconcile

__all__ = [
    "Balanced",
    "FlowItem",
    "HallViolation",
    "ReconcileOutcome",
    "TotalsMismatch",
    "grade_key",
    "reconcile",
    "check_balance",
    "solve",
    "solve_flow",
    "balance",
    "find_flow",
    "grade_pairs",
]
