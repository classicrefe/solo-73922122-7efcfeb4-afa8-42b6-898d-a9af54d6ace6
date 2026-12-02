"""备用控台换用前的「联动核查」内核（纯函数，不碰数据库 / HTTP）。

业务问题（球幕现场）
--------------------
各机位工单均已完工后，工单档位 T_i 是回档目标；放映员录入的全场实测档位
M_i 是「临时调暗」后的当前档位。需要回档的机位集合为

    R = { i | M_i != T_i }      （现场约定最多 12 台）

每台回档机只直接切一次：M_i -> T_i；同一批内的机位同时生效，批内没有
中间档位。于是任意换批方案对应 R 的一个有序划分（批次），要求：

  起点 A0 = M 与每一批切完后的累计档位 A_j 都满足
    1) 每台机位的整数档位范围 [lo_i, hi_i]；
    2) 每条生效接缝的差值闭区间 dmin <= x_b - x_a <= dmax。

关键归约：每台机在任意核查状态下只可能取 M_i 或 T_i 两个值，因此一条
接缝在某个中间状态是否违规，只取决于其两端的切换状态，只有四个角点：

    (M_a, M_b)  起点角点 —— 起点合规即合法；
    (T_a, T_b)  目标角点 —— 目标合规即合法；
    (T_a, M_b)  交叉角点 C1；
    (M_a, T_b)  交叉角点 C2。

若交叉角点 C1=(T_a,M_b) 违规，则「a 已切、b 未切」的批间状态非法，
即 b 的批次不得晚于 a（β(b) <= β(a)），在先后约束图上加边 ``b -> a``；
同理 C2=(M_a,T_b) 违规加边 ``a -> b``（语义：边 u->v 表示 β(u) <= β(v)，
等价于核查状态集合必须满足「v 已切换 ⇒ u 已切换」的闭包）。

该图的强连通分量（SCC）内，沿环的不等式互相夹逼，分量内所有机位的批次
号必须相等 —— 这正是「任何合法换档次序中都必须同批触发」的机位组；
不同 SCC 按缩点 DAG 拓扑序各成一批，即可得到一条每批终点都合规的序列，
所以「最少需要单次同步的台数」恰为最大 SCC 的大小：

    g_min = max |SCC|

容量为 C 的控台能胜任当且仅当 C >= g_min（SCC 是不可拆分的原子批；
合并 SCC 只会增大单批，无助于容量）。

本模块同时提供：
- ``evaluate_assignment``：结构化核对一组全场档位（范围 + 接缝）；
- ``analyze_linkage``：一次完整核查，输出强制同批组、最小同步台数、
  批次计划与各控台容量对比裁定。
"""

from __future__ import annotations

from typing import Any, Optional, Sequence

from .solver import Projector, Seam

#: 现场约定：单次联动核查中最多 12 台需要回档。
DEFAULT_RESTORE_LIMIT = 12

#: 算法版本（写入核查结果，便于后续核对语义）。
LINKAGE_ALGORITHM_VERSION = "linkage-scc-1"


# ---------------------------------------------------------------- 合规核对

def range_violation(p: Projector, level: int) -> Optional[dict[str, Any]]:
    if not (p.lo <= int(level) <= p.hi):
        return {
            "kind": "range",
            "machine_no": p.machine_no,
            "level": int(level),
            "lo": p.lo,
            "hi": p.hi,
            "detail": f"机号{p.machine_no} 档位 {level} 超出机位范围 [{p.lo},{p.hi}]",
        }
    return None


def seam_corner_violation(
    seam: Seam, xa: int, xb: int, corner: Optional[str] = None
) -> Optional[dict[str, Any]]:
    """核对接缝在赋值 (x_{seam.a}=xa, x_{seam.b}=xb) 下是否违规。

    差值定义与 solver 一致：diff = x_b - x_a（第二台减第一台）。
    """
    diff = int(xb) - int(xa)
    if seam.dmin <= diff <= seam.dmax:
        return None
    return {
        "kind": "seam",
        "seam_id": seam.id,
        "ordinal": seam.ordinal,
        "a": seam.a,
        "b": seam.b,
        "dmin": seam.dmin,
        "dmax": seam.dmax,
        "diff": diff,
        "corner": corner,
        "detail": (
            f"接缝#{seam.id} 机号{seam.a}→机号{seam.b}："
            f"x{seam.b}−x{seam.a}={diff} 不在允许闭区间 "
            f"[{seam.dmin},{seam.dmax}]"
            + (f"（角点 {corner}）" if corner else "")
        ),
    }


def evaluate_assignment(
    assignment: dict[int, int],
    projectors: Sequence[Projector] | dict[int, Projector],
    seams: Sequence[Seam],
) -> list[dict[str, Any]]:
    """结构化核对一组全场档位，返回违规列表（空 = 全部满足）。"""
    pmap = projectors if isinstance(projectors, dict) else {p.machine_no: p for p in projectors}
    violations: list[dict[str, Any]] = []

    for no, level in assignment.items():
        p = pmap.get(int(no))
        if p is None:
            violations.append(
                {
                    "kind": "unknown_machine",
                    "machine_no": int(no),
                    "level": int(level),
                    "detail": f"实测/目标档位引用了未录入的机号 {no}",
                }
            )
        else:
            v = range_violation(p, int(level))
            if v is not None:
                violations.append(v)

    for s in seams:
        if s.a not in assignment or s.b not in assignment:
            violations.append(
                {
                    "kind": "seam_missing_assignment",
                    "seam_id": s.id,
                    "a": s.a,
                    "b": s.b,
                    "detail": f"接缝#{s.id} 机号{s.a}→机号{s.b} 缺少档位赋值",
                }
            )
            continue
        v = seam_corner_violation(s, assignment[s.a], assignment[s.b])
        if v is not None:
            violations.append(v)

    return violations


# ---------------------------------------------------------------- SCC / 拓扑

def kosaraju_scc(vertices: list[int], adj: dict[int, set[int]]) -> list[list[int]]:
    """Kosaraju 求强连通分量，返回每个分量内的机号列表（按机号排序）。"""
    vset = set(vertices)
    forward: dict[int, list[int]] = {v: [] for v in vertices}
    reverse: dict[int, list[int]] = {v: [] for v in vertices}
    for u in vertices:
        for w in adj.get(u, ()):  # type: ignore[arg-type]
            if w in vset:
                forward[u].append(w)
                reverse.setdefault(w, []).append(u)
                reverse.setdefault(u, [])

    seen: set[int] = set()
    order: list[int] = []

    def dfs1(start: int) -> None:
        stack: list[tuple[int, int]] = [(start, 0)]
        seen.add(start)
        while stack:
            v, idx = stack[-1]
            nbrs = forward.get(v, [])
            if idx < len(nbrs):
                w = nbrs[idx]
                stack[-1] = (v, idx + 1)
                if w not in seen:
                    seen.add(w)
                    stack.append((w, 0))
            else:
                order.append(v)
                stack.pop()

    for v in vertices:
        if v not in seen:
            dfs1(v)

    comp_of: dict[int, int] = {}
    components: list[list[int]] = []
    for start in reversed(order):
        if start in comp_of:
            continue
        cid = len(components)
        members: list[int] = []
        stack = [start]
        comp_of[start] = cid
        while stack:
            v = stack.pop()
            members.append(v)
            for w in reverse.get(v, []):
                if w not in comp_of:
                    comp_of[w] = cid
                    stack.append(w)
        components.append(sorted(members))

    # 分量按最小机号排序，输出稳定、便于查验。
    components.sort(key=lambda members: members[0])
    return components


def topological_order_components(
    components: list[list[int]], edges: list[dict[str, Any]]
) -> list[int]:
    """对 SCC 缩点 DAG 做 Kahn 拓扑排序，返回分量下标顺序。

    同层内按分量最小机号排序，保证结果确定性。
    """
    cid_of: dict[int, int] = {}
    for cid, members in enumerate(components):
        for m in members:
            cid_of[m] = cid

    ncomp = len(components)
    dag: dict[int, set[int]] = {cid: set() for cid in range(ncomp)}
    indeg = [0] * ncomp
    for e in edges:
        cu = cid_of[int(e["from"])]
        cv = cid_of[int(e["to"])]
        if cu != cv and cv not in dag[cu]:
            dag[cu].add(cv)
            indeg[cv] += 1

    ready = [cid for cid in range(ncomp) if indeg[cid] == 0]
    ordered: list[int] = []
    while ready:
        # 确定性：每次取最小分量（其最小机号最小）。
        ready.sort(key=lambda c: components[c][0])
        cid = ready.pop(0)
        ordered.append(cid)
        for nxt in sorted(dag[cid], key=lambda c: components[c][0]):
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                ready.append(nxt)
    if len(ordered) != ncomp:  # 理论上 SCC 缩点必为 DAG
        # 兜底：按机号顺序补齐（不应发生）。
        ordered = list(range(ncomp))
    return ordered


# ---------------------------------------------------------------- 主核查

def _console_specs(
    consoles: Optional[Sequence[dict[str, Any]]],
    capacity_overrides: Optional[dict[str, int]] = None,
) -> list[dict[str, Any]]:
    specs: list[dict[str, Any]] = []
    for c in consoles or []:
        cid = str(c["console_id"])
        cap = int(c["capacity"])
        if capacity_overrides and cid in capacity_overrides:
            cap = int(capacity_overrides[cid])
        specs.append(
            {
                "console_id": cid,
                "name": str(c.get("name", cid)),
                "role": str(c.get("role", "console")),
                "capacity": cap,
            }
        )
    return specs


def analyze_linkage(
    *,
    projectors: Sequence[Projector] | dict[int, Projector],
    seams: Sequence[Seam],
    target_gears: dict[int, int],
    measured_levels: dict[int, int],
    consoles: Optional[Sequence[dict[str, Any]]] = None,
    capacity_overrides: Optional[dict[str, int]] = None,
    restore_limit: int = DEFAULT_RESTORE_LIMIT,
) -> dict[str, Any]:
    """对一份已提交的现场配置执行完整联动核查，返回可直接序列化的结果。

    调用方负责先满足「每台机位都有已完工工单」的前置闸门；本函数只做
    档位/接缝合规、强制同批组与控台容量裁定。
    """
    pmap = projectors if isinstance(projectors, dict) else {p.machine_no: p for p in projectors}
    machine_nos = sorted(pmap.keys())

    target: dict[int, int] = {no: int(target_gears[no]) for no in machine_nos}
    measured: dict[int, int] = {
        no: int(measured_levels.get(no, target[no])) for no in machine_nos
    }
    recorded = {no: no in measured_levels for no in machine_nos}

    start_violations = evaluate_assignment(measured, pmap, seams)
    target_violations = evaluate_assignment(target, pmap, seams)

    restore_set = sorted(no for no in machine_nos if measured[no] != target[no])
    restore_count = len(restore_set)
    within_limit = restore_count <= int(restore_limit)

    # 全场逐机报告：实测 / 工单目标 / 差值 / 是否需回档。
    venue_rows: list[dict[str, Any]] = []
    for no in machine_nos:
        p = pmap[no]
        venue_rows.append(
            {
                "machine_no": no,
                "lo": p.lo,
                "hi": p.hi,
                "target_gear": target[no],
                "measured_level": measured[no],
                "measurement_recorded": bool(recorded[no]),
                "delta_measured_minus_target": measured[no] - target[no],
                "needs_restore": measured[no] != target[no],
            }
        )

    result: dict[str, Any] = {
        "algorithm_version": LINKAGE_ALGORITHM_VERSION,
        "restore_limit": int(restore_limit),
        "venue": venue_rows,
        "assignments": {"start": measured, "target": target},
        "start_compliance": {"ok": not start_violations, "violations": start_violations},
        "target_compliance": {"ok": not target_violations, "violations": target_violations},
        "restore_set": restore_set,
        "restore_count": restore_count,
        "within_restore_limit": within_limit,
        "mandatory_groups": [],
        "precedence_graph": {"vertices": restore_set, "edges": [], "components": []},
        "unlimited_capacity": {"feasible": False, "batches": []},
        "batch_plan": [],
        "minimum_sync_count": 0,
        "console_comparison": [],
        "decision": {},
        "guidance": [],
        "status": "ready",
    }

    # 起点或目标不合规：只诊断、不给批次计划，提示先纠正现场。
    if start_violations or target_violations:
        result["status"] = "site_non_compliant"
        if start_violations:
            result["guidance"].append(
                "起点（全场实测档位）不满足机位范围或生效接缝：请按上面的违规机位/接缝"
                "先在现场纠正档位或提交接缝更正并等其生效，然后重新发起联动核查。"
            )
        if target_violations:
            result["guidance"].append(
                "目标（各机已完工工单档位）在当前生效接缝下不合规：工单档位与现行接缝"
                "冲突，请先纠正接缝（更正流程）或核对工单档位后再核查。"
            )
        for spec in _console_specs(consoles, capacity_overrides):
            result["console_comparison"].append(
                {
                    **spec,
                    "required_sync_count": None,
                    "capable": None,
                    "verdict": "无法裁定（现场配置不合规）",
                    "max_batch_size": None,
                    "blocking_groups": [],
                }
            )
        result["decision"] = {
            "ready_to_switch": False,
            "reason": "site_non_compliant",
            "summary": "现场起点/目标存在违规机位或接缝，不能形成合法回档批次，请先纠正现场。",
        }
        return result

    if restore_count == 0:
        result["status"] = "no_restore_needed"
        result["unlimited_capacity"] = {
            "feasible": True,
            "batches": [],
            "note": "全场实测档位均等于工单档位，没有机位需要回档。",
        }
        result["guidance"].append("全场实测档位已与工单档位一致，无需回档，控台可直接切换备用。")
        for spec in _console_specs(consoles, capacity_overrides):
            result["console_comparison"].append(
                {
                    **spec,
                    "required_sync_count": 0,
                    "capable": True,
                    "verdict": "胜任（无回档动作）",
                    "max_batch_size": 0,
                    "blocking_groups": [],
                }
            )
        backup = _pick_backup(consoles, capacity_overrides)
        result["decision"] = {
            "backup_console_id": backup["console_id"] if backup else None,
            "backup_capacity": backup["capacity"] if backup else None,
            "backup_capable": True,
            "ready_to_switch": True,
            "reason": "no_restore_needed",
            "summary": "无需回档：全场实测档位已等于工单档位。",
        }
        return result

    # ------------------------------------------------------------ 建先后约束图
    adj: dict[int, set[int]] = {m: set() for m in restore_set}
    graph_edges: list[dict[str, Any]] = []

    def add_edge(src: int, dst: int, seam: Seam, corner: str,
                 corner_values: tuple[int, int], violation: dict[str, Any]) -> None:
        if src not in adj or dst not in adj:
            return
        adj[src].add(dst)
        graph_edges.append(
            {
                "from": src,
                "to": dst,
                "semantics": f"β(机号{src}) ≤ β(机号{dst})：{corner} 角点违规，"
                             f"机号{dst} 切完时机号{src} 必须已同批或更早",
                "seam_id": seam.id,
                "ordinal": seam.ordinal,
                "a": seam.a,
                "b": seam.b,
                "corner": corner,
                "corner_values": {"x_a": corner_values[0], "x_b": corner_values[1]},
                "violation": violation,
            }
        )

    for s in seams:
        if s.a not in restore_set or s.b not in restore_set:
            # 任一端不在回档集时，其两个交叉角点就是起点/目标角点（M=T），
            # 而起点/目标已通过合规核对，不可能产生新约束。
            continue
        ma, ta = measured[s.a], target[s.a]
        mb, tb = measured[s.b], target[s.b]

        # C1 = (T_a, M_b)：a 已切到工单档、b 仍是实测档。
        v1 = seam_corner_violation(s, ta, mb, corner=f"(T_{s.a},M_{s.b})")
        if v1 is not None:
            # 禁止「a 早于 b」⇒ β(b) ≤ β(a) ⇒ 边 b -> a。
            add_edge(s.b, s.a, s, f"(T_{s.a},M_{s.b})=({ta},{mb})", (ta, mb), v1)

        # C2 = (M_a, T_b)：a 仍是实测档、b 已切到工单档。
        v2 = seam_corner_violation(s, ma, tb, corner=f"(M_{s.a},T_{s.b})")
        if v2 is not None:
            # 禁止「b 早于 a」⇒ β(a) ≤ β(b) ⇒ 边 a -> b。
            add_edge(s.a, s.b, s, f"(M_{s.a},T_{s.b})=({ma},{tb})", (ma, tb), v2)

    components = kosaraju_scc(restore_set, adj)
    comp_order = topological_order_components(components, graph_edges)

    # 组件输出：SCC 即「必须同批」的原子组（单点组件是只含一台的平凡组）。
    comp_records: list[dict[str, Any]] = []
    mandatory_groups: list[dict[str, Any]] = []
    for cid, members in enumerate(components):
        internal_edges = [
            e for e in graph_edges if e["from"] in members and e["to"] in members
        ]
        rec = {
            "component_id": f"C{cid + 1}",
            "machines": members,
            "size": len(members),
            "mandatory_co_batch": len(members) >= 2,
            "forced_by_edges": [
                {
                    "from": e["from"], "to": e["to"], "seam_id": e["seam_id"],
                    "corner": e["corner"], "detail": e["violation"]["detail"],
                }
                for e in internal_edges
            ],
        }
        comp_records.append(rec)
        if len(members) >= 2:
            reasons = sorted({e["seam_id"] for e in internal_edges if e["seam_id"] is not None})
            mandatory_groups.append(
                {
                    "group_id": f"G{len(mandatory_groups) + 1}",
                    "machines": members,
                    "size": len(members),
                    "reason": (
                        "这些机位之间的接缝交叉角点违规形成首尾相接的先后约束环，"
                        "环上批次号互相夹逼相等：任何合法换档次序中它们都必须在同一批同时切换。"
                    ),
                    "forced_by_seam_ids": reasons,
                    "forced_by": rec["forced_by_edges"],
                }
            )

    min_sync = max((len(c) for c in components), default=0)
    result["precedence_graph"] = {
        "vertices": restore_set,
        "edges": graph_edges,
        "components": comp_records,
    }
    result["mandatory_groups"] = mandatory_groups
    result["minimum_sync_count"] = min_sync

    # ------------------------------------------------- 不限容量核查（先做）
    # 容量无限时，全部回档机一批切完即可：唯一起点与终点（=目标）都已合规。
    unlimited_batches = [
        {
            "batch": 1,
            "machines": restore_set,
            "size": restore_count,
            "simultaneous": True,
            "after_assignment": dict(target),
            "compliance": {
                "ok": not target_violations,
                "violations": target_violations,
            },
        }
    ]
    result["unlimited_capacity"] = {
        "feasible": True,
        "capacity": None,
        "strategy": "所有需回档机位同批一次切换（不限容量）",
        "batches": unlimited_batches,
        "note": "起点合规且目标合规，不限容量时一批完成；强制同批组见 mandatory_groups。",
    }

    # --------------------------- 最小同步台数对应的批次计划（SCC 拓扑序）
    # 每个 SCC 作为一个原子批；批后累计赋值必须逐批复核（防御性，理论必过）。
    plan_batches: list[dict[str, Any]] = []
    switched: set[int] = set()
    for batch_no, cid in enumerate(comp_order, start=1):
        members = components[cid]
        switched.update(members)
        after = {no: target[no] if no in switched else measured[no] for no in machine_nos}
        violations = evaluate_assignment(after, pmap, seams)
        plan_batches.append(
            {
                "batch": batch_no,
                "component_id": comp_records[cid]["component_id"],
                "group_id": next(
                    (g["group_id"] for g in mandatory_groups if g["machines"] == members),
                    None,
                ),
                "machines": members,
                "size": len(members),
                "simultaneous": True,
                "before_assignment": {
                    no: target[no] if no in switched - set(members) else measured[no]
                    for no in machine_nos
                },
                "after_assignment": after,
                "compliance": {"ok": not violations, "violations": violations},
            }
        )
    result["batch_plan"] = plan_batches
    plan_ok = all(b["compliance"]["ok"] for b in plan_batches)

    # ------------------------------------------------------- 控台容量对比
    comparison: list[dict[str, Any]] = []
    for spec in _console_specs(consoles, capacity_overrides):
        blocking = [
            {
                "group_id": g["group_id"],
                "machines": g["machines"],
                "size": g["size"],
                "required": g["size"],
            }
            for g in mandatory_groups
            if g["size"] > spec["capacity"]
        ]
        # 单点分量也占用 1 台同步能力；容量为正整数时 singleton 永不阻塞。
        singleton_max = max((len(c) for c in components if len(c) == 1), default=0)
        effective_required = max(min_sync, 0)
        capable = spec["capacity"] >= effective_required and plan_ok
        comparison.append(
            {
                **spec,
                "required_sync_count": effective_required,
                "capable": bool(capable),
                "verdict": "胜任" if capable else "不胜任",
                "max_batch_size": min_sync,
                "batch_count": len(plan_batches),
                "blocking_groups": blocking,
                "detail": (
                    f"最少需 {effective_required} 台同批同步（最大强制同批组），"
                    f"控台单次容量 {spec['capacity']} 台。"
                    + ("" if capable else f" 阻塞组：{[b['group_id'] for b in blocking]}。")
                ),
            }
        )
    result["console_comparison"] = comparison

    backup = _pick_backup(consoles, capacity_overrides)
    backup_cmp = next(
        (c for c in comparison if backup is not None and c["console_id"] == backup["console_id"]),
        comparison[-1] if comparison else None,
    )
    backup_capable = bool(backup_cmp and backup_cmp["capable"])

    if not within_limit:
        # 调用方（storage/API）通常已先行拒绝；这里保留防御性状态。
        result["status"] = "restore_limit_exceeded"
        result["decision"] = {
            "ready_to_switch": False,
            "reason": "restore_limit_exceeded",
            "summary": f"需回档 {restore_count} 台，超过现场上限 {restore_limit} 台。",
        }
        result["guidance"].append(
            f"需回档机位 {restore_count} 台，超过「最多 {restore_limit} 台」的联动核查范围，"
            "请分批现场处理或先核减临时调暗机位后重新核查。"
        )
        return result

    result["status"] = "ready" if plan_ok else "plan_invalid"
    if backup_capable:
        result["decision"] = {
            "backup_console_id": backup_cmp["console_id"],
            "backup_name": backup_cmp["name"],
            "backup_capacity": backup_cmp["capacity"],
            "required_sync_count": min_sync,
            "backup_capable": True,
            "ready_to_switch": True,
            "reason": "capacity_sufficient",
            "summary": (
                f"备用控台「{backup_cmp['name']}」单次可同步 {backup_cmp['capacity']} 台，"
                f"不少于任何合法次序都无法拆分的最大同批组 {min_sync} 台；"
                f"按 {len(plan_batches)} 个批次执行即可把 {restore_count} 台全部恢复到工单档位。"
            ),
        }
        result["guidance"].append(
            "可换用备用控台：严格按 batch_plan 的批次同批触发，每台只切一次；"
            "每批完成后核对档位与接缝再进入下一批。"
        )
    else:
        blocked_ids = [b["group_id"] for b in (backup_cmp or {}).get("blocking_groups", [])]
        result["decision"] = {
            "backup_console_id": backup_cmp["console_id"] if backup_cmp else None,
            "backup_name": backup_cmp["name"] if backup_cmp else None,
            "backup_capacity": backup_cmp["capacity"] if backup_cmp else None,
            "required_sync_count": min_sync,
            "backup_capable": False,
            "ready_to_switch": False,
            "reason": "console_capacity_insufficient",
            "blocking_groups": blocked_ids,
            "summary": (
                f"备用控台「{backup_cmp['name'] if backup_cmp else '?'}」单次容量 "
                f"{backup_cmp['capacity'] if backup_cmp else '?'} 台，"
                f"小于环形/接缝约束强制的最小同批台数 {min_sync} 台"
                f"（阻塞组 {blocked_ids}）；不能按合法批次完成全部回档。"
            ),
        }
        result["guidance"].append(
            "备用控台容量不足以覆盖强制同批组：请改用容量更大的主控台，或先在现场"
            "调整/更正相关接缝公差与实测调暗档位，使交叉角点不再迫使这些机位同批，"
            "然后重新发起核查（旧核查号在配置变更后失效）。"
        )

    result["guidance"].append(
        "本次核查基于发起时同一份已提交现场配置的快照；核查号可按号查验，"
        "之后新增机位/接缝、接缝更正生效或全场重置都会使旧号失效。"
    )
    return result


def _pick_backup(
    consoles: Optional[Sequence[dict[str, Any]]],
    capacity_overrides: Optional[dict[str, int]] = None,
) -> Optional[dict[str, Any]]:
    specs = _console_specs(consoles, capacity_overrides)
    for c in specs:
        if c.get("role") == "backup" or c["console_id"] == "backup":
            return c
    return specs[-1] if specs else None
