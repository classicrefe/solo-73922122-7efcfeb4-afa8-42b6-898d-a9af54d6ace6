"""联动核查内置演示场景：12 台机位 + 12 条环形接缝 + 全部完工工单 + 临时调暗实测。

数值经过专门设计，使「任何合法换档次序都必须同批」的结论可手工核算，
并与 ``tests/test_linkage.py`` 的 2^12 子集穷举预言机一致：

  - 机号 1..12，每台档位范围 [0,100]；
  - 12 条环形接缝（1→2, 2→3, …, 11→12, 12→1），每条差值闭区间 [-10,10]；
  - 12 张工单均已完工，工单档位 T_i = 50（全场一致，目标角点差值恒 0）；
  - 放映员录入的全场实测档位 M_i = 30（临时统一调暗 20 档，起点差值也恒 0）。

对任意一条环接缝 (i, j)：
  起点角点 (M_i, M_j)=(30,30)：差值 0 ∈ [-10,10]；
  目标角点 (T_i, T_j)=(50,50)：差值 0 ∈ [-10,10]；
  交叉角点 (T_i, M_j)=(50,30)：x_j−x_i = 30−50 = -20 < -10 违规；
  交叉角点 (M_i, T_j)=(30,50)：x_j−x_i = 50−30 = +20 > 10 违规。
两个交叉角点都违规 ⇒ 相邻两台的先后约束互相指向对方（β(i)≤β(j) 且
β(j)≤β(i)）⇒ 相邻机必须同批；沿环首尾相接，12 台构成同一个 SCC，
即**任何合法次序中 12 台都必须在同一批同时切换**，最少单次同步台数 = 12。

控台对比（默认容量见 app.config）：
  - 主控调光台 main 容量 12 → 恰好胜任；
  - 备用控台 backup 容量 6  → 不胜任（阻塞组 G1=全部 12 台）。

这正是「换用备用控台前先核查」要暴露的结论：该现场配置下备用控台无法
完成回档，需先纠正接缝/调暗配置或改用主控台。
"""

from __future__ import annotations

LINKAGE_DEMO_MACHINE_COUNT = 12
LINKAGE_DEMO_LEVEL_RANGE = (0, 100)
LINKAGE_DEMO_SEAM_TOLERANCE = 10          # 每条环接缝 [-10, 10]
LINKAGE_DEMO_TARGET_GEAR = 50              # 工单档位（全部一致）
LINKAGE_DEMO_MEASURED_LEVEL = 30           # 临时调暗后的实测档位（全部一致）

LINKAGE_DEMO_PROJECTORS = [
    {"machine_no": i, "lo": LINKAGE_DEMO_LEVEL_RANGE[0], "hi": LINKAGE_DEMO_LEVEL_RANGE[1]}
    for i in range(1, LINKAGE_DEMO_MACHINE_COUNT + 1)
]

LINKAGE_DEMO_SEAMS = [
    {
        "a": i,
        "b": i + 1 if i < LINKAGE_DEMO_MACHINE_COUNT else 1,
        "dmin": -LINKAGE_DEMO_SEAM_TOLERANCE,
        "dmax": LINKAGE_DEMO_SEAM_TOLERANCE,
    }
    for i in range(1, LINKAGE_DEMO_MACHINE_COUNT + 1)
]

#: 每台机的完工工单档位（种子直接落库为 completed 工单）
LINKAGE_DEMO_TARGET_GEARS = {i: LINKAGE_DEMO_TARGET_GEAR for i in range(1, LINKAGE_DEMO_MACHINE_COUNT + 1)}

#: 每台机的实测（临时调暗）档位
LINKAGE_DEMO_MEASURED_LEVELS = {i: LINKAGE_DEMO_MEASURED_LEVEL for i in range(1, LINKAGE_DEMO_MACHINE_COUNT + 1)}

#: 手工核算的核查结论（脚本与测试共用）
LINKAGE_DEMO_EXPECTED = {
    "restore_count": 12,
    "mandatory_group_size": 12,
    "mandatory_group_machines": list(range(1, 13)),
    "minimum_sync_count": 12,
    "main_capacity_default": 12,
    "backup_capacity_default": 6,
    "main_capable": True,
    "backup_capable": False,
}
