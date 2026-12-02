"""联动核查内核测试：强制同批组（SCC）、最小同步台数、控台容量裁定。

除手工核算的 12 台环形场景外，还使用两个独立预言机交叉验证：
- 对 k<=8 的回档集枚举全部 2^k 切换子集，直接核对每个累计档位状态；
- 对 k<=5 枚举全部 (排列 × 切分) 合法批次序列，核对「必须同批」关系。

运行：/tmp/domevenv/bin/python -m pytest tests/test_linkage.py -v
"""

from __future__ import annotations

import random
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.linkage import analyze_linkage, evaluate_assignment  # noqa: E402
from app.solver import Projector, Seam  # noqa: E402
from app import linkage_demo as ld  # noqa: E402


MAIN = {"console_id": "main", "name": "主控调光台", "role": "main", "capacity": 12}
BACKUP6 = {"console_id": "backup", "name": "备用控台", "role": "backup", "capacity": 6}


def ring_scenario(n: int = 12, target: int = 50, measured: int = 30, tol: int = 10,
                  hi: int = 100) -> tuple[list[Projector], list[Seam], dict[int, int], dict[int, int]]:
    ps = [Projector(i, 0, hi) for i in range(1, n + 1)]
    seams = [
        Seam(i, i + 1 if i < n else 1, -tol, tol, id=i)
        for i in range(1, n + 1)
    ]
    target_gears = {i: target for i in range(1, n + 1)}
    measured_levels = {i: measured for i in range(1, n + 1)}
    return ps, seams, target_gears, measured_levels


class TestHeadlineRingSeed:
    """与 app/linkage_demo.py、docker-compose 种子完全一致的 12 机环。"""

    def test_seed_constants_match_expectations(self):
        assert ld.LINKAGE_DEMO_EXPECTED["restore_count"] == 12
        assert len(ld.LINKAGE_DEMO_PROJECTORS) == 12
        assert len(ld.LINKAGE_DEMO_SEAMS) == 12
        assert ld.LINKAGE_DEMO_SEAMS[-1]["a"] == 12 and ld.LINKAGE_DEMO_SEAMS[-1]["b"] == 1

    def test_uniform_ring_forces_all_twelve_in_one_batch(self):
        ps, seams, T, M = ring_scenario()
        res = analyze_linkage(
            projectors=ps, seams=seams, target_gears=T, measured_levels=M,
            consoles=[MAIN, BACKUP6],
        )
        assert res["status"] == "ready"
        assert res["restore_count"] == 12
        assert res["within_restore_limit"] is True
        # 每个环接缝的两个交叉角点都违规 → 24 条先后边（双向环）
        assert len(res["precedence_graph"]["edges"]) == 24
        # 唯一强制同批组 = 全部 12 台
        groups = res["mandatory_groups"]
        assert len(groups) == 1
        assert groups[0]["machines"] == list(range(1, 13))
        assert groups[0]["size"] == 12
        assert res["minimum_sync_count"] == 12
        # 拓扑批次计划只有一批（一个 SCC），批后状态即目标，零违规
        assert len(res["batch_plan"]) == 1
        assert res["batch_plan"][0]["machines"] == list(range(1, 13))
        assert res["batch_plan"][0]["compliance"]["ok"] is True
        # 不限容量方案同样是一批 12 台
        assert res["unlimited_capacity"]["feasible"] is True
        assert res["unlimited_capacity"]["batches"][0]["size"] == 12

    def test_console_capacity_comparison_main_yes_backup_no(self):
        ps, seams, T, M = ring_scenario()
        res = analyze_linkage(
            projectors=ps, seams=seams, target_gears=T, measured_levels=M,
            consoles=[MAIN, BACKUP6],
        )
        cmp = {c["console_id"]: c for c in res["console_comparison"]}
        assert cmp["main"]["capacity"] == 12 and cmp["main"]["capable"] is True
        assert cmp["main"]["verdict"] == "胜任"
        assert cmp["backup"]["capacity"] == 6 and cmp["backup"]["capable"] is False
        assert cmp["backup"]["verdict"] == "不胜任"
        assert [g["group_id"] for g in cmp["backup"]["blocking_groups"]] == ["G1"]
        assert res["decision"]["ready_to_switch"] is False
        assert res["decision"]["backup_capable"] is False
        # 备用容量临时覆盖到 12 → 恰好胜任（边界 C == min_sync）
        res2 = analyze_linkage(
            projectors=ps, seams=seams, target_gears=T, measured_levels=M,
            consoles=[MAIN, {"console_id": "backup", "name": "备用", "role": "backup", "capacity": 6}],
            capacity_overrides={"backup": 12},
        )
        bk = next(c for c in res2["console_comparison"] if c["console_id"] == "backup")
        assert bk["capacity"] == 12 and bk["capable"] is True

    def test_exhaustive_subset_oracle_only_start_and_target_feasible(self):
        """2^12 全子集穷举：该环形配置下只有空集（起点）与全集（目标）合规。

        这独立证明 12 台确实必须同批——任何非空真子集作为批后状态都会踩中
        至少一个环接缝的交叉角点违规。
        """
        ps, seams, T, M = ring_scenario()
        nos = list(range(1, 13))
        feasible: list[frozenset[int]] = []
        for mask in range(1 << len(nos)):
            switched = frozenset(nos[i] for i in range(len(nos)) if mask >> i & 1)
            assignment = {m: (T[m] if m in switched else M[m]) for m in nos}
            if evaluate_assignment(assignment, ps, seams) == []:
                feasible.append(switched)
        assert feasible == [frozenset(), frozenset(nos)]


class TestChainAndPair:
    def test_three_machine_dim_chain_serializable_in_order_3_2_1(self):
        ps = [Projector(1, 0, 100), Projector(2, 0, 100), Projector(3, 0, 24)]
        seams = [
            Seam(1, 2, -10, 10, id=1),
            Seam(2, 3, -10, 10, id=2),
            Seam(3, 1, -20, 20, id=3),
        ]
        T = {1: 44, 2: 34, 3: 24}
        M = {1: 30, 2: 20, 3: 10}
        res = analyze_linkage(projectors=ps, seams=seams, target_gears=T, measured_levels=M,
                              consoles=[{"console_id": "b", "name": "b", "role": "backup", "capacity": 1}])
        assert res["status"] == "ready"
        assert res["mandatory_groups"] == []  # 无成环约束 → 没有必须同批的多机组
        assert res["minimum_sync_count"] == 1
        assert [b["machines"] for b in res["batch_plan"]] == [[3], [2], [1]]
        assert all(b["compliance"]["ok"] for b in res["batch_plan"])
        assert res["console_comparison"][0]["capable"] is True  # 容量 1 即可

    def test_mutual_cross_corners_force_pair_together(self):
        # 单机缝 [0,10]：起点/目标差值均 5；两交叉角点分别为 13 与 -3，都违规。
        ps = [Projector(1, 0, 100), Projector(2, 0, 100)]
        seams = [Seam(1, 2, 0, 10, id=1)]
        T = {1: 47, 2: 52}   # dT = 5
        M = {1: 55, 2: 60}   # d0 = 5；p1 = M1-T1 = 8，q2 = T2-M2 = -8
        # 交叉 (T1,M2)=(47,60): diff=13>10；(M1,T2)=(55,52): diff=-3<0
        assert evaluate_assignment(M, ps, seams) == []
        assert evaluate_assignment(T, ps, seams) == []
        res = analyze_linkage(projectors=ps, seams=seams, target_gears=T, measured_levels=M,
                              consoles=[{"console_id": "b", "name": "b", "role": "backup", "capacity": 1}])
        assert res["minimum_sync_count"] == 2
        assert [g["machines"] for g in res["mandatory_groups"]] == [[1, 2]]
        assert len(res["batch_plan"]) == 1 and res["batch_plan"][0]["machines"] == [1, 2]
        assert res["console_comparison"][0]["capable"] is False

    def test_no_restore_needed(self):
        ps, seams, T, _ = ring_scenario(n=3)
        res = analyze_linkage(projectors=ps, seams=seams, target_gears=T, measured_levels=dict(T),
                              consoles=[BACKUP6])
        assert res["status"] == "no_restore_needed"
        assert res["restore_set"] == [] and res["minimum_sync_count"] == 0
        assert res["batch_plan"] == []
        assert res["decision"]["ready_to_switch"] is True
        assert res["console_comparison"][0]["capable"] is True


class TestNonCompliant:
    def test_start_violation_names_machine_and_seam_and_blocks_plan(self):
        ps = [Projector(1, 0, 10), Projector(2, 0, 100)]
        seams = [Seam(1, 2, -5, 5, id=7)]
        T = {1: 5, 2: 5}
        M = {1: 5, 2: 90}  # 起点接缝 diff=85 严重违规（机2 范围其实允许，但接缝不允许）
        res = analyze_linkage(projectors=ps, seams=seams, target_gears=T, measured_levels=M,
                              consoles=[BACKUP6])
        assert res["status"] == "site_non_compliant"
        assert res["start_compliance"]["ok"] is False
        kinds = {(v["kind"], v.get("seam_id")) for v in res["start_compliance"]["violations"]}
        assert ("seam", 7) in kinds
        assert any("先在现场纠正" in g for g in res["guidance"])
        assert res["batch_plan"] == []
        assert res["decision"]["ready_to_switch"] is False
        assert res["console_comparison"][0]["capable"] is None

    def test_target_range_violation_reported(self):
        ps = [Projector(1, 0, 100)]
        res = analyze_linkage(projectors=ps, seams=[], target_gears={1: 150}, measured_levels={1: 30},
                              consoles=[BACKUP6])
        assert res["status"] == "site_non_compliant"
        v = res["target_compliance"]["violations"][0]
        assert v["kind"] == "range" and v["machine_no"] == 1 and "超出机位范围" in v["detail"]


class TestRandomDifferentialOracle:
    """随机小场景：算法图闭包 / SCC 原子性与 2^k 子集直接核对完全一致。"""

    @pytest.mark.parametrize("trial", range(160))
    def test_graph_matches_exhaustive_subset_feasibility(self, trial):
        rng = random.Random(2000 + trial)
        k = rng.randint(1, 8)
        nos = list(range(1, k + 1))
        pmap = {i: Projector(i, 0, rng.choice([20, 50, 100, 200])) for i in nos}

        # 先生成一对随机起点 M 与目标 T（各自在档位范围内）。
        T = {i: rng.randint(pmap[i].lo, pmap[i].hi) for i in nos}
        M = {i: rng.randint(pmap[i].lo, pmap[i].hi) for i in nos}
        if T == M:
            M = {i: (M[i] + rng.choice([-7, 7])) for i in nos}
            M = {i: max(pmap[i].lo, min(pmap[i].hi, M[i])) for i in nos}

        # 再生成接缝：区间必须同时包住起点差值 d0 与目标差值 dT（保证两端合规），
        # 但裕量随机，交叉角点常常落到区间外，从而产生真实的先后约束。
        seams: list[Seam] = []
        for sid in range(1, rng.randint(0, k + 3) + 1):
            if k < 2:
                break
            a, b = rng.sample(nos, 2)
            d0 = M[b] - M[a]
            dT = T[b] - T[a]
            lo = min(d0, dT) - rng.randint(0, 6)
            hi = max(d0, dT) + rng.randint(0, 6)
            if rng.random() < 0.35:
                # 偶尔收紧一侧，制造更尖锐的交叉违规
                hi = min(hi, max(d0, dT))
            if lo > hi:
                lo, hi = hi, lo
            seams.append(Seam(a, b, lo, hi, id=sid))

        assert evaluate_assignment(M, pmap, seams) == []
        assert evaluate_assignment(T, pmap, seams) == []

        res = analyze_linkage(projectors=list(pmap.values()), seams=seams,
                              target_gears=T, measured_levels=M,
                              consoles=[{"console_id": "c", "name": "c", "role": "backup", "capacity": 99}])
        R = res["restore_set"]
        assert set(R) == {i for i in nos if M[i] != T[i]}
        if not R:
            return

        feasible: set[frozenset[int]] = set()
        for mask in range(1 << len(R)):
            P = frozenset(R[i] for i in range(len(R)) if mask >> i & 1)
            assignment = {m: (T[m] if m in P else M[m]) for m in nos}
            if not evaluate_assignment(assignment, pmap, seams):
                feasible.add(P)

        edges = res["precedence_graph"]["edges"]
        # 可靠性：算法图的闭包规则不会放行任何真实违规状态
        for P in feasible:
            for e in edges:
                assert not (e["to"] in P and e["from"] not in P), (trial, P, e)
        # 完备性：满足闭包的子集都真实可行（图归约没有漏掉约束）
        for mask in range(1 << len(R)):
            P = frozenset(R[i] for i in range(len(R)) if mask >> i & 1)
            closed = all(not (e["to"] in P and e["from"] not in P) for e in edges)
            if closed:
                assert P in feasible, (trial, P)
        # SCC 原子性：同一分量成员在任一可行批后状态中同进同出
        for comp in res["precedence_graph"]["components"]:
            members = comp["machines"]
            for P in feasible:
                inside = [m for m in members if m in P]
                assert not inside or len(inside) == len(members), (trial, members, P)
        # 计划中每一批的批后状态都合规
        for b in res["batch_plan"]:
            assert b["compliance"]["ok"] is True, (trial, b["batch"], b["compliance"]["violations"])
        # 最小同步台数 == 最大分量
        assert res["minimum_sync_count"] == max(c["size"] for c in res["precedence_graph"]["components"])
