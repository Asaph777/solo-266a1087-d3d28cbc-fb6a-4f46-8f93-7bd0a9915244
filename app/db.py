"""SQLite 持久化：分级表版本、规则，以及换版事务。

并发约定：
- 换版在 ``BEGIN IMMEDIATE`` 事务内完成"校验版号 → 符号化核对 → 写入新版"，
  因此核对期间分级查询读到的仍是已生效（已提交）的表；
- 所见版号在发布时仍有效才会换表（乐观并发控制）；
- 核对不通过或任何失败都会回滚，继续沿用已生效的表。
"""

from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import dataclass
from typing import List, Optional, Sequence, Tuple, Union

from .reconcile import FlowItem
from .verify import Grade, Interval, Rule, Violation, find_violation

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    current_version INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS tables (
    version INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
CREATE TABLE IF NOT EXISTS rules (
    version INTEGER NOT NULL REFERENCES tables(version),
    ordinal INTEGER NOT NULL,
    t_min INTEGER NOT NULL,
    t_max INTEGER NOT NULL,
    s_min INTEGER NOT NULL,
    s_max INTEGER NOT NULL,
    grade TEXT NOT NULL,
    PRIMARY KEY (version, ordinal)
);
CREATE TABLE IF NOT EXISTS batch_originals (
    batch TEXT PRIMARY KEY,
    revision INTEGER NOT NULL,
    table_version INTEGER NOT NULL,
    counts TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
CREATE TABLE IF NOT EXISTS reconciliations (
    batch TEXT PRIMARY KEY,
    original_revision INTEGER NOT NULL,
    original_table_version INTEGER NOT NULL,
    pending_table_version INTEGER NOT NULL,
    pending_counts TEXT NOT NULL,
    flow TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
"""


class AlreadyRegistered(Exception):
    """首版已存在，不允许重复登记。"""


@dataclass(frozen=True)
class SwapOk:
    version: int


@dataclass(frozen=True)
class SwapStale:
    """发布时所见版号已失效。"""

    current_version: int


@dataclass(frozen=True)
class SwapRejected:
    """核对未通过，新表已退回。"""

    violation: Violation


@dataclass(frozen=True)
class NoTable:
    """尚未登记任何分级表。"""


SwapResult = Union[SwapOk, SwapStale, SwapRejected, NoTable]


def connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=30.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db(db_path: str) -> None:
    parent = os.path.dirname(os.path.abspath(db_path))
    os.makedirs(parent, exist_ok=True)
    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA)
    finally:
        conn.close()


def _row_to_rule(row: sqlite3.Row) -> Rule:
    return Rule(
        thickness=Interval(row["t_min"], row["t_max"]),
        strength=Interval(row["s_min"], row["s_max"]),
        grade=row["grade"],
    )


def fetch_current(conn: sqlite3.Connection) -> Optional[Tuple[int, List[Rule]]]:
    """现行版号及其规则（按判定顺序）。未登记时返回 None。"""
    row = conn.execute("SELECT current_version FROM meta WHERE id = 1").fetchone()
    if row is None:
        return None
    version = row["current_version"]
    rules = [
        _row_to_rule(r)
        for r in conn.execute(
            "SELECT * FROM rules WHERE version = ? ORDER BY ordinal", (version,)
        )
    ]
    return version, rules


def fetch_version(conn: sqlite3.Connection, version: int) -> Optional[List[Rule]]:
    """指定版本的规则；版本不存在时返回 None。"""
    exists = conn.execute(
        "SELECT 1 FROM tables WHERE version = ?", (version,)
    ).fetchone()
    if exists is None:
        return None
    return [
        _row_to_rule(r)
        for r in conn.execute(
            "SELECT * FROM rules WHERE version = ? ORDER BY ordinal", (version,)
        )
    ]


def _insert_table(conn: sqlite3.Connection, version: int, rules: Sequence[Rule]) -> None:
    conn.execute("INSERT INTO tables (version) VALUES (?)", (version,))
    conn.executemany(
        "INSERT INTO rules (version, ordinal, t_min, t_max, s_min, s_max, grade)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            (
                version,
                i,
                r.thickness.lo,
                r.thickness.hi,
                r.strength.lo,
                r.strength.hi,
                r.grade,
            )
            for i, r in enumerate(rules)
        ],
    )


def register_initial(db_path: str, rules: Sequence[Rule]) -> int:
    """首版直接登记，返回版号 1；已存在时抛 AlreadyRegistered。"""
    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            if conn.execute("SELECT 1 FROM meta WHERE id = 1").fetchone():
                raise AlreadyRegistered
            _insert_table(conn, 1, rules)
            conn.execute("INSERT INTO meta (id, current_version) VALUES (1, 1)")
            conn.execute("COMMIT")
            return 1
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def apply_swap(
    db_path: str,
    seen_version: int,
    rules: Sequence[Rule],
    allowed_thickness: Interval,
    allowed_strength: Interval,
) -> SwapResult:
    """换版：版号校验 + 符号化核对 + 发布，同一事务内完成。"""
    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            current = fetch_current(conn)
            if current is None:
                result: SwapResult = NoTable()
            elif seen_version != current[0]:
                result = SwapStale(current_version=current[0])
            else:
                cur_version, old_rules = current
                violation = find_violation(
                    old_rules, rules, allowed_thickness, allowed_strength
                )
                if violation is not None:
                    result = SwapRejected(violation=violation)
                else:
                    _insert_table(conn, cur_version + 1, rules)
                    conn.execute(
                        "UPDATE meta SET current_version = ? WHERE id = 1",
                        (cur_version + 1,),
                    )
                    result = SwapOk(version=cur_version + 1)
            conn.execute("COMMIT")
            return result
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def grade_reading(
    db_path: str, thickness: int, strength: int
) -> Optional[Tuple[int, Optional[str]]]:
    """分级查询：返回 (所用版号, 等级)；等级为 None 表示未分级。

    未登记任何分级表时返回 None。首条命中规则由 ORDER BY ordinal 保证。
    """
    conn = connect(db_path)
    try:
        row = conn.execute("SELECT current_version FROM meta WHERE id = 1").fetchone()
        if row is None:
            return None
        version = row["current_version"]
        hit = conn.execute(
            "SELECT grade FROM rules"
            " WHERE version = ? AND t_min <= ? AND t_max >= ?"
            "   AND s_min <= ? AND s_max >= ?"
            " ORDER BY ordinal LIMIT 1",
            (version, thickness, thickness, strength, strength),
        ).fetchone()
        return version, (hit["grade"] if hit else None)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 批次对账：原汇总（可反复更正，修订号递增）与最近一次成功的对账结果
# ---------------------------------------------------------------------------

# 件数条目：(等级, 件数)，等级 None 表示未分级
CountEntry = Tuple[Grade, int]


@dataclass(frozen=True)
class NoSuchVersion:
    """汇总引用的分级表版号不存在。"""

    version: int


@dataclass(frozen=True)
class RevisionConflict:
    """保存时原汇总修订号已与客户端所见不一致（核对期间被更正）。"""

    current_revision: int


@dataclass(frozen=True)
class ReconciliationRecord:
    """某批号最近一次成功保存的对账结果。"""

    original_revision: int
    original_table_version: int
    pending_table_version: int
    pending_counts: List[CountEntry]
    flow: List[FlowItem]


def _counts_to_json(counts: Sequence[CountEntry]) -> str:
    return json.dumps(
        [{"grade": grade, "count": count} for grade, count in counts],
        ensure_ascii=False,
    )


def _counts_from_json(raw: str) -> List[CountEntry]:
    data = json.loads(raw)
    return [(entry["grade"], int(entry["count"])) for entry in data]


def _flow_to_json(flow: Sequence[FlowItem]) -> str:
    return json.dumps(
        [
            {
                "old_grade": item.old_grade,
                "new_grade": item.new_grade,
                "count": item.count,
                "reading": {
                    "thickness": item.reading[0],
                    "strength": item.reading[1],
                },
            }
            for item in flow
        ],
        ensure_ascii=False,
    )


def _flow_from_json(raw: str) -> List[FlowItem]:
    items: List[FlowItem] = []
    for entry in json.loads(raw):
        reading = entry["reading"]
        items.append(
            FlowItem(
                old_grade=entry.get("old_grade", entry.get("from_grade")),
                new_grade=entry.get("new_grade", entry.get("to_grade")),
                count=int(entry["count"]),
                reading=(int(reading["thickness"]), int(reading["strength"])),
            )
        )
    return items


def version_exists(conn: sqlite3.Connection, version: int) -> bool:
    return (
        conn.execute("SELECT 1 FROM tables WHERE version = ?", (version,)).fetchone()
        is not None
    )


def upsert_original(
    db_path: str,
    batch: str,
    table_version: int,
    counts: Sequence[CountEntry],
) -> Union[int, NoSuchVersion]:
    """按批号登记或更正原汇总，返回（递增后的）当前修订号。

    首次登记为修订号 1；之后每次更正修订号加 1。引用的分级表版号必须存在。
    """
    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            if not version_exists(conn, table_version):
                conn.execute("COMMIT")
                return NoSuchVersion(table_version)
            conn.execute(
                """
                INSERT INTO batch_originals
                    (batch, revision, table_version, counts, updated_at)
                VALUES (?, 1, ?, ?, strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
                ON CONFLICT(batch) DO UPDATE SET
                    revision = revision + 1,
                    table_version = excluded.table_version,
                    counts = excluded.counts,
                    updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                """,
                (batch, table_version, _counts_to_json(counts)),
            )
            row = conn.execute(
                "SELECT revision FROM batch_originals WHERE batch = ?", (batch,)
            ).fetchone()
            conn.execute("COMMIT")
            return int(row["revision"])
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def fetch_original(
    conn: sqlite3.Connection, batch: str
) -> Optional[Tuple[int, int, List[CountEntry]]]:
    """返回 (修订号, 分级表版号, 件数条目)；未登记原汇总时为 None。"""
    row = conn.execute(
        "SELECT revision, table_version, counts FROM batch_originals WHERE batch = ?",
        (batch,),
    ).fetchone()
    if row is None:
        return None
    return (
        int(row["revision"]),
        int(row["table_version"]),
        _counts_from_json(row["counts"]),
    )


def save_reconciliation(
    db_path: str,
    batch: str,
    seen_revision: int,
    original_table_version: int,
    pending_table_version: int,
    pending_counts: Sequence[CountEntry],
    flow: Sequence[FlowItem],
) -> Union[ReconciliationRecord, RevisionConflict, None]:
    """配平后保存待核汇总与流向（整行替换上次结果）。

    在单个 BEGIN IMMEDIATE 事务内复查原汇总修订号：仍等于所见修订号才
    一并写入并返回保存的记录；原汇总不存在返回 None；修订号已变返回
    RevisionConflict。核对本身在事务外进行，期间原汇总可正常更正。
    """
    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT revision FROM batch_originals WHERE batch = ?", (batch,)
            ).fetchone()
            if row is None:
                result: Union[ReconciliationRecord, RevisionConflict, None] = None
            elif int(row["revision"]) != seen_revision:
                result = RevisionConflict(int(row["revision"]))
            else:
                conn.execute(
                    """
                    INSERT INTO reconciliations (
                        batch, original_revision, original_table_version,
                        pending_table_version, pending_counts, flow
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(batch) DO UPDATE SET
                        original_revision = excluded.original_revision,
                        original_table_version = excluded.original_table_version,
                        pending_table_version = excluded.pending_table_version,
                        pending_counts = excluded.pending_counts,
                        flow = excluded.flow,
                        created_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                    """,
                    (
                        batch,
                        seen_revision,
                        original_table_version,
                        pending_table_version,
                        _counts_to_json(pending_counts),
                        _flow_to_json(flow),
                    ),
                )
                result = ReconciliationRecord(
                    original_revision=seen_revision,
                    original_table_version=original_table_version,
                    pending_table_version=pending_table_version,
                    pending_counts=list(pending_counts),
                    flow=list(flow),
                )
            conn.execute("COMMIT")
            return result
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def fetch_reconciliation(
    conn: sqlite3.Connection, batch: str
) -> Optional[ReconciliationRecord]:
    """取该批号最近一次成功的对账结果；从未成功核对保存过则为 None。"""
    row = conn.execute(
        """
        SELECT original_revision, original_table_version,
               pending_table_version, pending_counts, flow
        FROM reconciliations WHERE batch = ?
        """,
        (batch,),
    ).fetchone()
    if row is None:
        return None
    return ReconciliationRecord(
        original_revision=int(row["original_revision"]),
        original_table_version=int(row["original_table_version"]),
        pending_table_version=int(row["pending_table_version"]),
        pending_counts=_counts_from_json(row["pending_counts"]),
        flow=_flow_from_json(row["flow"]),
    )
