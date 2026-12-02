# 联动核查（备用控台回档能力确认）交付报告

- 任务：换用备用控台前，确认它能否把临时调暗的机位恢复到工单档位；新增联动核查 API。
- 版本：服务 `1.0.0 → 1.1.0`（`app/__init__.py`、`app/config.py`）。
- 验证时间：2026-12-02，沙箱 Linux 7.0 / Python 3.11.2 / FastAPI 0.165.0 / Pydantic 2.14.4 / pytest 9.2。
- 关联产物：
  - 算法内核 `app/linkage.py`（纯函数，无 DB/HTTP 依赖）；
  - 演示场景常量 `app/linkage_demo.py`；
  - API/存储接线 `app/main.py`、`app/schemas.py`、`app/storage.py`、`app/config.py`；
  - 内核测试 `tests/test_linkage.py`（169 项）、API 测试 `tests/test_linkage_api.py`（10 项）；
  - HTTP 断言脚本 `scripts/linkage_demo.py`（30 断言）、纯 curl 脚本 `scripts/linkage_curl.sh`；
  - 实测原始日志 [`linkage-check-demo.txt`](linkage-check-demo.txt)（Python 脚本转录）、
    [`linkage-curl-demo.txt`](linkage-curl-demo.txt)（纯 curl /docs 等价转录）、
    [`linkage-selftest-log.txt`](linkage-selftest-log.txt)（`bash scripts/selftest.sh` 全量日志）。

---

## 1. 做成的功能（对照任务逐条）

| 任务要求 | 交付实现 |
|---|---|
| 换备用控台前确认能否把临时调暗机位恢复到工单档位 | `POST /api/linkage-checks` 一次核查给出合法分批计划、强制同批组、最少同步台数与主控/备用控台容量裁定；`GET /api/consoles` 查看两控台容量 |
| 各机都有已完工工单后才核查 | 服务端前置闸门：无机位 / 有机无单 / 工单未 `completed` 一律 `409 LINKAGE_PRECONDITION_FAILED`，`details` 列出 `missing_order_machines` 与 `incomplete_order_machines` |
| 报全场实测档位与控台单次同步台数 | 新增 `measurements` 资源（`POST /api/measurements`、`POST /api/measurements/bulk`、`GET /api/measurements`），并入 `/api/state`；核查结果 `venue[]` 逐机报告范围、工单目标档、实测档、差值、是否需回档；`/api/consoles` 与响应 `console_comparison[]` 报告容量 |
| 最多 12 台需回档，每台直接切工单档、只切一次 | `DOME_LINKAGE_RESTORE_LIMIT=12`；回档集 `R={i: M_i≠T_i}`，每台在计划中恰好出现一个批次、动作 `M_i→T_i` 直切；超过 12 台 `409 RESTORE_SET_LIMIT`（测试锁定边界内 12 台成功） |
| 同批同时生效；起点与每批切完后都满足机位范围和生效接缝 | 批内无中间状态；`batch_plan[]` 每个批次带 `after_assignment` 与 `compliance`（结构化违规列表），API 对每个批后状态独立复核；起点 `start_compliance`、目标 `target_compliance` 同样结构化核对 |
| 先按不限容量核查，列出任何合法次序都必须同批的机位组 | 先输出 `unlimited_capacity`（不限容量时一批 R），再输出基于交叉角点先后约束图的 SCC 强连通分量 `mandatory_groups[]`（含每条约束证据 `forced_by`） |
| 给出最少需要同步的台数与备用控台能否胜任 | `minimum_sync_count = max(SCC 大小)`；`console_comparison[]` 对每台控台给 `capable/verdict/blocking_groups`；`decision.ready_to_switch / backup_capable / summary` 给最终结论 |
| 起点或目标不合规时指出问题机位/接缝并提示先纠正现场 | 返回 `status="site_non_compliant"`（HTTP 201 仍签发核查号留痕），`violations[]` 精确到机号/范围或接缝 id/端点/差值/区间，`guidance[]` 中文提示先纠正现场 |
| 核查用同一份已提交的现场配置；期间机位/接缝仍可录入、更正照常生效 | 核查在单个 `BEGIN IMMEDIATE` 事务内读项目/接缝/工单/实测并计算、落核查单，快照存入 `linkage_checks.snapshot_json`；不持长锁、不改既有录入/更正流水线；worker 更正照常 |
| 结果可按号查验；取数后新增机位/接缝、更正生效、全场重置使旧号失效 | 核查号 `LC-xxxx`（另支持数字 id / 序号查验）；全局 `site_revision` 版本号在四类变更事务内 +1 并写 `site_revision_log`；`GET /api/linkage-checks/{ref}` 版本不一致即 `409 LINKAGE_CHECK_STALE`（附 `latest_change` 原因与冻结摘要）；`GET /api/linkage-checks` 列表带 `number_valid` |
| 公差改回也一样；退回的更正不影响查验 | 版本在更正**应用生效**事务内无条件 +1（与改后数值是否等于原值无关），`tests/test_linkage_api.py` 断言公差 `-10→[-20,20]→[-10,10] v3` 后旧号仍 409；`rejected` 更正不碰接缝、不推进版本，旧号仍 200（脚本第二幕实测） |
| Docker Compose 启动，在 /docs 对比两种控台容量 | `docker-compose.yml` 升级镜像 tag `1.1.0`，新增 `DOME_SEED_LINKAGE_DEMO=true` 与三个容量/上限环境变量；Swagger `/docs` 新增「linkage」标签（含完整工作流与容量说明）；`scripts/linkage_curl.sh` 为纯 curl 等价路径 |
| 收尾核对改动、自测环形接缝与旧号失效、写明功能/实测/余项 | 见第 4–6 节与本报告；`bash scripts/selftest.sh` 全量通过 |

## 2. 算法要点（`app/linkage.py`）

### 2.1 四角点归约

每台回档机在任意核查状态下只可能取两个值：实测 `M_i`（未切）或工单档 `T_i`（已切）。
对一条接缝 `s=(a,b,[dmin,dmax])`（差值定义 `x_b−x_a`），全场状态是否违规只取决于
两端切换状态，共四个角点：

- `(M_a, M_b)` 起点：由 `start_compliance` 保证合法；
- `(T_a, T_b)` 目标：由 `target_compliance` 保证合法；
- 交叉角点 `(T_a, M_b)`：若违规，则「a 已切、b 未切」的批间状态非法 ⇒ 批次号
  `β(b) ≤ β(a)`，加有向边 `b → a`（边语义 `β(u) ≤ β(v)`，状态闭包
  `v 已切换 ⇒ u 已切换`）；
- 交叉角点 `(M_a, T_b)`：若违规，加边 `a → b`。

范围约束是一元的：`M_i、T_i` 都通过范围核对后，中间态不会因范围违规
（每个机在中间态只取这两个值之一）。

### 2.2 SCC = 强制同批组；最大 SCC = 最少同步台数

- 先后约束图的**强连通分量**内，环上不等式互相夹逼，分量内所有机的批次号必须相等
  ⇒ 任何合法次序都必须同批触发的机位组；
- 缩点 DAG 拓扑序下，每个 SCC 作为一个原子批，累计状态满足全部闭包规则，
  且代码对每个批后赋值再跑一次 `evaluate_assignment` 防御性复核；
- 每个 SCC 是不可拆分的原子批，故「最少需要单次同步台数」= **最大 SCC 大小**；
  容量 `C` 的控台胜任 iff `C ≥ max SCC`。合并不同 SCC 只会增大单批，不能降低峰值。

该归约的正确性由两类独立预言机锁定（见第 4 节）：12 环 `2^12=4096` 子集全枚举，
以及 160 组随机场景的「图闭包 vs 全部 2^k 子集直接核对」双向等价。

### 2.3 内置环形演示的手工核算

`app/linkage_demo.py`：12 台机范围 `[0,100]`；12 条环形接缝（`1→2→…→12→1`）
均为 `[-10,10]`；12 张完工工单档位 `T_i=50`；实测 `M_i=30`。

对任一环缝 `(i,j)`：起点差 `0`、目标差 `0` 均合法；两个交叉角点差值为
`30−50=−20 < −10` 与 `50−30=+20 > 10`，**双双违规** ⇒ 相邻机之间双向约束，
沿环连成一个 12 节点 SCC。结论：

- 强制同批组 `G1 = {1,…,12}`，最少单次同步 **12 台**；
- 主控台 `main`（默认容量 12）**恰好胜任**；备用控台 `backup`（默认容量 6）
  **不胜任**，阻塞组 `[G1]`；
- 穷举全部 4096 个切换子集，只有空集（起点全 30）与全集（目标全 50）合规，
  独立证明 12 台确实只能一批同切。

这意味着：在该现场配置下，不能直接换用默认容量 6 的备用控台；API 给出的纠正路径是
改用主控台，或先更正接缝公差/调整调暗读数以拆散约束环，再重新核查
（配置变更后旧号自动失效）。报告同时在测试中覆盖了「宽松链状场景最少只需 1 台、
容量 1 即可」与「互锁对最少需 2 台」等正反例。

## 3. HTTP 契约（全部在 `/docs` 的 `linkage` / `measurements` 标签可交互）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/consoles` | 两种控台档案 `{console_id,name,role,capacity}` + `restore_limit` |
| POST | `/api/measurements` | 录入/更新单台实测 `{machine_no,level}`（upsert） |
| POST | `/api/measurements/bulk` | 批量实测 `{readings:[{machine_no,level}]}`（≤32，upsert） |
| GET | `/api/measurements` | 实测读数列表 |
| POST | `/api/linkage-checks` | 发起核查；体可选 `{readings?, console_ids?, capacity_overrides?, note?}`；`201` 返回 `check_no` 与完整 `check`（含 `snapshot` + `result`） |
| GET | `/api/linkage-checks` | 最近核查号列表（含 `number_valid` 与摘要） |
| GET | `/api/linkage-checks/{check_ref}` | 按 `LC-0001` / 数字 id / 序号查验；有效 `200`，失效 `409 LINKAGE_CHECK_STALE`，不存在 `404 LINKAGE_CHECK_NOT_FOUND` |

统一错误信封不变：`{"ok":false,"error":{"code","message","details"}}`。
新增错误码：`LINKAGE_PRECONDITION_FAILED`（409）、`RESTORE_SET_LIMIT`（409）、
`LINKAGE_CHECK_STALE`（409）、`LINKAGE_CHECK_NOT_FOUND`（404）、
`UNKNOWN_CONSOLE`（422）；参数校验仍由 Pydantic 返回 422。

### 核查号失效语义（版本号）

`site_state.site_revision` 单调递增，仅在以下事务内推进并写 `site_revision_log`：

1. `add_projectors` 新增机位 → `projector_added`；
2. `add_seams` 新增接缝 → `seam_added`；
3. 更正 worker **应用生效**（`UPDATE seams ... version+1`）→ `seam_correction_applied`
   （提交即受理但尚未应用的 202 阶段不推进；应用时复核失败置 `rejected` 也不推进）；
4. `reset_all` 全场重置 → `venue_reset`（业务表/实测清空，`linkage_checks` 历史单保留）。

实测档位录入是读数而非约束配置，不推进版本；核查签发本身也不推进版本
（否则新号立即自失效）。核查记录冻结发起时的 `config_revision` 与输入快照；
查验时版本不一致即判旧号失效，响应 `details` 携带 `created_revision/current_revision/
latest_change/frozen_summary`。`linkage_check_seq` 存于 `site_state`，重置后核查号
继续递增（如 `LC-0001` 之后即使重置仍是 `LC-0002`…），历史号均可查到失效原因。

### 控台容量配置

- 环境变量：`DOME_MAIN_CONSOLE_CAPACITY`（默认 **12**）、
  `DOME_BACKUP_CONSOLE_CAPACITY`（默认 **6**）、`DOME_LINKAGE_RESTORE_LIMIT`（默认 **12**）；
- 单次核查请求体 `capacity_overrides: {"backup": 12}` 可在 `/docs` 临时对比任意容量
  （未知 id 会作为临时自定义控台出现在对比中；`console_ids` 可筛选）；
- `docker-compose.yml` 已显式注入上述默认值并开启联动种子。

## 4. 实测结果（本会话真实执行）

### 4.1 自动化测试

- `python -m unittest tests.test_solver -v`：**10/10 通过**（既有求解内核无回归）。
- `pytest tests/test_linkage.py -v`：**169 passed**
  - 12 环种子 4 例（常量、12 台单 SCC、主控/备用裁定与容量边界、`2^12` 子集穷举仅 ∅/全集可行）；
  - 链状三机计划序 `[3],[2],[1]`、互锁对强制 2 台同批、无需回档；
  - 起点/目标不合规的结构化诊断；
  - 160 组随机场景与子集穷举预言机双向等价（闭包可靠性 + 完备性 + SCC 原子性 + 计划合规）。
- `pytest tests/test_linkage_api.py -v`：**10/10 通过**（TestClient 全链路：
  OpenAPI/docs、12 环契约、内联读数（列表与 `{机号:档位}` 字典两种形态）、
  `/api/linkage/verify` 别名路径与容量覆盖、前置闸门、新增机位/接缝失效、
  退回更正不影响 + 生效失效 + 改回原值仍失效、重置失效与列表标志）。
- 全量 `pytest tests/`：**194 passed**（delay=0 时 3.53s；`DOME_RECOMPUTE_DELAY_SECONDS=1`
  的 selftest 全量轮次 6.23s，覆盖 selftest 环境）。基线 15 项 + 新增 179 项。

### 4.2 一键自测 `bash scripts/selftest.sh`（退出码 0，`ALL_SELFTESTS_PASSED`）

完整原始输出：[`docs/linkage-selftest-log.txt`](linkage-selftest-log.txt)。关键结果：

- 求解器单测 10/10；`tests/test_linkage.py` 169 passed；全量 pytest **194 passed**；
- `scripts/linkage_demo.py`（真实 uvicorn + SQLite，服务带 1s 更正延时）：
  **30/30 断言通过**；第一幕 12 环签发 `LC-0001`（rev=3，核查计算往返 **14.8ms**），
  结论 G1=12、min_sync=12、main(12) 胜任、backup(6) 不胜任；第二幕失效矩阵全部命中
  （退回更正后旧号 200；两次更正生效后旧号 409，改回 `[-10,10] v3` 数值复原仍失效；
  新增机位、全场重置分别以 `projector_added`/`venue_reset` 触发）；
- 既有 `demo_reject_correction.py`：**16/16**（409 负环 −1 剧情无回归）；
- 既有 `e2e_checks.py`：**30/30**（含 1s 延时下领单不等待更正的时序断言）；
- 既有 `concurrency_check.py`：**11/11**（24 线程同机竞速仅 1 个 201；
  32 机 128 并发领单 0.656s 全成功且终态满足 32 环接缝；32 线程并发完工 1.093s 幂等）。

### 4.3 容器等价 HTTP 实测（本沙箱无 Docker，见第 6 节）

以与容器 `CMD` 完全相同的命令
`python -m uvicorn app.main:app --host 127.0.0.1 --port <port>` 和相同环境变量
（`DOME_ENABLE_RESET=true`、`DOME_SEED_LINKAGE_DEMO=true`、容量 12/6）启动独立实例：

- 种子开箱核查 `POST /api/linkage-checks` → `201 LC-0001`（rev=0），快照
  `P=12 S=12 O=12 M=12`，输出与 2.3 手工核算逐字一致；
- `scripts/linkage_demo.py` 对全新库实例：**30/30**，转录
  [`docs/linkage-check-demo.txt`](linkage-check-demo.txt)（`LC-0001` 计算 12.7ms；
  第二幕 `LC-0002` rev=6）；
- `BASE_URL=http://127.0.0.1:8125 bash scripts/linkage_curl.sh`：退出码 0，转录
  [`docs/linkage-curl-demo.txt`](linkage-curl-demo.txt)：种子 `LC-0001` 对比表
  main 12 胜任 / backup 6 不胜任；`GET /api/linkage-checks/LC-0001` 200
  `number_valid=true`；`POST /api/seams` 新增接缝（id=13）后再查 →
  `409 LINKAGE_CHECK_STALE`，`版本 0 → 1`，`latest_change.reason=seam_added`；
- `GET /docs` 200 且 `/openapi.json` 含全部新路径与 `linkage`/`measurements` 标签。

## 5. Docker Compose 启动与 /docs 对比路径（目标宿主）

```bash
cd /workspace
docker compose up -d --build
docker compose ps
curl http://127.0.0.1:8000/api/health
# 浏览器打开 http://127.0.0.1:8000/docs → 「linkage」标签
# 开箱即有 12 机环形联动种子（无需先调任何接口）：
curl -s -X POST http://127.0.0.1:8000/api/linkage-checks \
  -H 'Content-Type: application/json' -d '{}' | python3 -m json.tool
# 纯 curl 全流程（含按号查验与旧号失效）：
bash scripts/linkage_curl.sh
# 带 30 条断言的剧情脚本（容器外或 docker compose exec 均可）：
python3 scripts/linkage_demo.py --base-url http://127.0.0.1:8000
```

在 `/docs` 上的手动点击路径：`GET /api/consoles` 看两容量 →
`POST /api/linkage-checks`（体 `{}` 即用种子配置；可试
`{"capacity_overrides":{"backup":12}}` 看备用台放到 12 后转为胜任）→
复制 `check_no` → `GET /api/linkage-checks/LC-0001` 查验完整批次计划 →
`POST /api/seams` 随便加一条接缝 → 再 GET 旧号看到 409 `LINKAGE_CHECK_STALE`。

容器内复跑标准库 HTTP 剧情（镜像已 `COPY app scripts tests`，且运行时依赖含
fastapi/uvicorn/pydantic）：

```bash
docker compose exec dome-dispatch python scripts/linkage_demo.py --base-url http://127.0.0.1:8000
```

`scripts/selftest.sh` 的 pytest 环节需要开发依赖（`pytest`、`httpx`），
镜像 `requirements.txt` 只含运行时三件套；在装有开发依赖的宿主/venv 中
`bash scripts/selftest.sh` 已全量通过（日志见上）。`docker compose exec`
后跟 compose 服务名 `dome-dispatch`（容器名才是 `dome-light-dispatch`）。

## 6. 环境限制与余项（如实说明）

1. **本执行沙箱没有 docker/podman/containerd 等任何容器运行时二进制，无 root/sudo，
   也没有 `/var/run/docker.sock`，因此未能在本次会话实际执行
   `docker compose up --build`**（与基线交付 README 第 8 节记录的环境限制相同）。
   已完成的等价保障：`docker-compose.yml` 通过 YAML 解析并逐项核对服务/端口/环境/卷/
   健康检查；`Dockerfile` 与 `requirements.txt` 经评审，依赖区间与本机实测版本兼容；
   以与容器相同的 uvicorn 启动命令和环境变量跑通全部 HTTP 剧情与全量自测；
   `/docs`、OpenAPI、健康检查均 200。在有 Docker 且可拉取 `python:3.12-slim`/PyPI
   的目标宿主上，`docker compose up -d --build` 应直接得到第 5 节结果；首次构建需正常网络。
2. 沙箱禁止跨进程 `kill`（EPERM），自测/演示启动的两个 uvicorn（8123/8124/8125/8126）
   进程在会话内未能回收；均绑定回环地址、使用 `/tmp` 临时库，不影响交付物与结论。
3. 联动核查的批次模型假设「每台回档机只在一个批次中直切一次、批内瞬时同步无中间态」，
   与任务约定一致；未建模控台排队/换档耗时与台数外的硬件约束（容量是唯一批次规模约束）。
4. 强制同批组算法规模为 `O(k+E)`（`k≤12` 回档集、总机位 ≤32），核查为同步毫秒级
   （实测 12 环约 13–15ms，含事务与 JSON 落库）；核查单表会随使用累积，
   目前保留全部历史单作为按号查验凭据，未加留存清理策略（现场单机工具量级可忽略）。
5. 未提供自研前端页面，`/docs`（Swagger UI）即指定对比界面；所有结论字段均为结构化 JSON，
   可直接接现场大屏或脚本。
6. 机号允许跳号（≤100000），「12 台」按回档台数而非编号连续执行；
   超过 12 台回档显式 `409 RESTORE_SET_LIMIT`，不会静默截断。

## 7. 改动/新增文件清单

新增：

- `app/linkage.py` — 联动核查纯内核（合规核对、四角点约束、Kosaraju SCC、拓扑批次、容量裁定）；
- `app/linkage_demo.py` — 12 环演示场景与手工核算期望值；
- `tests/test_linkage.py` — 内核 + 穷举/随机预言机 169 项；
- `tests/test_linkage_api.py` — API/失效语义/别名 10 项；
- `scripts/linkage_demo.py` — 30 断言 HTTP 剧情脚本；
- `scripts/linkage_curl.sh` — 纯 curl /docs 等价脚本；
- `docs/linkage-check-report.md` — 本报告；
- `docs/linkage-check-demo.txt`、`docs/linkage-curl-demo.txt`、`docs/linkage-selftest-log.txt` — 实测原始日志。

修改：

- `app/config.py` — 联动上限、两控台容量、联动种子开关；版本 1.1.0；
- `app/schemas.py` — `MeasurementIn/MeasurementsBulkIn/LinkageCheckIn`；
- `app/storage.py` — 新表 `measurements/site_state/site_revision_log/linkage_checks`；
  版本推进钩子（录入/更正生效/重置）；实测 upsert；核查单事务签发/按号查验/列表；
  联动种子；`/api/state` 增 `measurements/site_revision`；重置保留核查历史并推进版本；
- `app/main.py` — `linkage`/`measurements` 路由、控台档案、OpenAPI 标签元数据与说明、
  lifespan 联动种子、根信息扩展、重置文案；
- `docker-compose.yml` — 联动种子与容量环境变量、镜像 tag 1.1.0；
- `scripts/selftest.sh` — 纳入 `tests/test_linkage.py` 与全量 `pytest tests/`、
  增加 `linkage_demo.py` 环节；
- `README.md` — 联动核查章节、API 表、实测结果与余项更新；
- `app/__init__.py` — 版本号 1.1.0。

既有功能（领单/重领/完工/更正闸门/异步 worker/并发）行为与 15 项基线测试、
16+30+11 项 HTTP 断言全部保持通过。
