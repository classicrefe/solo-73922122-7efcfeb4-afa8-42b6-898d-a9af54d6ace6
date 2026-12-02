#!/usr/bin/env python3
"""联动核查端到端演示与断言（仅标准库 + scripts/dome_client.py）。

对应任务剧情：换用备用控台前，用同一批已提交现场配置核查能否把临时调暗的
机位恢复到工单档位。脚本分两幕：

  第一幕：12 台环形接缝（与 app/linkage_demo.py / docker-compose 种子同数值）
          全部工单完工、实测统一调暗到 30（工单档 50，接缝 [-10,10]）
          → 发起核查，断言 12 台被同一个强制同批组锁死、最少需 12 台同步、
            主控(12)胜任 / 备用(6)不胜任，并按核查号回查。
  第二幕：旧号失效矩阵（2 机小场景）
          退回的更正不影响旧号；更正生效使旧号失效；公差改回原值旧号仍失效；
          新增机位/接缝、全场重置同样使旧号 409 LINKAGE_CHECK_STALE。

用法：
    python3 scripts/linkage_demo.py --base-url http://127.0.0.1:8000
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))       # dome_client
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # app

from dome_client import HttpError, get, post, wait_health  # noqa: E402
from app import linkage_demo as ld  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✅ {name}")
    else:
        FAIL += 1
        print(f"  ❌ {name} {detail}")


def pretty(obj: object) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2)


def wait_correction(base: str, cid: int, timeout: float = 15.0) -> dict:
    deadline = time.time() + timeout
    corr: dict = {}
    while time.time() < deadline:
        _, resp = get(f"/api/corrections/{cid}", base_url=base)
        corr = resp["correction"]
        if corr["status"] in {"applied", "failed", "rejected"}:
            return corr
        time.sleep(0.05)
    return corr


def expect_stale(base: str, ref: str, expected_reason: str | None = None) -> dict:
    try:
        get(f"/api/linkage-checks/{ref}", base_url=base)
    except HttpError as exc:
        code = exc.payload.get("error", {}).get("code")
        details = exc.payload.get("error", {}).get("details", {})
        reason = (details.get("latest_change") or {}).get("reason")
        ok = exc.status == 409 and code == "LINKAGE_CHECK_STALE"
        if expected_reason:
            ok = ok and reason == expected_reason
        check(f"旧号 {ref} 已失效（409 LINKAGE_CHECK_STALE"
              + (f"，触发={expected_reason}" if expected_reason else "") + "）",
              ok, f"status={exc.status} code={code} reason={reason}")
        return exc.payload
    check(f"旧号 {ref} 应失效但仍可查验", False)
    return {}


def act_one_ring12(base: str) -> str:
    print("\n" + "=" * 78)
    print("第一幕：12 台环形接缝 · 统一临时调暗 50→30 · 联动核查与两控台对比")
    print("=" * 78)

    post("/api/admin/reset", {"confirm": True}, base_url=base)
    s, r = post("/api/projectors/bulk", {"projectors": ld.LINKAGE_DEMO_PROJECTORS}, base_url=base)
    check("录入 12 台机位范围 [0,100]", s == 201 and r["created"] == 12, f"{s} {r}")

    s, r = post("/api/seams/bulk", {"seams": ld.LINKAGE_DEMO_SEAMS}, base_url=base)
    check("录入 12 条环形接缝（末条 12→1 闭合，均 [-10,10]）",
          s == 201 and r["created"] == 12 and r["seams"][-1]["a"] == 12 and r["seams"][-1]["b"] == 1,
          f"{s} {r}")

    for m in range(1, 13):
        s, r = post("/api/orders/dispatch",
                    {"machine_no": m, "current_level": ld.LINKAGE_DEMO_TARGET_GEAR}, base_url=base)
        assert s in (200, 201) and r["order"]["dispatch_gear"] == ld.LINKAGE_DEMO_TARGET_GEAR, (m, s, r)
        s, r = post("/api/orders/complete", {"machine_no": m}, base_url=base)
        assert s == 200 and r["order"]["status"] == "completed", (m, s, r)
    check("12 张工单全部按 50 档发单并报完工", True)

    s, r = post("/api/measurements/bulk",
                {"readings": [{"machine_no": m, "level": ld.LINKAGE_DEMO_MEASURED_LEVEL}
                               for m in range(1, 13)]}, base_url=base)
    check("录入全场实测档位：12 台均为 30（临时调暗 20 档）", s == 201 and r["upserted"] == 12, f"{s} {r}")

    s, consoles = get("/api/consoles", base_url=base)
    print("  控台档案：")
    for c in consoles["consoles"]:
        print(f"    - {c['console_id']:<7} {c['name']} 单次同步容量 {c['capacity']} 台")
    check("两种控台容量为 主控12 / 备用6（可用环境变量覆盖）",
          {c["console_id"]: c["capacity"] for c in consoles["consoles"]} == {"main": 12, "backup": 6},
          pretty(consoles))

    t0 = time.time()
    s, body = post("/api/linkage-checks", {"note": "linkage_demo 第一幕"}, base_url=base)
    elapsed = (time.time() - t0) * 1000
    check("发起联动核查返回 201 并签发 LC 核查号", s == 201 and body["check_no"].startswith("LC-"), f"{s} {body}")
    chk = body["check"]
    res = chk["result"]
    print(f"  核查号 {chk['check_no']}（配置版本 rev={chk['config_revision']}，计算往返 {elapsed:.1f}ms）")
    print(f"  全场实测档位：{ {v['machine_no']: v['measured_level'] for v in res['venue'][:4]} } ... 共 {len(res['venue'])} 台")
    print(f"  需回档 {res['restore_count']} 台；起点合规={res['start_compliance']['ok']}；"
          f"目标合规={res['target_compliance']['ok']}")

    exp = ld.LINKAGE_DEMO_EXPECTED
    check("需回档台数 = 12（≤ 上限 12）", res["restore_count"] == exp["restore_count"], str(res["restore_count"]))
    check("起点（全 30）与目标（全 50）均满足范围与环形接缝",
          res["start_compliance"]["ok"] and res["target_compliance"]["ok"],
          pretty(res["start_compliance"]["violations"][:3]))
    check("不限容量核查：一批 12 台即可到达目标",
          res["unlimited_capacity"]["feasible"] and res["unlimited_capacity"]["batches"][0]["size"] == 12)
    groups = res["mandatory_groups"]
    check("任何合法次序都必须同批的机位组恰有 1 组、含全部 12 台",
          len(groups) == 1 and groups[0]["size"] == exp["mandatory_group_size"]
          and groups[0]["machines"] == exp["mandatory_group_machines"],
          pretty([(g["group_id"], g["machines"]) for g in groups]))
    print("  强制同批组证据（环上双向交叉角点违规，节选）：")
    for e in groups[0]["forced_by"][:4]:
        print(f"    - 边 β({e['from']})≤β({e['to']}) 来自接缝#{e['seam_id']} {e['corner']}：{e['detail']}")
    check(f"最少需要单次同步 {exp['minimum_sync_count']} 台",
          res["minimum_sync_count"] == exp["minimum_sync_count"], str(res["minimum_sync_count"]))
    check("批次计划逐批复核全部合规（SCC 拓扑序）",
          len(res["batch_plan"]) == 1 and all(b["compliance"]["ok"] for b in res["batch_plan"]))

    print("  两种控台容量对比：")
    for c in res["console_comparison"]:
        print(f"    - {c['console_id']:<7} 容量 {c['capacity']:>2} 台 / 最少需 {c['required_sync_count']} 台"
              f" → {c['verdict']}；{c['detail']}")
    cmp = {c["console_id"]: c for c in res["console_comparison"]}
    check("主控台(12) 恰好胜任", cmp["main"]["capable"] is True)
    check("备用控台(6) 不胜任，阻塞组 G1=12 台",
          cmp["backup"]["capable"] is False and [b["group_id"] for b in cmp["backup"]["blocking_groups"]] == ["G1"])
    check("决策：不可直接换用备用控台", res["decision"]["ready_to_switch"] is False
          and res["decision"]["backup_capable"] is False)
    print("  决策摘要：" + res["decision"]["summary"])
    for g in res["guidance"]:
        print("  提示：" + g)

    s, got = get(f"/api/linkage-checks/{chk['check_no']}", base_url=base)
    check("按核查号回查返回 200 且内容一致",
          s == 200 and got["check"]["check_no"] == chk["check_no"]
          and got["check"]["result"]["minimum_sync_count"] == 12, f"{s}")
    return chk["check_no"]


def act_two_stale_matrix(base: str) -> None:
    print("\n" + "=" * 78)
    print("第二幕：核查号按号查验与「旧号失效」矩阵（2 机 1 缝小场景）")
    print("=" * 78)

    post("/api/admin/reset", {"confirm": True}, base_url=base)
    post("/api/projectors/bulk", {"projectors": [
        {"machine_no": 1, "lo": 0, "hi": 100},
        {"machine_no": 2, "lo": 0, "hi": 100},
    ]}, base_url=base)
    s, r = post("/api/seams", {"a": 1, "b": 2, "dmin": -10, "dmax": 10}, base_url=base)
    seam_id = r["seam"]["id"]
    for m in (1, 2):
        post("/api/orders/dispatch", {"machine_no": m, "current_level": 50}, base_url=base)
        post("/api/orders/complete", {"machine_no": m}, base_url=base)

    s, body = post("/api/linkage-checks", {"note": "第二幕 LC-A"}, base_url=base)
    lc_a = body["check_no"]
    rev_a = body["check"]["config_revision"]
    print(f"  签发 {lc_a}（rev={rev_a}），接缝#{seam_id} 初始 [-10,10] v1")
    s, _ = get(f"/api/linkage-checks/{lc_a}", base_url=base)
    check("新号可按号查验 200", s == 200)

    # 1) 退回的更正不影响查验
    try:
        post(f"/api/seams/{seam_id}/corrections",
             {"dmin": 100, "dmax": 101, "reason": "必定与已发 50/50 冲突，应退回"}, base_url=base)
        check("冲突更正应被 409 退回", False, "请求意外成功")
    except HttpError as exc:
        code = exc.payload.get("error", {}).get("code")
        check("冲突更正返回 409 CORRECTION_REJECTED（接缝/工单不动）",
              exc.status == 409 and code == "CORRECTION_REJECTED", f"{exc.status} {code}")
    s, _ = get(f"/api/linkage-checks/{lc_a}", base_url=base)
    check("退回更正后旧号仍可查验（退回不影响核查）", s == 200, f"HTTP {s}")

    # 2) 更正生效（放宽到 [-20,20]）→ 旧号失效
    s, r = post(f"/api/seams/{seam_id}/corrections",
                {"dmin": -20, "dmax": 20, "reason": "放宽并生效"}, base_url=base)
    check("相容更正 202 受理入队", s == 202, f"{s}")
    corr = wait_correction(base, r["correction"]["id"])
    check("更正后台作业最终 applied", corr["status"] == "applied", str(corr.get("status")))
    expect_stale(base, lc_a, expected_reason="seam_correction_applied")

    # 3) 公差改回 [-10,10]：数值回到 LC-A 快照，但版本再进 → 旧号仍失效
    s, r = post(f"/api/seams/{seam_id}/corrections",
                {"dmin": -10, "dmax": 10, "reason": "公差改回原值"}, base_url=base)
    check("改回公差的更正 202 受理", s == 202, f"{s}")
    corr2 = wait_correction(base, r["correction"]["id"])
    check("改回更正最终 applied（接缝数值恢复 [-10,10]）", corr2["status"] == "applied", str(corr2.get("status")))
    seams = get("/api/seams", base_url=base)[1]["seams"]
    now = next(x for x in seams if x["id"] == seam_id)
    check("接缝当前数值确为 [-10,10] 但 version=3",
          (now["dmin"], now["dmax"], now["version"]) == (-10, 10, 3), pretty(now))
    expect_stale(base, lc_a, expected_reason="seam_correction_applied")

    # 4) 新增机位 → 旧号失效
    post("/api/projectors", {"machine_no": 3, "lo": 0, "hi": 100}, base_url=base)
    expect_stale(base, lc_a, expected_reason="projector_added")

    # 5) 全场重置 → 旧号失效（历史核查单保留、列表标 invalid）
    post("/api/admin/reset", {"confirm": True}, base_url=base)
    expect_stale(base, lc_a, expected_reason="venue_reset")
    lst = get("/api/linkage-checks", base_url=base)[1]
    item = next((c for c in lst["checks"] if c["check_no"] == lc_a), None)
    check("核查号列表中保留记录且 number_valid=false", item is not None and item["number_valid"] is False,
          pretty(item))
    try:
        post("/api/linkage-checks", {}, base_url=base)
        check("重置后无工单，核查应被前置闸门拒绝", False)
    except HttpError as exc:
        code = exc.payload.get("error", {}).get("code")
        check("重置后发起核查返回 409 LINKAGE_PRECONDITION_FAILED",
              exc.status == 409 and code == "LINKAGE_PRECONDITION_FAILED", f"{exc.status} {code}")


def main() -> int:
    ap = argparse.ArgumentParser(description="联动核查端到端演示")
    ap.add_argument("--base-url", default="http://127.0.0.1:8000")
    args = ap.parse_args()
    base = args.base_url.rstrip("/")

    print("=" * 78)
    print("球幕调光发单服务 · 联动核查（备用控台换用前回档能力确认）")
    print(f"服务：{base}  交互文档：{base}/docs（linkage 标签）")
    print("=" * 78)
    wait_health(base)

    act_one_ring12(base)
    act_two_stale_matrix(base)

    print("\n" + "=" * 78)
    print(f"联动核查演示结束：通过 {PASS} 项断言，失败 {FAIL} 项。")
    print("在浏览器打开 " + base + "/docs → 标签「linkage」可手动复现；")
    print("也可用 POST /api/linkage-checks 的 capacity_overrides 临时对比任意控台容量。")
    print("=" * 78)
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
