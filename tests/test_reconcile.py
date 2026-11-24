"""批次对账核心算法的单元测试。

包含：
- 兼容对与见证读数合法性；
- 配平流向满足两份汇总；
- 总数不符 / Hall 违背见证；
- 大件数、大坐标下不逐样品、不逐点枚举；
- 随机场景与逐点枚举 + 子集 Hall 判定的独立暴力对照。
"""

import random

from app.reconcile import (
    Balanced,
    HallViolation,
    TotalsMismatch,
    reconcile,
)
from app.verify import Interval, Rule, grade_of, grade_pairs


def R(t0, t1, s0, s1, g):
    return Rule(Interval(t0, t1), Interval(s0, s1), g)


def validate_flow(outcome, old_rules, orig, new_rules, pend):
    """配平结果必须给出一份严格满足两边件数的流向，且每条边见证合法。"""
    assert isinstance(outcome, Balanced)
    row = {}
    col = {}
    total = 0
    for item in outcome.flow:
        assert item.count > 0
        t, s = item.reading
        assert grade_of(old_rules, t, s) == item.old_grade
        assert grade_of(new_rules, t, s) == item.new_grade
        row[item.old_grade] = row.get(item.old_grade, 0) + item.count
        col[item.new_grade] = col.get(item.new_grade, 0) + item.count
        total += item.count
    for g, c in orig.items():
        assert row.get(g, 0) == c
    for g, c in pend.items():
        assert col.get(g, 0) == c
    assert total == sum(orig.values()) == sum(pend.values())


def validate_hall(outcome, orig, pend, pairs):
    """Hall 见证必须满足 S 件数 > N(S) 件数，且 N(S) 恰为兼容邻居集。"""
    assert isinstance(outcome, HallViolation)
    s_set = set(outcome.original_grades)
    expected_neighbors = {b for (a, b) in pairs if a in s_set}
    assert set(outcome.reachable_grades) == expected_neighbors
    assert outcome.original_total == sum(orig.get(g, 0) for g in s_set)
    assert outcome.reachable_total == sum(
        pend.get(g, 0) for g in expected_neighbors
    )
    assert outcome.original_total > outcome.reachable_total


# ---------- 兼容对 ----------

def test_grade_pairs_records_valid_witness():
    old = [R(0, 100, 0, 100, "A"), R(101, 200, 0, 100, "B")]
    new = [R(0, 50, 0, 100, "X"), R(51, 200, 0, 100, "Y")]
    pairs = grade_pairs(old, new)
    # A 被拆到 X/Y；B 只能到 Y；两版都覆盖不到的点给出 (None, None)
    assert pairs[("A", "X")] is not None
    assert pairs[("A", "Y")] is not None
    assert pairs[("B", "Y")] is not None
    assert (None, None) in pairs
    for (go, gn), (t, s) in pairs.items():
        assert grade_of(old, t, s) == go
        assert grade_of(new, t, s) == gn


def test_grade_pairs_first_match_semantics():
    old = [R(0, 10, 0, 10, "A"), R(0, 10, 0, 10, "B")]  # 永远 A
    new = [R(0, 10, 0, 10, "B"), R(0, 10, 0, 10, "A")]  # 永远 B
    pairs = grade_pairs(old, new)
    assert ("A", "B") in pairs
    assert ("A", "A") not in pairs
    assert ("B", "B") not in pairs


# ---------- 配平成功 ----------

def test_balanced_identity_versions():
    rules = [R(0, 10, 0, 10, "A"), R(11, 20, 0, 10, "B")]
    orig = {"A": 5, "B": 7, None: 2}
    outcome = reconcile(rules, dict(orig), rules, dict(orig))
    validate_flow(outcome, rules, orig, rules, orig)
    # 同版汇总必然只能同等级对流
    assert {(i.old_grade, i.new_grade) for i in outcome.flow} <= {
        ("A", "A"), ("B", "B"), (None, None)
    }


def test_balanced_many_to_one_split():
    old = [R(0, 50, 0, 10, "优"), R(51, 100, 0, 10, "良")]
    new = [R(0, 100, 0, 10, "合")]
    orig = {"优": 6, "良": 4}
    pend = {"合": 10}
    outcome = reconcile(old, orig, new, pend)
    validate_flow(outcome, old, orig, new, pend)
    assert {(i.old_grade, i.new_grade) for i in outcome.flow} == {
        ("优", "合"), ("良", "合")
    }


def test_zero_totals_always_balanced():
    rules = [R(0, 10, 0, 10, "A")]
    outcome = reconcile(rules, {"A": 0}, [], {"X": 0})
    assert isinstance(outcome, Balanced) and outcome.flow == []


def test_ungraded_flow():
    old = [R(0, 10, 0, 10, "A")]
    new = [R(0, 10, 0, 10, "A")]
    orig = {None: 9}
    pend = {None: 9}
    outcome = reconcile(old, orig, new, pend)
    validate_flow(outcome, old, orig, new, pend)
    assert outcome.flow[0].old_grade is None
    assert outcome.flow[0].new_grade is None


# ---------- 配平失败 ----------

def test_totals_mismatch():
    outcome = reconcile(
        [R(0, 10, 0, 10, "A")], {"A": 3},
        [R(0, 10, 0, 10, "A")], {"A": 4},
    )
    assert isinstance(outcome, TotalsMismatch)
    assert (outcome.original_total, outcome.pending_total) == (3, 4)


def test_hall_violation_overloaded_neighborhood():
    # 优/良都只能流向"合"，但待核给"合"的容量不足，还塞了一个新版判不出的等级
    old = [R(0, 50, 0, 10, "优"), R(51, 100, 0, 10, "良")]
    new = [R(0, 100, 0, 10, "合")]
    orig = {"优": 6, "良": 6}
    pend = {"合": 10, "不存在的等级": 2}
    pairs = grade_pairs(old, new)
    outcome = reconcile(old, orig, new, pend)
    validate_hall(outcome, orig, pend, pairs)
    assert set(outcome.original_grades) == {"优", "良"}
    assert outcome.reachable_grades == ["合"]
    assert outcome.original_total == 12
    assert outcome.reachable_total == 10


def test_hall_violation_single_grade_split_capacity():
    old = [R(0, 100, 0, 10, "优")]
    new = [R(0, 49, 0, 10, "X"), R(50, 100, 0, 10, "Y")]
    orig = {"优": 5}
    pend = {"X": 2, "Y": 2, "Z": 1}
    pairs = grade_pairs(old, new)
    outcome = reconcile(old, orig, new, pend)
    validate_hall(outcome, orig, pend, pairs)
    assert outcome.original_grades == ["优"]
    assert set(outcome.reachable_grades) == {"X", "Y"}
    assert outcome.original_total == 5
    assert outcome.reachable_total == 4


def test_unknown_original_grade_is_isolated():
    rules = [R(0, 10, 0, 10, "A")]
    orig = {"幽灵等级": 3, "A": 2}
    pend = {"A": 5}
    pairs = grade_pairs(rules, rules)
    outcome = reconcile(rules, orig, rules, pend)
    validate_hall(outcome, orig, pend, pairs)
    assert "幽灵等级" in outcome.original_grades


# ---------- 规模：不逐样品 / 不逐点 ----------

def test_huge_counts_flow_instantly():
    big = 10**15
    old = [R(0, 100, 0, 100, "A"), R(101, 200, 0, 100, "B")]
    new = [R(0, 100, 0, 100, "X"), R(101, 200, 0, 100, "Y")]
    orig = {"A": big, "B": big}
    pend = {"X": big, "Y": big}
    outcome = reconcile(old, orig, new, pend)
    validate_flow(outcome, old, orig, new, pend)


def test_huge_coordinates_not_enumerated():
    big = 10**15
    old = [R(0, big, 0, big, "A")]
    new = [R(0, big // 2 - 1, 0, big, "X"), R(big // 2, big, 0, big, "Y")]
    orig = {"A": 10}
    # X/Y 各 5 可配平
    outcome = reconcile(old, orig, new, {"X": 5, "Y": 5})
    validate_flow(outcome, old, orig, new, {"X": 5, "Y": 5})
    # 容量不足 -> Hall，见证读数坐标可以很大但仍是有限点
    bad = reconcile(old, orig, new, {"X": 3, "Y": 3, None: 4})
    assert isinstance(bad, HallViolation)
    for (go, gn), (t, s) in grade_pairs(old, new).items():
        assert grade_of(old, t, s) == go


# ---------- 随机模糊：对照逐点枚举 + 子集 Hall ----------

def _brute_pairs(old, new, bound=50):
    pairs = set()
    for t in range(bound):
        for s in range(bound):
            pairs.add((grade_of(old, t, s), grade_of(new, t, s)))
    return {(a, b) for a, b in pairs}


def _brute_feasible(orig, pend, pairs):
    """总数相等前提下，枚举原等级全部子集检查 Hall 条件（独立参照）。"""
    if sum(orig.values()) != sum(pend.values()):
        return False
    grades = list(orig.keys())
    n = len(grades)
    for mask in range(1, 1 << n):
        s = {grades[i] for i in range(n) if mask >> i & 1}
        neighborhood = {b for (a, b) in pairs if a in s}
        if sum(orig[g] for g in s) > sum(pend.get(g, 0) for g in neighborhood):
            return False
    return True


def test_fuzz_against_brute_force():
    rng = random.Random(987654321)

    def rand_interval():
        a = rng.randint(0, 30)
        return Interval(a, a + rng.randint(0, 6))

    def rand_table():
        names = ["A", "B", "C", "D"]
        return [
            Rule(rand_interval(), rand_interval(), rng.choice(names))
            for _ in range(rng.randint(0, 6))
        ]

    for trial in range(120):
        old, new = rand_table(), rand_table()

        # 符号化兼容对必须与 [0,50)^2 逐点枚举一致（框外只剩 (None,None)，
        # 而 (49,49) 必为未覆盖点，故该框能取到全部等级对）
        symbolic = set(grade_pairs(old, new).keys())
        brute = _brute_pairs(old, new)
        assert symbolic == brute, (symbolic ^ brute)

        old_grades = {r.grade for r in old} | {None}
        new_grades = {r.grade for r in new} | {None}
        # 偶尔塞入一个两版都判不出的"幽灵等级"
        if trial % 7 == 0:
            old_grades.add("GHOST_OLD")
        if trial % 11 == 0:
            new_grades.add("GHOST_NEW")

        orig = {g: rng.randint(0, 4) for g in old_grades}
        pend = {g: rng.randint(0, 4) for g in new_grades}
        # 随机把总数拉平或故意搞不等
        if trial % 3 == 0:
            pend[next(iter(pend))] += sum(orig.values()) - sum(pend.values())
            if pend[next(iter(pend))] < 0:
                pend = {g: 0 for g in pend}
                pend[next(iter(pend))] = sum(orig.values())

        outcome = reconcile(old, orig, new, pend)
        total_o, total_p = sum(orig.values()), sum(pend.values())

        if total_o != total_p:
            assert isinstance(outcome, TotalsMismatch)
            assert (outcome.original_total, outcome.pending_total) == (
                total_o,
                total_p,
            )
            continue

        feasible = _brute_feasible(orig, pend, brute)
        if feasible:
            validate_flow(outcome, old, orig, new, pend)
        else:
            assert isinstance(outcome, HallViolation)
            validate_hall(outcome, orig, pend, grade_pairs(old, new))
