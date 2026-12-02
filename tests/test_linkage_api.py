"""联动核查 API 流程测试（FastAPI TestClient）。

覆盖任务要求的端到端语义：
- 各机完工后才能核查（前置闸门，列出缺单/未完工机号）；
- 12 台环形接缝场景：实测档位上报 → 核查号 LC-xxxx → 强制同批组=12、
  最少同步 12 台、主控 12 胜任 / 备用 6 不胜任；按号（字符串/数字 id）查验；
- 旧号失效矩阵：新增机位、新增接缝、更正生效、全场重置 → 409 LINKAGE_CHECK_STALE；
  被退回的更正不影响旧号；公差改回原值仍使旧号失效；
- 内联实测读数与 capacity_overrides、未知控台 422。

运行：pytest tests/test_linkage_api.py -v
"""

from __future__ import annotations

import os
import tempfile
import time
from pathlib import Path

import pytest

_TMP = tempfile.mkdtemp(prefix="dome-linkage-pytest-")
os.environ["DOME_DB_PATH"] = str(Path(_TMP) / "linkage-test.db")
os.environ["DOME_ENABLE_RESET"] = "true"
os.environ["DOME_SEED_DEMO"] = "false"
os.environ["DOME_SEED_LINKAGE_DEMO"] = "false"

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        c.post("/api/admin/reset", json={"confirm": True})
        yield c


def _wait_correction(client: TestClient, cid: int, timeout: float = 20.0) -> dict:
    deadline = time.time() + timeout
    corr = {}
    while time.time() < deadline:
        corr = client.get(f"/api/corrections/{cid}").json()["correction"]
        if corr["status"] in {"applied", "failed", "rejected"}:
            return corr
        time.sleep(0.05)
    raise AssertionError(f"correction {cid} did not finish: {corr}")


def build_ring12(client: TestClient, measured: int = 30, target: int = 50) -> None:
    """通过真实 API 搭建 12 机环形场景：领单固定 50 → 全部完工 → 实测 30。"""
    r = client.post("/api/admin/reset", json={"confirm": True})
    assert r.status_code == 200, r.text
    projectors = [{"machine_no": i, "lo": 0, "hi": 100} for i in range(1, 13)]
    r = client.post("/api/projectors/bulk", json={"projectors": projectors})
    assert r.status_code == 201, r.text
    seams = [
        {"a": i, "b": i + 1 if i < 12 else 1, "dmin": -10, "dmax": 10}
        for i in range(1, 13)
    ]
    r = client.post("/api/seams/bulk", json={"seams": seams})
    assert r.status_code == 201, r.text
    for i in range(1, 13):
        r = client.post("/api/orders/dispatch", json={"machine_no": i, "current_level": target})
        assert r.status_code in (200, 201), r.text
        assert r.json()["order"]["dispatch_gear"] == target, r.text
        r = client.post("/api/orders/complete", json={"machine_no": i})
        assert r.status_code == 200 and r.json()["order"]["status"] == "completed", r.text
    r = client.post("/api/measurements/bulk", json={
        "readings": [{"machine_no": i, "level": measured} for i in range(1, 13)]
    })
    assert r.status_code == 201, r.text


def build_two_machine_venue(client: TestClient) -> list[dict]:
    """2 机 1 缝、工单均 50 且完工的小场景，返回接缝列表。"""
    client.post("/api/admin/reset", json={"confirm": True})
    r = client.post("/api/projectors/bulk", json={"projectors": [
        {"machine_no": 1, "lo": 0, "hi": 100},
        {"machine_no": 2, "lo": 0, "hi": 100},
    ]})
    assert r.status_code == 201, r.text
    r = client.post("/api/seams", json={"a": 1, "b": 2, "dmin": -10, "dmax": 10})
    assert r.status_code == 201, r.text
    for m in (1, 2):
        r = client.post("/api/orders/dispatch", json={"machine_no": m, "current_level": 50})
        assert r.status_code in (200, 201) and r.json()["order"]["dispatch_gear"] == 50, r.text
        client.post("/api/orders/complete", json={"machine_no": m})
    return client.get("/api/seams").json()["seams"]


class TestCatalogAndDocs:
    def test_consoles_catalog_and_openapi_paths(self, client: TestClient):
        r = client.get("/api/consoles")
        assert r.status_code == 200
        consoles = {c["console_id"]: c for c in r.json()["consoles"]}
        assert consoles["main"]["capacity"] == 12
        assert consoles["backup"]["capacity"] == 6
        assert r.json()["restore_limit"] == 12
        r = client.get("/openapi.json")
        assert r.status_code == 200
        paths = r.json()["paths"]
        for p in ("/api/linkage-checks", "/api/linkage-checks/{check_ref}",
                  "/api/measurements", "/api/measurements/bulk", "/api/consoles"):
            assert p in paths
        r = client.get("/docs")
        assert r.status_code == 200 and "swagger" in r.text.lower()


class TestRing12LinkageContract:
    def test_ring12_check_number_groups_and_console_comparison(self, client: TestClient):
        build_ring12(client)
        r = client.post("/api/linkage-checks", json={"note": "pytest 12 环"})
        assert r.status_code == 201, r.text
        body = r.json()
        assert body["ok"] is True and body["check_no"] == "LC-0001"
        check = body["check"]
        assert check["number_valid"] is True
        res = check["result"]
        assert res["status"] == "ready"
        assert res["restore_count"] == 12 and res["restore_set"] == list(range(1, 13))
        assert res["minimum_sync_count"] == 12
        assert [g["machines"] for g in res["mandatory_groups"]] == [list(range(1, 13))]
        # 逐机报告含实测/目标/差值
        row1 = next(v for v in res["venue"] if v["machine_no"] == 1)
        assert row1["measured_level"] == 30 and row1["target_gear"] == 50
        assert row1["delta_measured_minus_target"] == -20 and row1["needs_restore"] is True
        # 每个计划批次的批后状态都合规（API 结果自带复核）
        assert all(b["compliance"]["ok"] for b in res["batch_plan"])
        cmp = {c["console_id"]: c for c in res["console_comparison"]}
        assert cmp["main"]["capable"] is True and cmp["main"]["capacity"] == 12
        assert cmp["backup"]["capable"] is False and cmp["backup"]["capacity"] == 6
        assert cmp["backup"]["blocking_groups"][0]["group_id"] == "G1"
        assert res["decision"]["ready_to_switch"] is False

        # 按核查号字符串查验
        r = client.get("/api/linkage-checks/LC-0001")
        assert r.status_code == 200
        assert r.json()["check"]["check_no"] == "LC-0001"
        # 按数字 id 查验
        cid = check["id"]
        r = client.get(f"/api/linkage-checks/{cid}")
        assert r.status_code == 200 and r.json()["check"]["id"] == cid
        # 列表可见且有效
        lst = client.get("/api/linkage-checks").json()
        assert any(c["check_no"] == "LC-0001" and c["number_valid"] is True for c in lst["checks"])
        # 不存在的号 404
        r = client.get("/api/linkage-checks/LC-9999")
        assert r.status_code == 404 and r.json()["error"]["code"] == "LINKAGE_CHECK_NOT_FOUND"

    def test_inline_readings_and_capacity_override(self, client: TestClient):
        build_ring12(client, measured=30)
        # 清掉已存读数无关紧要：内联 readings 以同事务 upsert 覆盖
        r = client.post("/api/linkage-checks", json={
            "readings": [{"machine_no": i, "level": 30} for i in range(1, 13)],
            "capacity_overrides": {"backup": 12},
            "console_ids": ["main", "backup"],
        })
        assert r.status_code == 201, r.text
        res = r.json()["check"]["result"]
        bk = next(c for c in res["console_comparison"] if c["console_id"] == "backup")
        assert bk["capacity"] == 12 and bk["capable"] is True
        # 未知控台 id → 422 领域错误
        r = client.post("/api/linkage-checks", json={"console_ids": ["tower"]})
        assert r.status_code == 422 and r.json()["error"]["code"] == "UNKNOWN_CONSOLE"
        # 非法容量覆盖 → Pydantic 422
        r = client.post("/api/linkage-checks", json={"capacity_overrides": {"backup": 0}})
        assert r.status_code == 422
        # 实测档位单条录入/查询
        r = client.post("/api/measurements", json={"machine_no": 1, "level": 31})
        assert r.status_code == 201 and r.json()["measurement"]["level"] == 31
        r = client.get("/api/measurements")
        assert r.status_code == 200 and r.json()["count"] == 12

    def test_alias_path_and_dict_measurements(self, client: TestClient):
        build_two_machine_venue(client)
        # 别名路径 + 字典式实测输入（{机号: 档位}）同样可用
        r = client.post("/api/linkage/verify", json={
            "measurements": {"1": 30, "2": 70},
            "capacity_overrides": {"backup": 6},
        })
        assert r.status_code == 201, r.text
        check = r.json()["check"]
        assert check["check_no"].startswith("LC-")
        measured = {v["machine_no"]: v["measured_level"] for v in check["result"]["venue"]}
        assert measured == {1: 30, 2: 70}
        # 该读数使接缝差值 40 越界 → 诊断为起点不合规（仍签发核查号）
        assert check["result"]["status"] == "site_non_compliant"
        assert any(v["kind"] == "seam" for v in check["result"]["start_compliance"]["violations"])
        # 内联读数已 upsert 为最新现场读数；重建干净场景后，别名空体走通
        build_two_machine_venue(client)
        r = client.post("/api/linkage/verify", json={})
        assert r.status_code == 201, r.text
        assert r.json()["check"]["result"]["status"] == "no_restore_needed"
        # OpenAPI 同时登记主路径与别名
        paths = client.get("/openapi.json").json()["paths"]
        assert "/api/linkage/verify" in paths


class TestPreconditionGate:
    def test_empty_venue_rejected(self, client: TestClient):
        client.post("/api/admin/reset", json={"confirm": True})
        r = client.post("/api/linkage-checks", json={})
        assert r.status_code == 409
        assert r.json()["error"]["code"] == "LINKAGE_PRECONDITION_FAILED"

    def test_missing_and_incomplete_orders_listed(self, client: TestClient):
        client.post("/api/admin/reset", json={"confirm": True})
        client.post("/api/projectors/bulk", json={"projectors": [
            {"machine_no": 1, "lo": 0, "hi": 100},
            {"machine_no": 2, "lo": 0, "hi": 100},
        ]})
        client.post("/api/seams", json={"a": 1, "b": 2, "dmin": -10, "dmax": 10})
        # 只给机号 1 领单但不完工 → incomplete
        r = client.post("/api/orders/dispatch", json={"machine_no": 1, "current_level": 50})
        assert r.status_code == 201
        r = client.post("/api/linkage-checks", json={})
        assert r.status_code == 409 and r.json()["error"]["code"] == "LINKAGE_PRECONDITION_FAILED"
        details = r.json()["error"]["details"]
        assert details["incomplete_order_machines"] == [1]
        assert details["missing_order_machines"] == [2]
        # 完工机 1、给机 2 领单并完工 → 前置满足（无实测时按目标=实测，无需回档）
        client.post("/api/orders/complete", json={"machine_no": 1})
        client.post("/api/orders/dispatch", json={"machine_no": 2, "current_level": 50})
        client.post("/api/orders/complete", json={"machine_no": 2})
        r = client.post("/api/linkage-checks", json={})
        assert r.status_code == 201, r.text
        assert r.json()["check"]["result"]["status"] == "no_restore_needed"


class TestStaleNumberInvalidation:
    def test_add_projector_invalidates(self, client: TestClient):
        build_two_machine_venue(client)
        lc = client.post("/api/linkage-checks", json={}).json()["check_no"]
        assert client.get(f"/api/linkage-checks/{lc}").status_code == 200
        r = client.post("/api/projectors", json={"machine_no": 3, "lo": 0, "hi": 100})
        assert r.status_code == 201
        r = client.get(f"/api/linkage-checks/{lc}")
        assert r.status_code == 409 and r.json()["error"]["code"] == "LINKAGE_CHECK_STALE"
        assert r.json()["error"]["details"]["latest_change"]["reason"] == "projector_added"

    def test_add_seam_invalidates(self, client: TestClient):
        build_two_machine_venue(client)
        lc = client.post("/api/linkage-checks", json={}).json()["check_no"]
        assert client.get(f"/api/linkage-checks/{lc}").status_code == 200
        # 同两端点追加一条更紧的接缝（接缝允许同端点多条），属于新增接缝
        r = client.post("/api/seams", json={"a": 1, "b": 2, "dmin": 0, "dmax": 5})
        assert r.status_code == 201, r.text
        r = client.get(f"/api/linkage-checks/{lc}")
        assert r.status_code == 409 and r.json()["error"]["code"] == "LINKAGE_CHECK_STALE"
        assert r.json()["error"]["details"]["latest_change"]["reason"] == "seam_added"

    def test_rejected_correction_keeps_number_applied_invalidates_and_revert_still_stale(self, client: TestClient):
        seams = build_two_machine_venue(client)
        seam1 = next(s for s in seams if s["a"] == 1 and s["b"] == 2)
        # 核查号 LC-A 基于接缝 [-10,10] v1
        lc_a = client.post("/api/linkage-checks", json={"note": "before corrections"}).json()["check"]
        lc_a_no = lc_a["check_no"]
        snap_interval = (lc_a["snapshot"]["seams"][0]["dmin"], lc_a["snapshot"]["seams"][0]["dmax"],
                         lc_a["snapshot"]["seams"][0]["version"])
        assert snap_interval == (-10, 10, 1)

        # 退回的更正：与已发 50/50 档冲突 → 409；旧号仍可查验
        r = client.post(f"/api/seams/{seam1['id']}/corrections",
                        json={"dmin": 100, "dmax": 101, "reason": "必定冲突"})
        assert r.status_code == 409 and r.json()["error"]["code"] == "CORRECTION_REJECTED"
        r = client.get(f"/api/linkage-checks/{lc_a_no}")
        assert r.status_code == 200, r.text

        # 受理并生效的放宽更正 → 旧号失效
        r = client.post(f"/api/seams/{seam1['id']}/corrections",
                        json={"dmin": -20, "dmax": 20, "reason": "widen"})
        assert r.status_code == 202, r.text
        corr = _wait_correction(client, r.json()["correction"]["id"])
        assert corr["status"] == "applied", corr
        r = client.get(f"/api/linkage-checks/{lc_a_no}")
        assert r.status_code == 409 and r.json()["error"]["code"] == "LINKAGE_CHECK_STALE"
        assert r.json()["error"]["details"]["latest_change"]["reason"] == "seam_correction_applied"

        # 公差改回原值 [-10,10] 并生效：数值虽回到 LC-A 快照，版本又前进一次，旧号仍失效
        r = client.post(f"/api/seams/{seam1['id']}/corrections",
                        json={"dmin": -10, "dmax": 10, "reason": "改回原公差"})
        assert r.status_code == 202, r.text
        corr2 = _wait_correction(client, r.json()["correction"]["id"])
        assert corr2["status"] == "applied", corr2
        now = next(s for s in client.get("/api/seams").json()["seams"] if s["id"] == seam1["id"])
        assert (now["dmin"], now["dmax"]) == (-10, 10) and now["version"] == 3
        r = client.get(f"/api/linkage-checks/{lc_a_no}")
        assert r.status_code == 409 and r.json()["error"]["code"] == "LINKAGE_CHECK_STALE"
        # 失效响应携带冻结摘要与当前版本
        details = r.json()["error"]["details"]
        assert details["created_revision"] == lc_a["config_revision"]
        assert details["current_revision"] > details["created_revision"]

    def test_reset_invalidates_all_old_numbers_and_list_flags(self, client: TestClient):
        build_two_machine_venue(client)
        lc = client.post("/api/linkage-checks", json={}).json()["check_no"]
        assert client.get(f"/api/linkage-checks/{lc}").status_code == 200
        r = client.post("/api/admin/reset", json={"confirm": True})
        assert r.status_code == 200
        r = client.get(f"/api/linkage-checks/{lc}")
        assert r.status_code == 409 and r.json()["error"]["code"] == "LINKAGE_CHECK_STALE"
        assert r.json()["error"]["details"]["latest_change"]["reason"] == "venue_reset"
        lst = client.get("/api/linkage-checks").json()
        item = next(c for c in lst["checks"] if c["check_no"] == lc)
        assert item["number_valid"] is False
        # 重置后业务数据清空，新核查被前置闸门拒绝
        r = client.post("/api/linkage-checks", json={})
        assert r.status_code == 409 and r.json()["error"]["code"] == "LINKAGE_PRECONDITION_FAILED"
