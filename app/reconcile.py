"""批次对账：两份等级件数汇总能否来自同一批陶瓷样品。

同一批样品分别按两版分级表（各自首条命中）判级，得到两份
"等级 → 件数"汇总。两份汇总能同时入月报，当且仅当存在一份等级流向
``f(原等级 a, 新等级 b) >= 0`` 满足：

- 对每个原等级 a：``Σ_b f(a, b) = 原汇总[a]``；
- 对每个新等级 b：``Σ_a f(a, b) = 待核汇总[b]``；
- ``f(a, b) > 0`` 仅当存在读数在原版判 a、新版判 b
  （兼容对由 :func:`app.verify.grade_pairs` 符号化求出，附见证读数）。

核对全程在"等级"粒度聚合进行：节点数只取决于等级数（每版至多 41 个
可能等级），配平用 Dinic 最大流，边容量就是件数——**不逐样品展开**，
耗时与件数大小无关；兼容对用平面端点划分求出——**不逐点枚举读数**。

配不平且总数相等时，取最大流残量网络中从源可达的原等级集合 S。
最大流最小割定理保证 ``件数(S) > 件数(N(S))``，其中 N(S) 是 S 在兼容
二分图上能流向的全部新等级，这正是 Hall 条件的一组违背见证。
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Dict, List, Sequence, Tuple, Union

from .verify import Grade, Rule, grade_pairs

Reading = Tuple[int, int]  # (厚度, 强度)


def grade_key(g: Grade) -> Tuple[int, str]:
    """稳定排序键：未分级（None）在最前，其余按等级名排序。"""
    return (0, "") if g is None else (1, g)


@dataclass(frozen=True)
class FlowItem:
    """一条非零等级流向：count 件从 old_grade 判成 new_grade，附见证读数。"""

    old_grade: Grade
    new_grade: Grade
    count: int
    reading: Reading


@dataclass(frozen=True)
class Balanced:
    """配平成功：flow 是一份满足两份汇总的等级流向。"""

    flow: List[FlowItem]


@dataclass(frozen=True)
class TotalsMismatch:
    """两份汇总总数不同，必然无法配平，直接报两边总数。"""

    original_total: int
    pending_total: int


@dataclass(frozen=True)
class HallViolation:
    """总数相同但配不平：一组原等级的件数超过它们能流向的新等级件数。"""

    original_grades: List[Grade]  # S：残量网络中从源可达的原等级
    original_total: int  # S 的件数合计
    reachable_grades: List[Grade]  # N(S)：S 能流向的全部新等级
    reachable_total: int  # N(S) 在待核汇总中的件数合计


ReconcileOutcome = Union[Balanced, TotalsMismatch, HallViolation]


class _Dinic:
    """Dinic 最大流（整数容量）。

    复杂度只依赖节点数与边数，推送的是瓶颈容量（整批件数），
    不会逐件样品增广。图用可变 list 边表示，边格式
    ``[终点, 剩余容量, 反向边下标]``。
    """

    __slots__ = ("n", "adj")

    def __init__(self, n: int) -> None:
        self.n = n
        self.adj: List[List[List[int]]] = [[] for _ in range(n)]

    def add_edge(self, u: int, v: int, cap: int) -> int:
        """加一条容量 cap 的有向边，返回其在 adj[u] 中的下标。"""
        u_idx = len(self.adj[u])
        v_idx = len(self.adj[v])
        self.adj[u].append([v, cap, v_idx])
        self.adj[v].append([u, 0, u_idx])
        return u_idx

    def edge_flow(self, u: int, idx: int) -> int:
        """正向边已推送的流量，等于其反向边的当前容量。"""
        edge = self.adj[u][idx]
        v, rev_idx = edge[0], edge[2]
        return int(self.adj[v][rev_idx][1])

    def max_flow(self, source: int, sink: int, supply: int) -> int:
        if supply <= 0:
            return 0
        n, adj = self.n, self.adj
        total = 0
        while True:
            level = [-1] * n
            level[source] = 0
            queue = deque([source])
            while queue:
                u = queue.popleft()
                for edge in adj[u]:
                    v, cap = edge[0], edge[1]
                    if cap > 0 and level[v] < 0:
                        level[v] = level[u] + 1
                        queue.append(v)
            if level[sink] < 0:
                return total

            it = [0] * n

            def dfs(u: int, pushed_limit: int) -> int:
                if u == sink:
                    return pushed_limit
                while it[u] < len(adj[u]):
                    edge = adj[u][it[u]]
                    v, cap = edge[0], edge[1]
                    if cap > 0 and level[v] == level[u] + 1:
                        pushed = dfs(v, min(pushed_limit, cap))
                        if pushed:
                            edge[1] -= pushed
                            adj[v][edge[2]][1] += pushed
                            return pushed
                    it[u] += 1
                return 0

            while True:
                pushed = dfs(source, supply)
                if pushed == 0:
                    break
                total += pushed

    def reachable_from(self, source: int) -> List[bool]:
        """最大流结束后，残量容量 > 0 的边能从 source 到达的节点集。"""
        seen = [False] * self.n
        seen[source] = True
        queue = deque([source])
        while queue:
            u = queue.popleft()
            for edge in self.adj[u]:
                v, cap = edge[0], edge[1]
                if cap > 0 and not seen[v]:
                    seen[v] = True
                    queue.append(v)
        return seen


def reconcile(
    old_rules: Sequence[Rule],
    original_counts: Dict[Grade, int],
    new_rules: Sequence[Rule],
    pending_counts: Dict[Grade, int],
) -> ReconcileOutcome:
    """核对两份汇总能否同时成立，返回流向或配平失败见证。

    ``original_counts`` / ``pending_counts`` 为 ``{等级: 件数}``，
    等级 None 表示未分级；未出现的等级按 0 件处理。
    """
    original_total = sum(original_counts.values())
    pending_total = sum(pending_counts.values())
    if original_total != pending_total:
        return TotalsMismatch(
            original_total=original_total,
            pending_total=pending_total,
        )

    # 兼容二分图：每个兼容对附一组两版确实如此判级的见证读数。
    pairs = grade_pairs(old_rules, new_rules)

    # 0 件的等级无需进流图（未填等级按零计）；填了正数但该版判不出的
    # 等级会成为孤立点，自然导致配不平并落入 Hall 见证。
    orig_grades = sorted(
        (g for g, c in original_counts.items() if c > 0), key=grade_key
    )
    pend_grades = sorted(
        (g for g, c in pending_counts.items() if c > 0), key=grade_key
    )
    n_old, n_new = len(orig_grades), len(pend_grades)

    source = 0
    old_base = 1
    new_base = old_base + n_old
    sink = new_base + n_new
    dinic = _Dinic(sink + 1)

    old_node = {g: old_base + i for i, g in enumerate(orig_grades)}
    new_node = {g: new_base + j for j, g in enumerate(pend_grades)}

    for g in orig_grades:
        dinic.add_edge(source, old_node[g], original_counts[g])
    for g in pend_grades:
        dinic.add_edge(new_node[g], sink, pending_counts[g])

    # 中间边容量取总数即等价于无穷大（任何单条边都不可能超过总件数）。
    middle_edges: List[Tuple[Grade, Grade, int, int]] = []
    for (old_g, new_g), reading in pairs.items():
        u = old_node.get(old_g)
        v = new_node.get(new_g)
        if u is None or v is None:
            continue
        idx = dinic.add_edge(u, v, original_total)
        middle_edges.append((old_g, new_g, u, idx))

    flow_value = dinic.max_flow(source, sink, original_total)

    if flow_value < original_total:
        reachable = dinic.reachable_from(source)
        violated = [g for g in orig_grades if reachable[old_node[g]]]
        violated_set = set(violated)
        # N(S) 取兼容图上的全部邻居，含待核汇总未填（0 件）的等级。
        neighborhood = sorted(
            {new_g for (old_g, new_g) in pairs if old_g in violated_set},
            key=grade_key,
        )
        return HallViolation(
            original_grades=violated,
            original_total=sum(original_counts[g] for g in violated),
            reachable_grades=neighborhood,
            reachable_total=sum(pending_counts.get(g, 0) for g in neighborhood),
        )

    flow: List[FlowItem] = []
    for old_g, new_g, u, idx in middle_edges:
        amount = dinic.edge_flow(u, idx)
        if amount > 0:
            flow.append(
                FlowItem(
                    old_grade=old_g,
                    new_grade=new_g,
                    count=amount,
                    reading=pairs[(old_g, new_g)],
                )
            )
    flow.sort(key=lambda item: (grade_key(item.old_grade), grade_key(item.new_grade)))
    return Balanced(flow=flow)
