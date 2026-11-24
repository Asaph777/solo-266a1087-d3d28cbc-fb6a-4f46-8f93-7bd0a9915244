"""批次对账 API 端到端测试。"""

import threading

import pytest
from fastapi.testclient import TestClient

from app import db as db_mod
from app.main import create_app
from app.verify import grade_of


def rule(t0, t1, s0, s1, g):
    return {
        "thickness": {"min": t0, "max": t1},
        "strength": {"min": s0, "max": s1},
        "grade": g,
    }


# v1：厚度两段；v2：把"优"段拆成 特优/合格
RULES_V1 = [
    rule(0, 100, 0, 5000, "优"),
    rule(101, 200, 0, 5000, "良"),
]
RULES_V2 = [
    rule(0, 50, 0, 5000, "特优"),
    rule(51, 100, 0, 5000, "合格"),
    rule(101, 200, 0, 5000, "良"),
]


@pytest.fixture()
def env(tmp_path):
    db_path = str(tmp_path / "grading.db")
    app = create_app(db_path)
    with TestClient(app) as client:
        client.post("/tables", json={"rules": RULES_V1})
        client.post(
            "/tables/swap",
            json={
                "seen_version": 1,
                "rules": RULES_V2,
                "allowed_thickness": {"min": 0, "max": 200},
                "allowed_strength": {"min": 0, "max": 5000},
            },
        )
        yield client, db_path


def put_original(client, batch="B1", revision_body=None, counts=None, version=1):
    body = {"table_version": version, "counts": counts if counts is not None else [
        {"grade": "优", "count": 10},
        {"grade": "良", "count": 7},
    ]}
    return client.put(f"/batches/{batch}/original", json=body)


def post_pending(client, batch="B1", seen=1, counts=None, version=2, **extra):
    body = {
        "seen_original_revision": seen,
        "table_version": version,
        "counts": counts
        if counts is not None
        else [
            {"grade": "特优", "count": 6},
            {"grade": "合格", "count": 4},
            {"grade": "良", "count": 7},
        ],
    }
    body.update(extra)
    return client.post(f"/batches/{batch}/reconciliation", json=body)


def assert_witnesses_valid(client, flow, old_version, new_version):
    """每条流向的见证读数必须在两版下分别判为 old/new 等级。"""
    from app.verify import Interval, Rule

    def to_domain(v):
        raw = client.get(f"/tables/{v}").json()["rules"]
        return [
            Rule(
                Interval(r["thickness"]["min"], r["thickness"]["max"]),
                Interval(r["strength"]["min"], r["strength"]["max"]),
                r["grade"],
            )
            for r in raw
        ]

    old_rules = to_domain(old_version)
    new_rules = to_domain(new_version)
    for item in flow:
        reading = item["reading"]
        t, s = reading["thickness"], reading["strength"]
        assert grade_of(old_rules, t, s) == item["old_grade"] == item["from_grade"]
        assert grade_of(new_rules, t, s) == item["new_grade"] == item["to_grade"]


# ---------- 原汇总登记 / 更正 ----------

def test_put_original_upsert_returns_200_and_increments(env):
    client, _ = env
    r = put_original(client)
    assert r.status_code == 200
    # 与 {"version": N} 平行的极简登记响应
    assert r.json() == {"revision": 1}

    r = put_original(client, counts=[{"grade": "优", "count": 11}])
    assert r.status_code == 200
    assert r.json() == {"revision": 2}


def test_post_alias_returns_201_and_same_body(env):
    client, _ = env
    r = client.post("/batches/P1/original", json={
        "table_version": 1, "counts": [{"grade": "优", "count": 1}],
    })
    assert r.status_code == 201
    assert r.json() == {"revision": 1}


def test_original_revision_increments_and_get(env):
    client, _ = env
    put_original(client)
    put_original(client, counts=[{"grade": "优", "count": 1}])
    r = client.get("/batches/B1/original")
    assert r.status_code == 200
    body = r.json()
    assert body["revision"] == 2
    assert body["current_original_revision"] == 2
    assert body["table_version"] == 1
    assert body["counts"] == [{"grade": "优", "count": 1}]


def test_get_original_missing_404(env):
    client, _ = env
    r = client.get("/batches/NOPE/original")
    assert r.status_code == 404
    assert r.json()["detail"]["error"] == "no_original"


def test_put_original_unknown_table_version_404(env):
    client, _ = env
    r = put_original(client, version=99)
    assert r.status_code == 404
    assert r.json()["detail"]["error"] == "no_such_version"


def test_put_original_negative_count_422(env):
    client, _ = env
    r = put_original(client, counts=[{"grade": "优", "count": -1}])
    assert r.status_code == 422


def test_duplicate_grade_entries_422(env):
    client, _ = env
    r = put_original(
        client,
        counts=[{"grade": "优", "count": 1}, {"grade": "优", "count": 2}],
    )
    assert r.status_code == 422


def test_dict_form_counts_accepted(env):
    client, _ = env
    r = client.put(
        "/batches/B1/original",
        json={"table_version": 1, "counts": {"优": 3, "良": 2, "未分级": 1}},
    )
    assert r.status_code == 200
    # 回显内容走 GET（PUT 仅返回极简 {"revision": N}）
    r = client.get("/batches/B1/original")
    grades = {c["grade"]: c["count"] for c in r.json()["counts"]}
    assert grades == {"优": 3, "良": 2, None: 1}


# ---------- 提交待核：前置错误 ----------

def test_submit_without_original_404(env):
    client, _ = env
    r = post_pending(client, batch="GHOST")
    assert r.status_code == 404
    assert r.json()["detail"]["error"] == "no_original"


def test_submit_wrong_seen_revision_409(env):
    client, _ = env
    put_original(client)
    r = post_pending(client, seen=7)
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["error"] == "revision_conflict"
    assert detail["current_revision"] == 1


def test_submit_unknown_pending_version_404(env):
    client, _ = env
    put_original(client)
    r = post_pending(client, version=123)
    assert r.status_code == 404
    assert r.json()["detail"]["error"] == "no_such_version"


# ---------- 配平成功 ----------

def test_reconcile_happy_path(env):
    client, _ = env
    put_original(client)
    r = post_pending(client)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["balanced"] is True
    assert body["original_revision"] == 1
    assert body["current_original_revision"] == 1
    assert body["stale"] is False
    flow = body["flow"]
    assert len(flow) >= 2

    # 流向合计满足两份汇总
    row, col = {}, {}
    for item in flow:
        row[item["old_grade"]] = row.get(item["old_grade"], 0) + item["count"]
        col[item["new_grade"]] = col.get(item["new_grade"], 0) + item["count"]
    assert row == {"优": 10, "良": 7}
    assert col == {"特优": 6, "合格": 4, "良": 7}

    # 每条流向附一组在两版确实如此判级的读数
    assert_witnesses_valid(client, flow, 1, 2)


def test_reconcile_with_ungraded(env):
    client, _ = env
    put_original(
        client,
        counts=[
            {"grade": "优", "count": 5},
            {"grade": None, "count": 3},
        ],
    )
    r = post_pending(
        client,
        counts=[
            {"grade": "特优", "count": 2},
            {"grade": "合格", "count": 3},
            {"grade": None, "count": 3},
        ],
    )
    assert r.status_code == 200, r.text
    flow = r.json()["flow"]
    assert_witnesses_valid(client, flow, 1, 2)
    null_flows = [f for f in flow if f["old_grade"] is None]
    assert sum(f["count"] for f in null_flows) == 3


def test_unfilled_grades_count_as_zero(env):
    client, _ = env
    # 两版同版号，只填一个等级，其余不填
    r = client.put(
        "/batches/B2/original",
        json={"table_version": 1, "counts": [{"grade": "优", "count": 4}]},
    )
    assert r.status_code == 200
    r = client.post(
        "/batches/B2/reconciliation",
        json={
            "seen_original_revision": 1,
            "table_version": 1,
            "counts": [{"grade": "优", "count": 4}],
        },
    )
    assert r.status_code == 200, r.text
    flow = r.json()["flow"]
    assert [(f["old_grade"], f["new_grade"], f["count"]) for f in flow] == [
        ("优", "优", 4)
    ]


def test_huge_counts_are_not_expanded(env):
    client, _ = env
    big = 10**15
    put_original(client, counts=[{"grade": "优", "count": big}])
    r = post_pending(
        client,
        counts=[{"grade": "特优", "count": big // 2},
                {"grade": "合格", "count": big - big // 2}],
    )
    assert r.status_code == 200, r.text
    total = sum(f["count"] for f in r.json()["flow"])
    assert total == big


# ---------- 配平失败 ----------

def test_totals_mismatch_reports_both_totals(env):
    client, _ = env
    put_original(client, counts=[{"grade": "优", "count": 10}])
    r = post_pending(client, counts=[{"grade": "特优", "count": 9}])
    assert r.status_code == 422
    detail = r.json()["detail"]
    assert detail["error"] == "totals_mismatch"
    assert detail["original_total"] == 10
    assert detail["pending_total"] == 9


def test_hall_violation_reports_two_grade_sets(env):
    client, _ = env
    # 原：优11（只能流向 特优/合格）；新：特优5 合格3 良3 = 11
    put_original(client, counts=[{"grade": "优", "count": 11}])
    r = post_pending(
        client,
        counts=[
            {"grade": "特优", "count": 5},
            {"grade": "合格", "count": 3},
            {"grade": "良", "count": 3},
        ],
    )
    assert r.status_code == 422
    detail = r.json()["detail"]
    assert detail["error"] == "unbalanced"
    assert detail["original_grades"] == ["优"]
    assert detail["original_total"] == 11
    assert set(detail["reachable_grades"]) == {"特优", "合格"}
    assert detail["reachable_total"] == 8
    assert detail["original_total"] > detail["reachable_total"]


# ---------- 查回 / 待复核 / 保留上次结果 ----------

def test_get_saved_result_and_stale_flag(env):
    client, _ = env
    put_original(client)
    assert post_pending(client).status_code == 200

    r = client.get("/batches/B1/reconciliation")
    assert r.status_code == 200
    body = r.json()
    assert body["stale"] is False
    assert body["needs_review"] is False
    assert len(body["flow"]) >= 2
    assert body["pending_table_version"] == 2

    # 更正原汇总后，修订号不同 -> 待复核
    put_original(client, counts=[{"grade": "优", "count": 10},
                                  {"grade": "良", "count": 7},
                                  {"grade": None, "count": 1}])
    r = client.get("/batches/B1/reconciliation")
    body = r.json()
    assert body["stale"] is True
    assert body["needs_review"] is True
    assert body["review_required"] is True
    assert body["original_revision"] == 1
    assert body["current_original_revision"] == 2


def test_get_missing_reconciliation_404(env):
    client, _ = env
    put_original(client)
    r = client.get("/batches/B1/reconciliation")
    assert r.status_code == 404
    assert r.json()["detail"]["error"] == "no_reconciliation"


def test_failed_verification_keeps_last_result(env):
    client, _ = env
    put_original(client)
    assert post_pending(client).status_code == 200

    # 用当前修订号提交一份配不平的汇总 -> 422
    r = post_pending(client, seen=1, counts=[{"grade": "特优", "count": 99}])
    assert r.status_code == 422

    # 上次成功结果原样保留
    body = client.get("/batches/B1/reconciliation").json()
    assert body["original_revision"] == 1
    row = {}
    for item in body["flow"]:
        row[item["old_grade"]] = row.get(item["old_grade"], 0) + item["count"]
    assert row == {"优": 10, "良": 7}


def test_stale_conflict_does_not_overwrite_last_result(env):
    client, _ = env
    put_original(client)
    assert post_pending(client).status_code == 200
    put_original(client, counts=[{"grade": "优", "count": 1}])  # -> rev 2

    # 拿旧修订号提交（即使内容配平）-> 409，旧结果保留
    r = post_pending(client, seen=1, counts=[{"grade": "优", "count": 17}])
    assert r.status_code == 409
    assert r.json()["detail"]["error"] == "revision_conflict"
    body = client.get("/batches/B1/reconciliation").json()
    assert body["original_revision"] == 1


def test_resubmit_after_correction_saves_new_revision(env):
    client, _ = env
    put_original(client, counts=[{"grade": "优", "count": 4}])
    assert post_pending(
        client, seen=1, version=1, counts=[{"grade": "优", "count": 4}]
    ).status_code == 200

    put_original(client, counts=[{"grade": "优", "count": 5}])  # rev 2
    r = post_pending(
        client, seen=2, version=1, counts=[{"grade": "优", "count": 5}]
    )
    assert r.status_code == 200
    assert r.json()["original_revision"] == 2
    body = client.get("/batches/B1/reconciliation").json()
    assert body["original_revision"] == 2 and body["stale"] is False


# ---------- 路径/命名兼容别名 ----------

def test_path_aliases(env):
    client, _ = env
    r = client.post("/batches/B9/original-summary", json={
        "table_version": 1, "counts": [{"grade": "优", "count": 2}],
    })
    assert r.status_code in (200, 201)
    r = client.post("/batches/B9/reconcile", json={
        "seen_revision": 1,
        "table_version": 1,
        "counts": [{"grade": "优", "count": 2}],
    })
    assert r.status_code == 200, r.text
    assert client.get("/batches/B9/result").status_code == 200
    assert client.get("/reconciliation/B9").status_code == 200


def test_top_level_reconciliations_route(env):
    client, _ = env
    put_original(client, batch="B7", counts=[{"grade": "优", "count": 2}])
    r = client.post("/reconciliations", json={
        "batch_id": "B7",
        "seen_revision": 1,
        "version": 1,
        "grades": [{"grade": "优", "count": 2}],
    })
    assert r.status_code == 200, r.text
    assert r.json()["batch_id"] == "B7"


def test_missing_seen_revision_is_422(env):
    client, _ = env
    put_original(client)
    r = client.post("/batches/B1/reconciliation", json={
        "table_version": 1,
        "counts": [{"grade": "优", "count": 1}],
    })
    assert r.status_code == 422


def test_request_field_aliases(env):
    client, _ = env
    # 空字符串等级 == 未分级；旁置 ungraded 件数；pending_* 字段命名
    r = client.put("/batch/B5/original", json={
        "original_table_version": 1,
        "original_counts": {"优": 2},
        "ungraded_count": 3,
    })
    assert r.status_code in (200, 201), r.text
    got = client.get("/batches/B5/original").json()
    grades = {c["grade"]: c["count"] for c in got["counts"]}
    assert grades == {"优": 2, None: 3}

    r = client.post("/batches/B5/reconcile", json={
        "original_revision": 1,
        "pending_table_version": 1,
        "pending_counts": [["优", 2], [None, 3]],
    })
    assert r.status_code == 200, r.text
    assert sum(f["count"] for f in r.json()["flow"]) == 5


def test_side_ungraded_field_does_not_duplicate(env):
    client, _ = env
    r = client.put("/batches/B6/original", json={
        "table_version": 1,
        "counts": [{"grade": "", "count": 4}],
        "ungraded": 99,  # 已显式给了空等级条目，旁置字段不再追加
    })
    assert r.status_code in (200, 201), r.text
    body = client.get("/batches/B6/original").json()
    assert body["counts"] == [{"grade": None, "count": 4}]


# ---------- 持久化层 CAS：核对期间被更正，保存时拒绝 ----------

def test_save_cas_rejects_changed_revision(tmp_path):
    from app.verify import Interval, Rule

    path = str(tmp_path / "cas.db")
    db_mod.init_db(path)
    db_mod.register_initial(
        path, [Rule(Interval(0, 10), Interval(0, 10), "优")]
    )
    db_mod.upsert_original(path, "B", 1, [("优", 3)])
    # 核对期间原汇总被更正 -> 修订号 2
    db_mod.upsert_original(path, "B", 1, [("优", 4)])
    result = db_mod.save_reconciliation(
        path,
        batch="B",
        seen_revision=1,  # 核对开始时所见
        original_table_version=1,
        pending_table_version=1,
        pending_counts=[("优", 3)],
        flow=[],
    )
    assert isinstance(result, db_mod.RevisionConflict)
    assert result.current_revision == 2


# ---------- 真并发：核对（慢速）期间更正原汇总不被阻塞，提交时 409 ----------

def test_correction_allowed_during_verification(tmp_path, monkeypatch):
    import app.main as main_mod
    from app.reconcile import reconcile as real_reconcile

    path = str(tmp_path / "conc.db")
    db_mod.init_db(path)
    app = create_app(path)

    with TestClient(app) as setup:
        setup.post("/tables", json={"rules": RULES_V1})
        setup.put("/batches/C/original", json={
            "table_version": 1,
            "counts": [{"grade": "优", "count": 5}],
        })

    entered = threading.Event()
    release = threading.Event()

    def slow_reconcile(*args, **kwargs):
        entered.set()
        assert release.wait(timeout=5)
        return real_reconcile(*args, **kwargs)

    monkeypatch.setattr(main_mod, "reconcile", slow_reconcile)

    post_result = {}

    def submit():
        with TestClient(app) as worker:
            post_result["r"] = worker.post(
                "/batches/C/reconciliation",
                json={
                    "seen_original_revision": 1,
                    "table_version": 1,
                    "counts": [{"grade": "优", "count": 5}],
                },
            )

    worker_thread = threading.Thread(target=submit)
    worker_thread.start()
    try:
        assert entered.wait(timeout=5), "核对未开始"
        # 核对进行中：更正必须能立即完成（核对未持有写事务）
        with TestClient(app) as editor:
            r = editor.put("/batches/C/original", json={
                "table_version": 1,
                "counts": [{"grade": "优", "count": 6}],
            })
            assert r.status_code in (200, 201)
            assert r.json()["revision"] == 2
    finally:
        release.set()
    worker_thread.join(timeout=10)
    assert not worker_thread.is_alive()

    r = post_result["r"]
    assert r.status_code == 409
    assert r.json()["detail"]["error"] == "revision_conflict"

    # 没有写入基于旧修订号的结果
    with TestClient(app) as checker:
        assert checker.get("/batches/C/reconciliation").status_code == 404
        cur = checker.get("/batches/C/original").json()["revision"]
        assert cur == 2


# ---------- API 级随机场景：不得 5xx，响应结构必须自洽 ----------

def test_random_api_scenarios_never_5xx(tmp_path):
    import random

    path = str(tmp_path / "fuzz.db")
    app = create_app(path)
    rng = random.Random(424242)

    def rand_rule(g):
        a = rng.randint(0, 20)
        b = rng.randint(0, 20)
        return rule(a, a + rng.randint(0, 5), b, b + rng.randint(0, 5), g)

    with TestClient(app) as client:
        old_rules = [rand_rule(f"G{rng.randint(0,2)}") for _ in range(rng.randint(1, 5))]
        assert client.post("/tables", json={"rules": old_rules}).status_code == 201

        for i in range(30):
            batch = f"F{i}"
            orig = [
                {"grade": g, "count": rng.randint(0, 6)}
                for g in ["G0", "G1", "G2", None]
            ]
            r = client.put(f"/batches/{batch}/original", json={
                "table_version": 1, "counts": orig,
            })
            assert r.status_code == 200, r.text
            rev = r.json()["revision"]

            pend = [
                {"grade": g, "count": rng.randint(0, 6)}
                for g in ["G0", "G1", "G2", "GHOST", None]
            ]
            r = client.post(f"/batches/{batch}/reconciliation", json={
                "seen_original_revision": rev,
                "table_version": 1,
                "counts": pend,
            })
            assert r.status_code in (200, 422), r.text
            if r.status_code == 200:
                body = r.json()
                assert body["balanced"] is True
                assert_witnesses_valid(client, body["flow"], 1, 1)
                # 查回必须一致且未过期
                got = client.get(f"/batches/{batch}/reconciliation").json()
                assert got["stale"] is False
                assert len(got["flow"]) == len(body["flow"])
            else:
                code = r.json()["detail"]["error"]
                assert code in ("totals_mismatch", "unbalanced")
                # 失败后查回应为 404（该批号第一次就没成功过）
                assert client.get(
                    f"/batches/{batch}/reconciliation"
                ).status_code == 404
