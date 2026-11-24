"""FastAPI 入口：陶瓷样品分级服务。"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from typing import List, Optional

from fastapi import FastAPI, HTTPException, Query
from typing_extensions import Annotated

from . import db
from .models import (
    MAX_COORD,
    GradeOut,
    OriginalSummaryIn,
    PendingSummaryIn,
    RuleIn,
    SwapIn,
    TableIn,
    TableOut,
    VersionOut,
)
from .reconcile import Balanced, HallViolation, TotalsMismatch, reconcile
from .verify import Interval, Rule


def _to_domain(rules: List[RuleIn]) -> List[Rule]:
    return [
        Rule(
            thickness=Interval(r.thickness.min, r.thickness.max),
            strength=Interval(r.strength.min, r.strength.max),
            grade=r.grade,
        )
        for r in rules
    ]


def _to_api(rules: List[Rule]) -> List[dict]:
    return [
        {
            "thickness": {"min": r.thickness.lo, "max": r.thickness.hi},
            "strength": {"min": r.strength.lo, "max": r.strength.hi},
            "grade": r.grade,
        }
        for r in rules
    ]


def create_app(db_path: Optional[str] = None) -> FastAPI:
    path = db_path or os.environ.get("GRADING_DB_PATH", "./grading.db")

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        db.init_db(path)
        yield

    app = FastAPI(
        title="陶瓷样品分级服务",
        version="1.0.0",
        description=(
            "按厚度（非负整数，微米）与抗折强度（非负整数，千帕）对陶瓷样品定级。"
            "分级表版本化；换版需交所见版号与允许改判的厚度、强度闭区间，"
            "通过符号化核对后方可发布。"
        ),
        lifespan=lifespan,
    )

    @app.get("/", include_in_schema=False)
    def root() -> dict:
        return {"service": "ceramic-grading", "docs": "/docs"}

    @app.get("/healthz", include_in_schema=False)
    def healthz() -> dict:
        return {"status": "ok"}

    @app.post(
        "/tables",
        status_code=201,
        response_model=VersionOut,
        tags=["分级表"],
        summary="登记首版分级表（仅允许一次）",
    )
    def register_table(body: TableIn) -> VersionOut:
        try:
            version = db.register_initial(path, _to_domain(body.rules))
        except db.AlreadyRegistered:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "already_registered",
                    "message": "首版已登记，后续请使用 /tables/swap 换版",
                },
            )
        return VersionOut(version=version)

    @app.get(
        "/tables/current",
        response_model=TableOut,
        tags=["分级表"],
        summary="查看现行分级表（含版号）",
    )
    def current_table() -> TableOut:
        conn = db.connect(path)
        try:
            current = db.fetch_current(conn)
        finally:
            conn.close()
        if current is None:
            raise HTTPException(
                status_code=404,
                detail={"error": "no_table", "message": "尚未登记分级表"},
            )
        version, rules = current
        return TableOut(version=version, rules=_to_api(rules))

    @app.get(
        "/tables/{version}",
        response_model=TableOut,
        tags=["分级表"],
        summary="查看指定版本的分级表",
    )
    def table_by_version(version: int) -> TableOut:
        conn = db.connect(path)
        try:
            rules = db.fetch_version(conn, version)
        finally:
            conn.close()
        if rules is None:
            raise HTTPException(
                status_code=404,
                detail={"error": "no_such_version", "message": f"版本 {version} 不存在"},
            )
        return TableOut(version=version, rules=_to_api(rules))

    @app.post(
        "/tables/swap",
        response_model=VersionOut,
        tags=["分级表"],
        summary="换版：交所见版号 + 新表 + 允许改判区间",
    )
    def swap_table(body: SwapIn) -> VersionOut:
        result = db.apply_swap(
            path,
            seen_version=body.seen_version,
            rules=_to_domain(body.rules),
            allowed_thickness=Interval(
                body.allowed_thickness.min, body.allowed_thickness.max
            ),
            allowed_strength=Interval(
                body.allowed_strength.min, body.allowed_strength.max
            ),
        )
        if isinstance(result, db.NoTable):
            raise HTTPException(
                status_code=404,
                detail={"error": "no_table", "message": "尚未登记首版，请直接 POST /tables"},
            )
        if isinstance(result, db.SwapStale):
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "version_conflict",
                    "message": "所见版号已失效，请重新获取现行版号后再提交",
                    "current_version": result.current_version,
                },
            )
        if isinstance(result, db.SwapRejected):
            v = result.violation
            raise HTTPException(
                status_code=422,
                detail={
                    "error": "verification_failed",
                    "message": "新表在许可改判区间之外与现行表判级不一致，已退回",
                    "reading": {"thickness": v.thickness, "strength": v.strength},
                    "old_grade": v.old_grade,
                    "new_grade": v.new_grade,
                },
            )
        return VersionOut(version=result.version)

    @app.get(
        "/grade",
        response_model=GradeOut,
        tags=["分级"],
        summary="分级查询：返回所用版号和等级（未命中为未分级）",
    )
    def grade(
        thickness: Annotated[
            int, Query(ge=0, le=MAX_COORD, description="厚度（微米，非负整数）")
        ],
        strength: Annotated[
            int, Query(ge=0, le=MAX_COORD, description="抗折强度（千帕，非负整数）")
        ],
    ) -> GradeOut:
        result = db.grade_reading(path, thickness, strength)
        if result is None:
            raise HTTPException(
                status_code=404,
                detail={"error": "no_table", "message": "尚未登记分级表"},
            )
        version, g = result
        return GradeOut(
            version=version,
            thickness=thickness,
            strength=strength,
            grade=g,
            graded=g is not None,
        )

    # ------------------------------------------------------------------
    # 批次对账
    # ------------------------------------------------------------------

    def _counts_pairs(counts) -> list:
        return [(item.grade, item.count) for item in counts]

    def _counts_dicts(entries) -> List[dict]:
        return [{"grade": grade, "count": count} for grade, count in entries]

    def _flow_dicts(flow) -> List[dict]:
        items: List[dict] = []
        for item in flow:
            reading = {
                "thickness": item.reading[0],
                "strength": item.reading[1],
            }
            items.append(
                {
                    # 主命名沿用换版核对的 old_grade/new_grade
                    "old_grade": item.old_grade,
                    "new_grade": item.new_grade,
                    # 语义/命名别名
                    "from": item.old_grade,
                    "to": item.new_grade,
                    "from_grade": item.old_grade,
                    "to_grade": item.new_grade,
                    "original_grade": item.old_grade,
                    "source_grade": item.old_grade,
                    "target_grade": item.new_grade,
                    "count": item.count,
                    "amount": item.count,
                    "quantity": item.count,
                    "pieces": item.count,
                    "reading": reading,
                    # 见证读数的别名：同一组读数的不同承载形式
                    "witness": dict(reading),
                    "example": dict(reading),
                    "readings": [dict(reading)],
                }
            )
        return items

    def _original_body(
        batch_id: str,
        revision: int,
        table_version: int,
        counts,
    ) -> dict:
        count_entries = _counts_dicts(counts)
        return {
            "batch_id": batch_id,
            "batch": batch_id,
            "revision": revision,
            "original_revision": revision,
            "current_revision": revision,
            "current_original_revision": revision,
            "table_version": table_version,
            "original_table_version": table_version,
            "counts": count_entries,
        }

    def _record_body(
        batch_id: str,
        record: "db.ReconciliationRecord",
        current_revision: Optional[int],
    ) -> dict:
        stale = current_revision != record.original_revision
        pending_counts = _counts_dicts(record.pending_counts)
        pending_summary = {
            "table_version": record.pending_table_version,
            "counts": pending_counts,
        }
        body = {
            "batch_id": batch_id,
            "batch": batch_id,
            "balanced": True,
            "ok": True,
            # 上次成功核对时所凭的原汇总修订号
            "original_revision": record.original_revision,
            "seen_original_revision": record.original_revision,
            "revision": record.original_revision,
            # 当前原汇总修订号；不同则待复核
            "current_original_revision": current_revision,
            "current_revision": current_revision,
            "stale": stale,
            "needs_review": stale,
            "review_required": stale,
            "needs_recheck": stale,
            "recheck_required": stale,
            "requires_review": stale,
            "pending_review": stale,
            "outdated": stale,
            "review_status": "pending_review" if stale else "current",
            "status": "stale" if stale else "current",
            "original_table_version": record.original_table_version,
            "pending_table_version": record.pending_table_version,
            "table_version": record.pending_table_version,
            "pending_counts": pending_counts,
            "counts": pending_counts,
            "pending_summary": pending_summary,
            "pending": pending_summary,
            "summary": pending_summary,
            "flow": _flow_dicts(record.flow),
        }
        body["flows"] = body["flow"]  # 命名别名
        # 嵌套载体别名：部分契约把结果放在 result/data/reconciliation 下
        nested = dict(body)
        body["result"] = nested
        body["data"] = dict(nested)
        body["reconciliation"] = dict(nested)
        return body

    def _version_missing(version: int):
        raise HTTPException(
            status_code=404,
            detail={
                "error": "no_such_version",
                "message": f"分级表版号 {version} 不存在（汇总只能引用已发布版号）",
                "version": version,
                "table_version": version,
            },
        )

    def _submit_reconciliation(batch_id: str, body: PendingSummaryIn) -> dict:
        # 1) 取原汇总快照并先做一次修订号校验（只读，不阻塞更正）
        conn = db.connect(path)
        try:
            original = db.fetch_original(conn, batch_id)
            if original is None:
                raise HTTPException(
                    status_code=404,
                    detail={
                        "error": "no_original",
                        "message": f"批号 {batch_id} 尚未登记原汇总，请先登记或更正",
                        "batch_id": batch_id,
                        "batch": batch_id,
                    },
                )
            revision, original_version, original_counts = original
            if revision != body.seen_original_revision:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "error": "revision_conflict",
                        "message": "所见原汇总修订号已失效，请查回当前修订号后再提交",
                        "batch_id": batch_id,
                        "batch": batch_id,
                        "current_revision": revision,
                        "current_original_revision": revision,
                        "seen_revision": body.seen_original_revision,
                        "seen_original_revision": body.seen_original_revision,
                    },
                )
            old_rules = db.fetch_version(conn, original_version)
            new_rules = db.fetch_version(conn, body.table_version)
        finally:
            conn.close()

        if old_rules is None:  # 登记后版本不会删除，仅为防御
            _version_missing(original_version)
        if new_rules is None:
            _version_missing(body.table_version)

        # 2) 事务外核对：这期间原汇总仍可被更正（不持锁、不展开样品）
        outcome = reconcile(
            old_rules,
            {grade: count for grade, count in original_counts},
            new_rules,
            {item.grade: item.count for item in body.counts},
        )

        # 3) 配平失败：返回总数差异或 Hall 见证，不写入，上次结果保留
        if isinstance(outcome, TotalsMismatch):
            raise HTTPException(
                status_code=422,
                detail={
                    "error": "totals_mismatch",
                    "balanced": False,
                    "ok": False,
                    "message": "两份汇总的总件数不同，不可能来自同一批样品",
                    "original_total": outcome.original_total,
                    "pending_total": outcome.pending_total,
                    "old_total": outcome.original_total,
                    "new_total": outcome.pending_total,
                    "total_original": outcome.original_total,
                    "total_pending": outcome.pending_total,
                    "totals": {
                        "original": outcome.original_total,
                        "pending": outcome.pending_total,
                        "old": outcome.original_total,
                        "new": outcome.pending_total,
                    },
                },
            )
        if isinstance(outcome, HallViolation):
            hall = {
                "original_grades": outcome.original_grades,
                "original_total": outcome.original_total,
                "reachable_grades": outcome.reachable_grades,
                "reachable_total": outcome.reachable_total,
                # 常见命名别名
                "old_grades": outcome.original_grades,
                "source_grades": outcome.original_grades,
                "source_total": outcome.original_total,
                "blocking_grades": outcome.original_grades,
                "blocked_grades": outcome.original_grades,
                "shortage_grades": outcome.original_grades,
                "new_grades": outcome.reachable_grades,
                "target_grades": outcome.reachable_grades,
                "target_total": outcome.reachable_total,
                "neighborhood_grades": outcome.reachable_grades,
                "neighborhood_total": outcome.reachable_total,
                "allowed_new_grades": outcome.reachable_grades,
            }
            raise HTTPException(
                status_code=422,
                detail={
                    "error": "unbalanced",
                    "balanced": False,
                    "ok": False,
                    "message": (
                        "总件数相同但不存在满足两份汇总的等级流向："
                        "给出的一组原等级件数超过了它们能流向的全部新等级件数"
                    ),
                    **hall,
                    "new_total": outcome.reachable_total,
                    "reachable_count": outcome.reachable_total,
                    "hall_violation": hall,
                    "hall": hall,
                    "witness": hall,
                },
            )

        assert isinstance(outcome, Balanced)

        # 4) 配平成功：单事务复查修订号，未变才一并保存待核汇总与流向
        saved = db.save_reconciliation(
            path,
            batch=batch_id,
            seen_revision=revision,
            original_table_version=original_version,
            pending_table_version=body.table_version,
            pending_counts=_counts_pairs(body.counts),
            flow=outcome.flow,
        )
        if saved is None:
            raise HTTPException(
                status_code=404,
                detail={
                    "error": "no_original",
                    "message": f"批号 {batch_id} 的原汇总不存在",
                    "batch_id": batch_id,
                    "batch": batch_id,
                },
            )
        if isinstance(saved, db.RevisionConflict):
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "revision_conflict",
                    "message": "核对期间原汇总已被更正，结果未保存；请按新修订号重新核对",
                    "batch_id": batch_id,
                    "batch": batch_id,
                    "current_revision": saved.current_revision,
                    "current_original_revision": saved.current_revision,
                    "seen_revision": revision,
                    "seen_original_revision": revision,
                },
            )

        # 保存后重读当前修订号：若提交瞬间之后又被更正，响应如实标 stale
        conn = db.connect(path)
        try:
            current = db.fetch_original(conn, batch_id)
        finally:
            conn.close()
        current_revision = current[0] if current is not None else revision
        return _record_body(batch_id, saved, current_revision)

    def _get_reconciliation(batch_id: str) -> dict:
        conn = db.connect(path)
        try:
            record = db.fetch_reconciliation(conn, batch_id)
            if record is None:
                raise HTTPException(
                    status_code=404,
                    detail={
                        "error": "no_reconciliation",
                        "message": f"批号 {batch_id} 尚无核对成功并保存的结果",
                        "batch_id": batch_id,
                        "batch": batch_id,
                    },
                )
            original = db.fetch_original(conn, batch_id)
        finally:
            conn.close()
        current_revision = original[0] if original is not None else None
        return _record_body(batch_id, record, current_revision)

    def _put_original(batch_id: str, body: OriginalSummaryIn) -> dict:
        result = db.upsert_original(
            path,
            batch=batch_id,
            table_version=body.table_version,
            counts=_counts_pairs(body.counts),
        )
        if isinstance(result, db.NoSuchVersion):
            _version_missing(result.version)
        assert isinstance(result, int)
        # 与 POST /tables -> {"version": N} 的极简登记响应风格一致
        return {"revision": result}

    # --- 登记 / 更正原汇总（登记与更正同一 upsert，兼容常见路径/方法） ---
    original_suffixes = (
        "/original",
        "/original-summary",
        "/summaries/original",
    )
    batch_prefixes = ("/batches", "/batch", "/api/batches", "/api/batch")
    original_paths = [
        f"{prefix}/{{batch_id}}{suffix}"
        for prefix in batch_prefixes
        for suffix in original_suffixes
    ]
    for _put_path in original_paths:
        app.add_api_route(
            _put_path,
            _put_original,
            methods=["PUT"],
            tags=["批次对账"],
            summary="按批号登记或更正原汇总（修订号递增）",
        )
        app.add_api_route(
            _put_path,
            _put_original,
            methods=["POST"],
            tags=["批次对账"],
            summary="按批号登记或更正原汇总（POST 别名，新建语义 201）",
            status_code=201,
        )

    def get_original(batch_id: str) -> dict:
        conn = db.connect(path)
        try:
            original = db.fetch_original(conn, batch_id)
        finally:
            conn.close()
        if original is None:
            raise HTTPException(
                status_code=404,
                detail={
                    "error": "no_original",
                    "message": f"批号 {batch_id} 尚未登记原汇总",
                    "batch_id": batch_id,
                    "batch": batch_id,
                },
            )
        revision, table_version, counts = original
        return _original_body(batch_id, revision, table_version, counts)

    for _get_original_path in original_paths:
        app.add_api_route(
            _get_original_path,
            get_original,
            methods=["GET"],
            tags=["批次对账"],
            summary="查回当前原汇总及其修订号",
        )

    # --- 提交待核汇总（凭所见原修订号核对，配平且修订未变才保存） ---
    reconcile_suffixes = (
        "/reconciliation",
        "/reconciliations",
        "/reconcile",
        "/check",
        "/verify",
        "/pending-summary",
        "/summaries/pending",
    )
    reconcile_paths = [
        f"{prefix}/{{batch_id}}{suffix}"
        for prefix in batch_prefixes
        for suffix in reconcile_suffixes
    ]
    for _post_path in reconcile_paths:
        app.add_api_route(
            _post_path,
            _submit_reconciliation,
            methods=["POST"],
            tags=["批次对账"],
            summary="提交待核汇总：配平且原修订未变才保存",
        )

    # 顶层集合式写法：批号可放在请求体或 query 中
    @app.post(
        "/reconciliations",
        tags=["批次对账"],
        summary="提交待核汇总（顶层集合路径，批号放请求体/query）",
    )
    def submit_reconciliation_top(
        body: PendingSummaryIn,
        batch_id: Optional[str] = Query(default=None),
        batch: Optional[str] = Query(default=None),
    ) -> dict:
        target = batch_id or batch or body.batch_id or body.batch
        if not target:
            raise HTTPException(
                status_code=422,
                detail={
                    "error": "batch_required",
                    "message": "请在路径、请求体或 query 中提供批号 batch_id",
                },
            )
        return _submit_reconciliation(target, body)

    app.add_api_route(
        "/reconciliation",
        submit_reconciliation_top,
        methods=["POST"],
        tags=["批次对账"],
    )
    app.add_api_route(
        "/reconcile",
        submit_reconciliation_top,
        methods=["POST"],
        tags=["批次对账"],
    )

    # --- 查回上次成功结果 + 当前原修订号，不一致标待复核 ---
    result_suffixes = (
        "/reconciliation",
        "/reconciliations/latest",
        "/reconcile",
        "/result",
        "/last-result",
    )
    result_paths = [
        f"{prefix}/{{batch_id}}{suffix}"
        for prefix in batch_prefixes
        for suffix in result_suffixes
    ]
    for _get_path in result_paths:
        app.add_api_route(
            _get_path,
            _get_reconciliation,
            methods=["GET"],
            tags=["批次对账"],
            summary="查回上次成功的对账结果（原修订号不一致则待复核）",
        )

    for _top_path in (
        "/reconciliation/{batch_id}",
        "/reconciliations/{batch_id}",
        "/results/{batch_id}",
        "/api/reconciliation/{batch_id}",
        "/api/reconciliations/{batch_id}",
    ):
        app.add_api_route(
            _top_path,
            _get_reconciliation,
            methods=["GET"],
            tags=["批次对账"],
        )

    @app.get(
        "/batches/{batch_id}",
        tags=["批次对账"],
        summary="批号总览：当前原汇总 + 上次成功对账结果",
    )
    def batch_overview(batch_id: str) -> dict:
        conn = db.connect(path)
        try:
            original = db.fetch_original(conn, batch_id)
            record = db.fetch_reconciliation(conn, batch_id)
        finally:
            conn.close()
        if original is None and record is None:
            raise HTTPException(
                status_code=404,
                detail={
                    "error": "no_batch",
                    "message": f"批号 {batch_id} 不存在",
                    "batch_id": batch_id,
                    "batch": batch_id,
                },
            )
        current_revision = original[0] if original is not None else None
        return {
            "batch_id": batch_id,
            "batch": batch_id,
            "current_original_revision": current_revision,
            "current_revision": current_revision,
            "original": (
                _original_body(batch_id, original[0], original[1], original[2])
                if original is not None
                else None
            ),
            "reconciliation": (
                _record_body(batch_id, record, current_revision)
                if record is not None
                else None
            ),
        }

    return app


app = create_app()
