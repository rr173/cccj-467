# 戏服工作室 · 布卷排料与裁单后端（Python + SQLite + HTTP）

在真正裁布之前，判断一组异形裁片能否同时排到现有布卷上，并在裁片确认、仓库补记
疵点/短裁/退卷之后，保证旧裁单只沿用仍然成立的落点、未裁部分可重新排布、已裁片
与纹样永久固定。

在此之上，`/api/rework/*` 提供**已缝戏服的换片返工**：登记部位/实物/接缝锚点与
施工通路，求解拆缝最少的返工单，逐步回报施工、中途补报问题后换备选片换单，
全程保留实绩并可重启续办（详见第 5 节）。

再之上，`/api/tour/*` 提供**巡演演出用服预约与场馆间运输**：整数业务时钟推进、
戏服按实际装配/质量/纹样核对、单程车次与容量、受理顺序优先的连续行程求解与
承诺锁定、发车装车/实到/开始分钟领用的事实链、缺口恢复与取消保段、并发串行与
重启续办；附两场共用运输、取消中途演出、上站晚到下站拒领的可复跑 HTTP 示例
（详见第 8 节）。

最上层 `/api/finance/*` 提供**承运运费分摊、账单签发、收款与原路退款**：仅实到
车次可录可更正的总运费（非负整数分），按实际装车清单与“实到后、下次实际发运前”
的实际领用两阶平分（字典序补余分）到主办方账号或剧团自担；按账号独立试算/签发
差额账单且旧账与当时依据原样可查；收款按账号+车次登记且不得超过还应收，超收按
FIFO 退回原收款凭据，回单号全局幂等；并发串行、重启可续办（详见第 9 节）。

* 纯 Python 3.11 标准库（`http.server` + `sqlite3`），无第三方依赖。
* 所有写操作在 `BEGIN IMMEDIATE` 事务中串行化；`occupancy` 表以
  `PRIMARY KEY (roll_id, x, y)`（`WITHOUT ROWID`）作为“同一格不能用两次”的
  最终约束。
* 拼缝相位按**每个对应锚点**逐一校验（横/纵周期 + 起始相位），不是只对一个角。

---

## 1. 快速开始

```bash
# 1) 启动 HTTP 后端（默认库 data/costume.db，可用 --db 或 COSTUME_DB 覆盖）
python3 costume_backend/server.py --host 127.0.0.1 --port 8791
#   启动后打印: READY 8791

# 2) 另开终端：跑端到端本地例子（自动拉起自己的服务器 + 临时库，50 项断言）
python3 examples/walkthrough.py

# 3) 并发安全检查（6 单抢同一格 + 12 轮疵点/认领竞态，真实 HTTP 线程）
python3 examples/concurrency_check.py

# 4) 规则单元测试（9 个裁单用例，进程内 service 层 + 临时 SQLite）
python3 tests/test_backend.py

# 5) 换片返工端到端例子（已缝戏服登记 → 最少拆缝返工单 → 逐步回报 →
#    施工中补报问题 → 换备选片换单 → 并发/幂等/重启续办，75 项断言）
python3 examples/rework_walkthrough.py
#    或一键：bash run_rework_demo.sh

# 6) 巡演演出用服预约端到端例子（两场共用运输 → 取消中途演出+重启续办 →
#    上站晚到下一站拒领+缺口恢复 → 真实 HTTP 并发，82 项断言）
python3 examples/tour_walkthrough.py
#    或一键：bash run_tour_demo.sh

# 7) 巡演预约规则单元测试（19 个用例：连续行程/半开边界/优先级保兑/容量/
#    晚到断链恢复/取消保段/质量锁承诺/重启/并发抢车与并发装车）
python3 tests/test_tour.py
# 8) 承运运费分摊/账单/收款/原路退款规则单元测试（26 个用例：两阶平分补余/
#    半开始领用窗口/账号与运费更正差额账/收款上限/FIFO 原路退款/重启/并发）
python3 tests/test_finance.py
#    或一次跑全部 76 个测试（裁料 9 + 返工 22 + 巡演 19 + 财务 26）
python3 -m unittest discover -s tests
```

一键跑承运运费端到端演示（同车运费分给不同主办方 → 签发收款 →
后续领用/费用更正后从原收款原路退款并查回旧账单）：

```bash
bash run_finance_demo.sh
```

一键跑原有裁料演示：

```bash
bash run_demo.sh
```

> 例子与并发脚本都会自己 `spawn` 一个使用全新临时数据库的服务器，跑完即停，
> 可重复执行、互不污染。设置 `COSTUME_WALK_KEEPDB=1`（返工例子用
> `COSTUME_RW_KEEPDB=1`、巡演例子用 `COSTUME_TOUR_KEEPDB=1`、
> 财务例子用 `COSTUME_FIN_KEEPDB=1`）可保留演示数据库与日志。

健康检查：

```bash
curl -s http://127.0.0.1:8791/api/health | python3 -m json.tool
```

---

## 2. 本地例子覆盖的完整剧情（`examples/walkthrough.py`）

数据刻意做成“容量紧张 + 两种以上相位”，全部通过 HTTP 走完：

| 步骤 | 动作 | 系统行为 / 断言 |
|---|---|---|
| 1 | 登记 R1-A `10×14`、周期 `8×8`、起始相位 `(0,0)`；R2-B 同周期、相位 `(4,0)`；后续补 R3-C 相位 `(2,2)` | 每卷按整数网格登记可用区域、周期、相位 |
| 2 | 版师提交左右前片 `FL/FR`：7 格异形占用、允许 `0°/180°`、`side=left/right`、`CF` 缝 3 个有序锚点 | 锚点用 `(seam, seq)` 声明对应关系与穿着对接顺序 |
| 3 | 旧裁单 O0/O2 各用 `BLOCK10`(10×10) 在 R1/R2 的 `(0,0)` 落点并**按片确认** | 多件戏服共用卷；已裁 100 格/卷永久占用，网格图显示 `A` |
| 4 | 新单 O1 下单 FL+FR，`POST /api/orders/{id}/plan` 自动排料 | 求解器给出 **FL→R1(0,10)、FR→R2(6,10)** 的跨卷方案；3 个锚点相位签名全部为 `[8,8,2,2]/[8,8,2,3]/[8,8,2,4]`（R2 的 `(4,0)` 起始相位被偏移补偿） |
| 5 | 裁剪师 `POST /api/items/{fr_id}/confirm` 确认 FR（重复确认幂等） | R2 上的 FR 实际裁下，其锚点相位从此固定，成为续裁硬约束 |
| 6 | 仓库 `POST /api/rolls/R1/defects` 补记一处疵点，单元格恰好是 FL 的未裁落点 | 该 `planned` 落点自动置 `invalid`、删除 occupancy、FL 回到 `unplaced`；旧落点留历史；已裁 FR 不受影响 |
| 7 | `GET /api/orders/3` 查单 + 再次 `POST .../plan` | 查单返回**实际裁片 FR**、**可继续计划（空）**、**缺料约束**；续裁返回 `422 no_feasible_plan`：38 个几何候选但 0 个能同时满足 3 个锚点锁；诊断逐卷列出遮挡统计与补布周期 `8×8` 建议 |
| 8 | 登记补布卷 R3-C（`12×14`，相位 `(2,2)`）后再次 plan | FL 落到 R3-C `(6,0)`，三个锚点签名与已裁 FR 完全一致（跨 R2/R3 两种相位卷） |
| 9 | 按片确认 FL → 裁单 `completed`；最终查单审计 3 个锚点全 `matched=true` | 实际裁片来自 `['R2-B','R3-C']`，R1 疵点区未被复用；事件流含 `defect_reported/plan_failed/order_planned/...` |

最近一次运行结果：**walkthrough 50/50 断言通过；rework_walkthrough 75/75 断言通过
（含 4 线程并发同一装片步恰好 1 次执行 + 3 次幂等重放、服务器重启后续办）；
tour_walkthrough 82/82 断言通过（两场共用运输一车一件聚合两预约、取消中场后保住
末场链并重启续办、上站晚到导致下站 409 拒领并经晚到实到+替补车恢复、6 并发预约
抢 1 容量恰好 1 成功、2 线程并发装车恰好 1 执行）；
concurrency 全部通过
（6 抢 1 恰好 1 成功；12 轮竞态中 9 轮“先认领后疵点→自动作废”、3 轮“先疵点后认领→409”，
两种合法串行顺序都出现，零不变量违规）；unittest 50/50 通过（裁料 9 + 换片返工 22 + 巡演 19）。**

---

## 3. 领域规则如何落地

### 3.1 整数网格与布卷登记

* `rolls(width, length, warp_axis, repeat_x, repeat_y, phase_x, phase_y, region_json)`：
  网格坐标 `(x,y)`，`x` 为横向列（纬向）、`y` 为纵向行；`warp_axis` 登记经向沿
  哪个网格轴（`'y'` 默认，即经向沿布卷长度方向；`'x'` 表示经向沿幅宽方向），
  裁片允许朝向由 `pieces.orientations` 与该经向约定共同约束。
* `region_json` 是半开矩形列表 `[[x0,y0,x1,y1), ...]`，默认整卷；不在任何矩形内的
  格在排料时视为 blocked（网格图中显示为空格）。
* 疵点 `defects` 与短裁 `short_cuts` 都会展开写入统一的 `blocked_cells` 台账
  `(roll_id,x,y,kind,ref_id)`，排料候选逐格排除。
* 短裁支持 `{"y_from": k}`（`y>=k` 的尾部记为短裁不可用）或 `{"rect":[...]}` /
  `{"cells":[...]}`。

### 3.2 裁片、朝向、左右件与拼缝锚点

`pieces`：

```json
{
  "code": "FL", "name": "左前片", "side": "left", "pair_group": "CF-PAIR",
  "cells": [[1,0],[2,0],[0,1],[1,1],[2,1],[0,2],[1,2]],
  "orientations": [0, 180],
  "anchors": [
    {"id": "fl-cf-1", "x": 2, "y": 0, "seam": "CF", "seq": 1},
    {"id": "fl-cf-2", "x": 2, "y": 1, "seam": "CF", "seq": 2},
    {"id": "fl-cf-3", "x": 2, "y": 2, "seam": "CF", "seq": 3}
  ]
}
```

* `cells` 为局部整数格，归一化到 `min=0`；朝向支持 `0/90/180/270`，按包围盒做
  顺时针格点旋转（`layout.transform_xy`），锚点与占用格使用**同一变换**，保证锚点
  不会与裁片错位。
* `side=left|right` 与 `pair_group` 登记左右配对（演示中 FL/FR 为互为镜像的异形片）。
* 接缝在穿着时按相同顺序对接：同一 `seam` 代码下相同 `seq` 的锚点互为对应点。
  一个缝组可以有多个成员（如三片共缝），组内所有已落点锚点必须同相。

### 3.3 纹样相位（多锚点一致性）

布卷在格 `(x,y)` 的相位签名：

```
sig = (repeat_x, repeat_y, (x + phase_x) mod repeat_x,
                            (y + phase_y) mod repeat_y)
```

两个对应锚点的 `sig` 必须**四元组完全相等**（周期不同则纹样本身不同，不可能配套）。
由于排料偏移 `(ox,oy)` 对一片的所有锚点是同一个平移，求解器在候选生成时就算出每个
候选的全部锚点签名，并在回溯搜索中对**每一条缝锁**做相等性过滤 —— 只对齐一个角的
候选会在其余锚点上被淘汰（`tests/test_backend.py::test_phase_requires_all_anchors_not_just_one_corner`
专门构造了“`CF#1` 同相但 `CF#2` 错位”的反例并断言 `409 phase_mismatch`）。

### 3.4 排布求解器（`costume_backend/layout.py`）

1. 载入所有 `active` 卷的 blocked（区域外+疵点+短裁）与 occupancy（所有活跃落点）。
2. 对每个待排项枚举：允许朝向 × 每卷 × 每个行主序偏移；只保留占用格全部空闲的候选，
   并计算候选的锚点相位表。
3. 以缝组构建约束；把裁单内**已有活跃落点**（已确认或仍有效的计划落点）作为固定赋值。
4. 回溯 CSP：MRV 选变量（兼容候选最少者优先），候选按
   `(roll_id, orientation, oy, ox)` 确定性排序；每条候选检查
   跨片格子不重叠（按 `(roll_id,x,y)` 比较，不同卷的同坐标不冲突）与全部缝锁相位。
5. 成功则在同一事务写入 `placements + occupancy` 并更新 item/order 状态；
   失败则对每个待排项输出 `diagnose_item`：几何候选数、**同时满足全部锚点锁**的
   候选数、每个固定配套锚点的 `required_sig`、逐卷偏移位置/被遮挡数/空闲格数，
   以及 `need_fabric`（最小占地、所需周期、中文补布提示）。

求解是“整单未排部分原子成功或全部不排”；不会只排一半。

### 3.5 生命周期与“剪过的区域永不回来”

```
order_items.status:   unplaced ──plan/assign──▶ planned ──confirm──▶ confirmed
                          ▲                          │
                          │ 疵点/短裁/退卷命中        │ 裁剪师按片确认
                          └── 仅 planned 落点作废 ◀──┘
confirmed 片被明确判定 unusable (judge):
   placement.status = rejected（行与 occupancy 全部保留）
   item 回到 unplaced ──▶ 可重新 plan 出 Replacement 落点
```

* 疵点/短裁命中 **planned** 落点：`placements.status='invalid'`、删除其
  `occupancy`（没剪过，格子释放）、item 回 `unplaced`。
* 命中 **confirmed** 落点：**不动 occupancy、不回滚**，只把 placement 标记
  `flag='defect_overlap'` 并在查单中列出；该片可继续使用（相位仍是配套基准），
  或经 `POST /api/placements/{id}/judge {"verdict":"unusable"}` 明确判为无法配套，
  之后才允许为同一裁片项重排（旧裁片与旧格子仍在账）。
* 退卷 `POST /api/rolls/{id}/return`：卷上存在任何 `confirmed` 落点时返回
  `409 roll_has_cut_pieces`（只能退“尚未剪的卷”）；否则卷置 `returned`，其所有
  planned 落点作废释放，求解器永久排除该卷。
* 旧裁单续排时，已有 `planned/confirmed` 落点一律作为固定约束，不会被自动挪走；
  只有失效释放后的 `unplaced` 项参与重排 —— 即“旧裁单只能继续使用仍成立的落点”。

### 3.6 并发安全

* 每个 HTTP 请求一个 SQLite 连接；所有变更工作流包在 `BEGIN IMMEDIATE` 事务里，
  写锁在事务开始即取得，配合 `busy_timeout=20s`，并发写按提交顺序串行。
* `occupancy` 主键 `(roll_id,x,y)` 是物理兜底：即使业务检查有漏，重复插入也会
  以 `IntegrityError` 失败（当前业务层在事务内先查后插，竞态下直接返回 409）。
* 疵点补记与认领在同一类串行事务内完成“插入 blocked → 找出相交活跃落点 →
  作废/标记”，因此竞态只有两种合法结局（先疵后认领被拒 / 先认领后疵点则落点作废），
  由 `examples/concurrency_check.py` 以 12 轮真实线程验证。

---

## 4. HTTP API

基址默认 `http://127.0.0.1:8791`，请求/响应均为 JSON（`Content-Type: application/json`）。
错误体：`{"error":"<code>","message":"...","details":{...}}`，状态码
`400/404/409/422/500`。

### 系统

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/health` | 健康检查 + 库统计 |
| GET | `/api/stats` | 各表计数 |
| GET | `/api/events?limit=100` | 审计事件流（倒序） |

### 布卷

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/rolls` | 卷列表（含 blocked/occupied/confirmed 计数） |
| POST | `/api/rolls` | 登记卷：`code,name,width,length,warp_axis('x'|'y',默认'y'),repeat_x,repeat_y,phase_x,phase_y,region_rects?` |
| GET | `/api/rolls/{id}` | 卷详情（含疵点、短裁记录） |
| GET | `/api/rolls/{id}/grid` | 整数网格逐格状态 + ASCII 图 + 落点字母图例 |
| POST | `/api/rolls/{id}/defects` | 补记疵点：`{cells:[[x,y]...]}` 或 `{rect:[x0,y0,x1,y1]}` + `note,reporter`；返回 `invalidated` 与 `affected_confirmed` |
| POST | `/api/rolls/{id}/short-cuts` | 登记短裁：`{y_from}` 或 `{rect}` 或 `{cells}` |
| POST | `/api/rolls/{id}/return` | 退回未剪卷（有已裁片则 409） |

### 裁片模板

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/pieces` | 裁片列表 |
| POST | `/api/pieces` | 登记裁片（字段见 3.2） |
| GET | `/api/pieces/{id}` | 裁片详情 |

### 裁单

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/orders` | 裁单列表（含各状态项计数） |
| POST | `/api/orders` | 下单：`{code?,costume_name?,note?,items:[{piece_id|piece_code,qty?,side?}],auto_plan?}`；`auto_plan:true` 时立即排料，若缺料返回 422 + `details.shortages`，裁单仍保留为 `open` |
| GET | `/api/orders/{id}` | **查单**：`order / items(含 current_placement 与 history) / cut_pieces / active_plan / seam_checks / shortages / summary / can_continue` |
| POST | `/api/orders/{id}/plan` | 自动排布所有 `unplaced` 项（联合相位 CSP）；成功 200 `{ok,placements}`，无解 422 `{error:"no_feasible_plan",details:{shortages:[...]}}` |
| POST | `/api/orders/{id}/placements` | 版师显式落点：`{assignments:[{item_id,roll_id,orientation,ox,oy,mirror?}]}`；逐项校验边界/可用区/疵点/占用/朝向白名单/同单全部锚点相位（含本批互查） |
| POST | `/api/items/{item_id}/confirm` | 裁剪师按片确认 `{cutter?}`；重复确认返回 `already_confirmed:true` |
| POST | `/api/placements/{placement_id}/judge` | 对已裁片判定 `{verdict:"usable"|"unusable",note?}`；unusable 触发补裁流程 |

### 查单响应关键字段示例（缺料时）

```json
{
  "order": {"id": 3, "code": "O1-NEW", "status": "open"},
  "summary": {"total": 2, "confirmed": 1, "planned": 0, "unplaced": 1},
  "cut_pieces": [{"instance_code": "O1-NEW-02", "piece_code": "FR",
                  "roll_code": "R2-B", "offset": [6, 10],
                  "anchor_sigs": {"CF#1": [8,8,2,2], ...}, "cutter": "张裁剪"}],
  "active_plan": [],
  "seam_checks": [{"anchor_key": "CF#1", "phase_matched": false,
                   "members": [{"instance_code": "O1-NEW-01", "sig": null},
                               {"instance_code": "O1-NEW-02", "sig": [8,8,2,2]}]}],
  "shortages": [{
    "piece_code": "FL", "reason": "phase_lock",
    "space_feasible_candidates": 38, "phase_feasible_candidates": 0,
    "seam_locks": [{"anchor_key": "CF#1", "mate_roll_code": "R2-B",
                    "required_sig": [8,8,2,2]}],
    "rolls_checked": [{"roll_code": "R1-A", "offset_positions": 192,
                       "positions_blocked_by_cells": 170, "free_cells": 33}],
    "need_fabric": {"required_repeat": [[8,8]], "min_width": 3, "min_length": 3,
                    "hint": "需要新布卷：网格至少 3x3……周期需与已裁锚点一致，周期 [(8, 8)]……"}}]
}
```

---

## 5. 换片返工：已缝戏服的拆缝 / 取片 / 装片 / 复缝工单

戏服已经缝成后发现部件必须换掉时，本模块在同一 HTTP 后端上增加一条完整返工链：
先把**实际已缝好的戏服**（部位模板、在装的**实物编号**、已缝合接缝与配对锚点、
内缝的多条施工通路）登记入账；缝纫师指定必须换的部位与备选已裁片；后端算出
**从当前状态起拆缝动作最少**、且全部锚点纹样联立匹配的返工单；缝纫师按步回报
实际施工，中途可补报问题并**换单**改用另一块已裁片，实绩与已拆接缝全部保留。

* 纯标准库、同一 SQLite 库；新表全部 `rw_` 前缀，`init_db` 用
  `CREATE TABLE IF NOT EXISTS` 自动为旧库补表，重启即可续办。
* 实物一律按**裁剪时生成的实物编号**（`rw_cut_pieces.code`）识别，不读裁片项的
  `current_placement` 落点猜测；也可从已确认裁片落点快照导入
  （`POST /api/rework/cut-pieces/import-placement`）。
* 返工流程**从不写 `occupancy`**：取片、返工失败、换单都不释放已裁耗用的布卷格。
* 全部写操作在 `BEGIN IMMEDIATE` 事务内串行；`rw_parts.installed_code` 上的
  部分唯一索引是“同一实物不能装两个部位”的最终兜底。

### 5.1 领域模型与硬规则

```
rw_costumes  一件已缝好戏服（code 唯一）
├── rw_parts   部位 code -> 裁片模板 pieces.code + 当前实装实物 installed_code
├── rw_seams   接缝 code 连接 part_a/part_b；state=sewn|open；removable=0 本次不可拆
│   └── rw_anchor_pairs  (seam_id, seq)：两侧按穿着顺序配对的模板锚点
│                          a_anchor_seam/a_anchor_seq ↔ b_anchor_seam/b_anchor_seq
└── rw_pathways → rw_pathway_requires
              内缝的可替代施工通路；每条通路是“必须全部打开”的外缝列表（与是 AND）
rw_cut_pieces 实物裁片台账：code(实物编号) + piece_code + status
              cut | defect_pending(疵点待裁剪端判定) | scrapped(已判废)
              + anchor_sigs {"SEAM#seq":[rx,ry,px,py]} 实裁纹样签名（裁剪时固定）
rw_rounds → rw_round_targets  返工轮次 + 指定换件部位 + 开工原件编号（本轮原件禁复用）
rw_orders    返工单（effective | superseded | completed），轮次内可多张（换单）
└── rw_actions  有序动作：unpick_seam | remove_piece | install_piece | resew_seam
                status=pending|done，report_id 幂等号，result_json 原结果
```

落地的硬规则：

1. **登记即核对**：部位的 `piece_code` 必须是已登记裁片模板；`instance_code` 必须在
   实物台账且模板一致、状态 `cut`、未装在任何部位；每条锚点对在两侧实物上都要有
   实裁签名且四元组相等，否则 `422 registered_pattern_mismatch`，戏服不予登记。
2. **通路**：通路引用的缝必须存在；要求打开的缝不能是本次 `removable=0`；
   依赖边 `缝 -> 前提缝` 的并集不能成环（DFS 检环，`400 pathway_cycle`）。
3. **拆缝可达性**：无通路要求的缝可直接拆；有通路的缝，拆（以及复）时必须存在
   一条通路，其全部前提缝当前 `open`（任一通路满足即可）。本次标不可拆的缝
   任何时候都不能打开。
4. **换件前后的缝状态**：取下或装上某部位前，所有涉及该部位的缝必须 `open`；
   复缝时两端部位都必须已有实物，且该缝全部锚点对的实裁签名相等。
5. **候选资格**：未在实物台账（尚未实裁/编号无效）、`scrapped`（已判废）、
   `defect_pending`（有待判定疵点）、当前仍装在本戏服或其它戏服部位的实物，
   都不能作为新装片；本轮开工原件（含已取下的）不能再选为本轮替换。
6. **联立选片**：每个指定部位从其候选清单选一块；所有接缝锚点对（替换片↔保留片、
   替换片↔替换片）必须同相；同一实物不能被两个部位选中（CSP + 全局安装唯一索引）。
7. **最少拆缝**：从**工单创建/换单时的实际状态**出发，枚举所有通路选择组合，
   求“需要新拆的当前 `sewn` 缝数”最小值（已 `open` 的缝不计拆缝动作）；
   同数方案按 `(拆缝集合, 通路选择)` 确定性并列任选。动作排序保证前提外缝先拆、
   里缝先复、外通路缝最后复。
8. **原子发布**：求解在写库前完成；任何阻碍都返回 `422 no_rework_plan` +
   结构化 `blockers`，不创建轮次/工单/动作（不发布半张返工单）。

### 5.2 登记一件已缝好戏服（请求体）

```json
POST /api/rework/costumes
{
  "code": "CW-FENGPAO", "name": "《凤袍》已缝成戏服",
  "parts": [
    {"code": "OUTER",  "name": "外层衣身", "piece_code": "RW-OUTER",  "instance_code": "RW-OUT-1"},
    {"code": "LINING", "name": "里衬",     "piece_code": "RW-LINING", "instance_code": "RW-LIN-ORIG"},
    {"code": "CUFF",   "name": "左袖口",   "piece_code": "RW-CUFF",   "instance_code": "RW-CUFF-1"},
    {"code": "HEM",    "name": "下摆贴边", "piece_code": "RW-HEM",    "instance_code": "RW-HEM-1"}
  ],
  "seams": [
    {"code": "CUFF-L", "name": "左袖口缝(外缝)", "a": "CUFF", "b": "OUTER",
     "anchors": [{"seq": 1, "a": {"seam": "CUFF-L", "seq": 1}, "b": {"seam": "CUFF-L", "seq": 1}},
                 {"seq": 2, "a": {"seam": "CUFF-L", "seq": 2}, "b": {"seam": "CUFF-L", "seq": 2}}]},
    {"code": "HEM", "name": "下摆缝(外缝)", "a": "HEM", "b": "OUTER",
     "anchors": [{"seq": 1, "a": {"seam": "HEM", "seq": 1}, "b": {"seam": "HEM", "seq": 1}},
                 {"seq": 2, "a": {"seam": "HEM", "seq": 2}, "b": {"seam": "HEM", "seq": 2}}]},
    {"code": "LIN-SIDE", "name": "里侧缝(内缝)", "a": "LINING", "b": "OUTER",
     "anchors": [
       {"seq": 1, "a": {"seam": "LIN-SIDE", "seq": 1}, "b": {"seam": "LIN-SIDE", "seq": 1}},
       {"seq": 2, "a": {"seam": "LIN-SIDE", "seq": 2}, "b": {"seam": "LIN-SIDE", "seq": 2}},
       {"seq": 3, "a": {"seam": "LIN-SIDE", "seq": 3}, "b": {"seam": "LIN-SIDE", "seq": 3}}]},
    {"code": "LIN-HEM", "name": "里摆缝(内缝)", "a": "LINING", "b": "HEM",
     "anchors": [{"seq": 1, "a": {"seam": "LIN-HEM", "seq": 1}, "b": {"seam": "LIN-HEM", "seq": 1}}]}
  ],
  "pathways": [
    {"seam": "LIN-SIDE", "routes": [["CUFF-L"], ["HEM"]],
     "labels": ["从袖口进入：先拆 CUFF-L", "从下摆进入：先拆 HEM"]},
    {"seam": "LIN-HEM", "routes": [["HEM"]], "labels": ["从下摆进入：先拆 HEM"]}
  ]
}
```

上例中换里衬 `LINING` 必须打开其两条接缝 `LIN-SIDE`、`LIN-HEM`；而打开它们需要
先开通路外缝。最优解选 **HEM 通路**：只拆 `HEM → LIN-HEM → LIN-SIDE` 共 **3 次**
拆缝；走 CUFF-L 通路则还要拆 HEM（`LIN-HEM` 只认 HEM 通路），共 4 次。
`GET /api/rework/costumes/CW-FENGPAO` 返回每个缝的 `state`、每条通路的
`all_open/satisfied_route`、每对锚点的实时 `matched`，以及 `work_state`
（生效工单的当前实装 / 已拆缝 / 剩余动作 / 阻塞）。

### 5.3 下单、逐步回报、换单与完工

```bash
B=http://127.0.0.1:8791

# 1) 缝纫师指定换件部位 + 供选择的已裁片编号（编号必须来自实物台账）
curl -s -X POST $B/api/rework/orders -H 'Content-Type: application/json' -d '{
  "costume_code": "CW-FENGPAO", "code": "RW-001",
  "targets": [{"part": "LINING", "candidates": ["RW-LIN-B", "RW-LIN-C", "RW-LIN-D"]}]
}' | python3 -m json.tool
#   201：order(含 plan.unpick_seams/assignment/candidate_evaluation) + actions[8]
#   422 no_rework_plan：details.blockers 逐条说明阻碍，且库中无此单

# 2) 缝纫师按 seq 逐步回报（只有当前第一个 pending 动作可报；跳步 409）
curl -s -X POST $B/api/rework/orders/1/actions/1/complete \
  -H 'Content-Type: application/json' \
  -d '{"reporter":"周师傅","report_id":"rw1-1","note":"拆开 HEM 下摆缝"}'
#   返回 {"ok":true,"replayed":false,"report":{...原结果...},"order_detail":{...}}
#   同一成功回报重送（同 report_id 或重复 POST 同一已完成步）-> replayed:true + 原结果，不再执行

# 3) 施工中补报在装替换片的问题（例如装完 RW-LIN-B 后发现疵点）
curl -s -X POST $B/api/rework/cut-pieces/RW-LIN-B/defects \
  -H 'Content-Type: application/json' -d '{"note":"装后对光发现纬疵","reporter":"周师傅"}'
#   -> RW-LIN-B status=defect_pending
# 此时回报下一步复缝会被预检拒绝：
curl -s -X POST $B/api/rework/orders/1/actions/6/complete \
  -H 'Content-Type: application/json' -d '{"reporter":"周师傅"}'
#   409 rework_continuation_blocked，details.blockers=[installed_piece_unavailable ...]
#   已完成的 5 步实绩与三条 open 接缝原样保留；GET /api/rework/orders/1 可查 blockers

# 4) 换单：部位集合不变，改用新备选 RW-LIN-C，从“实际状态”重排
curl -s -X POST $B/api/rework/rounds/1/reissue \
  -H 'Content-Type: application/json' \
  -d '{"code":"RW-002","targets":[{"part":"LINING","candidates":["RW-LIN-C"]}]}'
#   旧单 RW-001 -> superseded（5/8 实绩保留，未办 3 步再报 -> 409 order_not_effective）
#   新单 RW-002 动作：remove_piece LINING=RW-LIN-B（不可用片仍占部位，先实际取下）
#                   -> install_piece LINING=RW-LIN-C
#                   -> resew LIN-HEM / LIN-SIDE / HEM（unpick_count=0，缝都已开）
#   换单请求若改动部位集合 -> 400 reissue_targets_changed；规划无解 -> 422 且旧单仍有效

# 5) 继续逐步回报 RW-002 的 5 个动作；最后一步成功后后端自动做终检：
#    全部动作 done + 所有部位有可用实物 + 无同实物双装 + 所有缝 sewn + 锚点全匹配
#    -> order=completed、round=completed、costume=reworked
curl -s $B/api/rework/orders/2 | python3 -m json.tool   # 查 当前实装/已拆缝/剩余动作/阻塞/完成态
```

并发与重启：

* 每个回报事务 `BEGIN IMMEDIATE` 串行；同一动作的并发回报只有一个真正执行，
  其余在锁后看到 `done` 并返回原结果（例子用 4 线程验证“1 执行 + 3 重放”）。
* 所有状态在 SQLite；重启服务器（同一 `--db`）后 `GET /api/rework/orders/{id}`
  仍能看到进度与剩余动作，可直接续办（例子在 RW-002 装片后重启并办完复缝）。
* 只有**所有指定换件与复缝都实际完成、在装片均 `cut` 且纹样匹配**时，
  `completed=true`；任何一步的终检失败都会回滚该步并给出 `rework_final_invalid`。

### 5.4 换片返工 HTTP API 一览

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/rework/cut-pieces` | 登记实物裁片 `{code,piece_code,anchor_sigs,note?}`（裁剪实物编号台账） |
| GET | `/api/rework/cut-pieces` | 实物台账列表（含 `installed_at` 所在戏服/部位） |
| GET | `/api/rework/cut-pieces/{code}` | 实物详情（含判定/疵点日志与当前安装位置） |
| POST | `/api/rework/cut-pieces/import-placement` | 从已确认裁单落点快照实物 `{code, placement_id?}` 或 `{code, instance_code?}`；带 `defect_overlap` 未判定的落点自动记 `defect_pending` |
| POST | `/api/rework/cut-pieces/{code}/defects` | 补报疵点 → `defect_pending`（不能再作新装片） |
| POST | `/api/rework/cut-pieces/{code}/judge` | 裁剪端判定 `{verdict:"usable"\|"unusable"}` → `cut` / `scrapped` |
| POST | `/api/rework/costumes` | 登记已缝好戏服（部位/实物/接缝锚点/通路，全部核对）→ 201 详情 |
| GET | `/api/rework/costumes` | 戏服列表（部位/缝/开缝计数/生效工单） |
| GET | `/api/rework/costumes/{code-or-id}` | 戏服全图 + 每缝实时通路可达/锚点匹配 + `work_state` |
| POST | `/api/rework/orders` | 首张返工单 `{costume_code\|costume_id, code?, targets:[{part,candidates[]}]}`；成功 201，无解 422 `no_rework_plan`+`blockers` |
| GET | `/api/rework/orders` | 返工单列表（含 done/total 进度） |
| GET | `/api/rework/orders/{id}` | 工单详情：`order/round_targets/actions/state/remaining_actions/blockers/progress/completed` |
| POST | `/api/rework/orders/{id}/actions/{seq}/complete` | 逐步回报 `{report_id?,reporter?,note?}`；别名 `/steps/{seq}/complete`；重送已完成步返回 `replayed:true` 原结果 |
| GET | `/api/rework/rounds/{id}` | 返工轮次 + 指定部位/原件 + 轮内全部工单 |
| POST | `/api/rework/rounds/{id}/reissue` | 换单（部位集合不变、新备选清单），从实际状态重排；旧生效单置 `superseded` |

错误体仍为 `{"error","message","details"}`；返工域特有错误码包括
`pathway_cycle`、`pathway_requires_locked_seam`、`registered_pattern_mismatch`、
`part_piece_mismatch`、`cut_piece_not_registered`、`no_rework_plan`、
`active_rework_exists`、`order_not_effective`、`step_out_of_order`、
`rework_continuation_blocked`、`seam_locked`、`pathway_not_open`、
`seams_not_open_for_part`、`replacement_unavailable`、`resew_pattern_mismatch`、
`duplicate_report_id` 等（状态码 400/404/409/422）。所有关键动作同时写入全局
审计事件流（`rw_costume_registered`、`rw_order_published`、`rw_order_reissued`、
`rw_step_blocked`、`rw_*_done`、`rw_order_completed` 等，见 `GET /api/events`）。

### 5.5 可运行的本地例子与测试

* `python3 examples/rework_walkthrough.py`（或 `bash run_rework_demo.sh`）：
  自动拉起临时库 + 临时端口的真实服务器，75 项 HTTP 断言完整演示——
  成环通路 400、登记纹样核对、无解不发单、**3 拆最少方案（先拆外缝 HEM 才能换
  里衬）**、跳步拒绝、幂等重放、**装片后补报疵点→下一步被拒→保留 5 步实绩→
  换 RW-LIN-C 换单（0 新拆缝、取下占部位的不可用 B）→4 线程并发同一装片步
  1 执行 3 重放→重启续办→完工终检**。
* `python3 tests/test_rework.py`：22 个进程内规则用例（含双目标联立 CSP、
  同一实物禁选两次、跨片纹样冲突、重启持久化、并发回报、布卷格不释放、
  裁点导入桥）。

---

## 6. 目录结构

```
/workspace
├── costume_backend/
│   ├── db.py        # SQLite schema、连接、IMMEDIATE 事务、JSON 辅助（含 rw_* 返工表、tr_* 巡演表）
│   ├── layout.py    # 网格变换、相位签名、候选枚举、CSP 求解、缺料诊断
│   ├── service.py   # 全部裁料业务工作流与事务（卷/片/单/确认/疵点/短裁/退卷/判定）
│   ├── rework.py    # 换片返工：戏服登记核对、通路环/最少拆缝优化、联立选片 CSP、
│   │                #   返工单发布、逐步回报守卫、换单、幂等/并发/终检
│   ├── tour_plan.py # 巡演：业务时钟上下文、实际保管位置、连续行程枚举、
│   │                #   受理顺序字典序优先 CSP（容量按不同戏服计数）与缺口诊断
│   ├── tour.py      # 巡演用服预约：场馆/戏服装配质量登记、时钟推进、车次登记/
│   │                #   改接驳/装车/实到、预约受理/取消/领用、查询视图与总览
│   ├── finance.py   # 承运运费：仅实到车次录/更正运费、两阶平分补余分摊、
│   │                #   按账号试算/差额账单、收款上限与 FIFO 原路退款、幂等/并发/重启
│   └── server.py    # stdlib ThreadingHTTPServer 路由与 JSON 序列化（/api/rework/*、/api/tour/*、/api/finance/*）
├── examples/
│   ├── walkthrough.py         # 裁料端到端例子（下单→确认→疵点→缺料→续裁，50 断言）
│   ├── rework_walkthrough.py  # 换片返工端到端 HTTP 例子（75 断言：最少拆缝/换单/并发/重启）
│   ├── tour_walkthrough.py   # 巡演用服端到端 HTTP 例子（82 断言：共用运输/取消保段/
│   │                         #   晚到断链拒领与恢复/重启续办/HTTP 并发）
│   ├── finance_walkthrough.py # 承运运费端到端 HTTP 例子（68 断言：同车分摊不同主办方/
│   │                         #   差额账单/部分收款/FIFO 原路分次退款/重启续办）
│   └── concurrency_check.py   # HTTP 并发认领 + 疵点竞态检查
├── tests/
│   ├── test_backend.py  # 9 个裁料规则测试（相位全锚点/朝向/区域/短裁/退卷/判废补裁/...）
│   ├── test_rework.py   # 22 个换片返工规则测试（通路/最少拆缝/联立选片/换单/并发/重启...）
│   ├── test_tour.py     # 19 个巡演规则测试（连续行程/半开边界/优先保兑/容量/晚到恢复/
│   │                    #   取消保段/质量锁承诺/重启/并发抢车与并发装车）
│   └── test_finance.py  # 26 个运费财务规则测试（两阶补余/半开窗口/差额账/收款上限/
│                        #   FIFO 原路退款/跨车隔离/重启/并发签发与并发收款）
├── run_demo.sh          # 一键跑裁料演示
├── run_rework_demo.sh   # 一键跑换片返工演示
├── run_tour_demo.sh     # 一键跑巡演用服演示
├── run_finance_demo.sh  # 一键跑承运运费/账单/收款/退款演示
└── README.md
```

数据库文件默认 `data/costume.db`（WAL 模式）；也可用 `--db` 或环境变量
`COSTUME_DB` 指定。例子与测试一律使用 `tempfile` 下的全新库。

## 7. 设计取舍与边界

* 网格以“格”为最小单位（整数坐标），与题目“按整数网格登记”一致；矩形/格点均为
  半开区间语义。
* 自动排料是确定性的首个可行解（候选排序固定），目标是“找到可拼方案”而非最小用布；
  显式落点接口留给版师/CAD 下发确定方案，后端负责全部硬约束校验。
* 相位相等采用“周期 + 归一化余数”四元组精确相等；若实际工艺允许同周期不同起始相位
  通过偏移对齐，求解器会自动搜索偏移；周期不同直接判为不可配套。
* 服务仅依赖标准库，便于在无外网/无 pip 的工作室机器上直接运行。

---

## 8. 巡演演出用服预约（`/api/tour/*`）

巡演剧组用同一件戏服连跑几个场馆时，舞监要确认某场由哪件戏服供用、库管要知道
该装哪辆车、场馆只能在**实物确实到场且可穿**时领用。本模块在同一 HTTP 后端、
同一 SQLite 库上新增一条完整链路：整数业务时钟 → 戏服实际装配/质量核对 →
场馆间单程车次 → 受理顺序优先的连续行程求解与承诺锁定 → 发车装车/实到/开始分钟
领用的现场事实办理 → 缺口展示与随事实恢复 → 取消与联动改排 → 并发串行与重启续办。

* 纯标准库；新表全部 `tr_` 前缀，`init_db` 用 `CREATE TABLE IF NOT EXISTS`
  自动为旧库补表；与裁料/返工表互不写对方台账。
* 所有写操作在 `BEGIN IMMEDIATE` 事务内串行；`tr_truck_loads` 的
  `UNIQUE(truck_id, costume_code)`、`tr_costume_parts.item_code` 唯一索引、
  车次 `load_report_id` 部分唯一索引是物理兜底。
* 时间一律是**整数业务分钟**，单行时钟表 `tr_clock` 维护；只有调度员
  `POST /api/tour/clock/advance` 能向前推进；装车/实到/领用都取当前分钟，
  客户端不能上报操作时间。

### 8.1 角色与对象

| 角色 | 动作 |
|---|---|
| 舞监 | 登记场馆/戏服装配，提交预约（场馆、`[start,end)` 区间、可接受戏服编号），取消未领用预约；查询承诺戏服与兑现状态 |
| 调度员 | 推进业务分钟；登记场馆间单程车的发车分钟、预计到货分钟、可装件数；改尚未发车车次的预计接驳（`reschedule`） |
| 库管 | 在计划发车分钟登记**实际装车**清单（可少装、不可超安排/超容量）；查询车次实际装车或待装清单 |
| 场馆 | 只在预约开始分钟对该预约领用；实物未到/不合格则 409 并给出阻碍 |

```
tr_venues        场馆 code（V1/V2/...）
tr_costumes      整件戏服：code = 现有的整件戏服编号（与戏服台账同一编号 namespace），
                 home_venue = 登记的初始在馆位置
├── tr_costume_parts  部位 code -> 实物编号 item_code + 当前质量判定 quality=ok|damaged
└── tr_costume_seams  原有接缝 code + closed(是否合好) + anchors[{seq,sig_a,sig_b,matched}]
                     pattern_ok = 全部锚点四元组 [周期x,周期y,相位x,相位y] 两侧相等
tr_quality_log   质量/装配变化台账（只追加；后来的变化不抹掉已领用/已运输事实）
tr_clock         单行 current_minute
tr_trucks        单程车：origin→dest、depart_at、eta_at(绝对预计到货分钟)、capacity、
                 status=scheduled|dispatched|arrived、actual_depart_at/actual_arrive_at/late
└── tr_truck_loads 实际装车行 (truck_id, costume_code, loaded_at, report...)；一车一次、清单固定
tr_reservations  预约：venue、[start,end)、acceptable[]、promised_costume（成功锁定后不可换）、
                 status=active|checked_out|missed|cancelled、plan_status=feasible|gap、
                 itinerary_json（权威安排：有序车腿快照）、blockers_json
```

### 8.2 落地的硬规则（与题目逐条对应）

1. **登记即按实际装配/质量核对**：戏服只有同时满足 ①每个部位都挂着质量 `ok` 的
   可用实物；②每条原有接缝 `closed=1`；③每条接缝全部纹样锚点 `sig_a==sig_b`
   （四元组精确相等）时 `qualified=true`，才能被预约锁定。不合格戏服仍可登记留账
   （如纹样反例、待判定/损坏部件），但出现在 `acceptable` 中时该候选被求解器淘汰；
   质量判定 `POST /api/tour/items/{item}/judge` 与接缝开合
   `POST /api/tour/costumes/{code}/seams/{seam}/state` 会触发全局重排。
2. **半开区间与整点衔接**：用服区间 `[start,end)` 含起点不含终点；车次腿区间
   与演出区间重叠判定为 `depart < show_end AND show_start < eta`，
   因此**到货恰逢开始（eta==start）可领用、前一场结束整点（show_end==next_depart）
   可发运**。
3. **连续行程从事实接出**：行程枚举从戏服**实际保管位置**出发——初始 `home_venue`；
   有装车事实且车 `dispatched`（未登记实到）则位置是“在途车次 T”，该车是强制前缀；
   最近一次装车的车已 `arrived` 则在其目的馆；正在 `checked_out` 且当前分钟落在
   `[start,end)` 则在预约场馆。之后只能接 `status=scheduled` 且
   `depart_at >= 当前分钟`（发车窗口未关）的车，相邻腿要求
   `next.origin == prev.dest` 且 `next.depart >= prev.eta`，末腿要求
   `last.eta <= reservation.start`（等号允许）。可在同馆等待、可搭多班有空位的车；
   任何腿不得与同戏服仍有效的未来/已记账演出区间重叠。
4. **容量按不同戏服计数**：一辆车的安排集合是“所有引用该车的预约之承诺戏服去重”，
   `len(不同戏服) <= capacity`；同一件戏服的多场预约共用同一段运输时，
   `tr_truck_loads` 与待装清单都只有一行/一件（待装槽位聚合 `reservation_ids`）。
5. **受理顺序优先的全局求解**（`tour_plan.solve_arrangement`）：变量按预约 id
   （受理顺序）排列，新预约永远排最后；DFS + 容量剪枝，在所有联合行程中比较
   **可兑现向量的字典序**（`(R1可行?, R2可行?, ...)`，True>False），向量相同再按
   确定性的车腿编号元组任选。因此新预约只有在“不牺牲任何当前可兑现的前序预约”时
   才成功；成功事务内把全部在办预约的新 itinerary 一次性落库（可联动改排它们
   **尚未出发**的车次；`promised_costume` 永不改变）。无解返回 `422 no_tour_arrangement`
   + 逐候选/逐车阻碍，**不创建预约**（原子发布）。
6. **承诺保留与缺口恢复**：预约一旦成功即锁定 `promised_costume`，之后质量变化、
   车次晚点/失效都**不允许擅自换戏服**；事实变化（质量判定、接缝状态、车次改排、
   登记实到、登记新车、取消）在同一串行事务内调用 `replan_all` 重算并落库。
   暂时接不出连续行程的在办预约 `plan_status=gap`，查询视图实时给出阻碍
   （`costume_not_qualified` / `truck_overdue_unarrived` /
   `leg_departure_closed` / `costume_not_present` / `no_outbound_truck` 等）；
   新事实（晚到补登记、替补车、质量恢复）后重排即可恢复。时钟推进本身只推进时间
   并把 `now > start` 仍未领用的预约落账为 `missed`，不重写已承诺安排；
   预约查询的 `view.itinerary_live` 用同一持久化行程 + 最新事实派生每条腿状态，
   保证**待装查询与现场核对使用同一事实下的同一安排**。
7. **现场办理事实链**：
   * 装车 `POST /trucks/{id}/load` 仅在 `current_minute == depart_at` 受理
     （早于→`load_window_not_open`，晚于→`load_window_closed`）；清单必须是该车
     当前安排待装集合的子集（`costume_not_in_arrangement`），且每件戏服当时确实在
     起运馆（`costume_not_at_origin`）、`qualified`、未处于领用占用；可少装；
     容量超限 `truck_capacity_exceeded`。成功即置 `dispatched`、写固定清单与
     `actual_depart_at`；同 `report_id` 重放返回原结果，不同回报/并发再装得到
     `409 truck_already_dispatched`（一车只发一次，过发车分钟不能补装）。
   * 实到 `POST /trucks/{id}/arrive` 仅对 `dispatched` 车、且
     `current_minute >= eta_at` 受理（提前→`arrival_before_eta`）；
     `now > eta` 记 `late=1` 与实际到货分钟；重复登记幂等。**到货之前**戏服不在
     目的馆，不能在目的馆领用或装往下站；已过 ETA 未实到的车在实到前不能为后续
     场次作保证（查询/领用/装连接车都会被拦）。
   * 领用 `POST /reservations/{id}/checkout` 只在 `current_minute == start_minute`
     受理；必须承诺戏服当前合格且实际位置就是预约场馆（否则
     `409 costume_not_available_for_checkout` + 结构化 `view`）。成功写
     `status=checked_out, checked_out_at=now`，记账后占用到 `end`；早于开始
     `show_not_started`；晚于开始（含时钟推进落账或懒标记）`reservation_missed`。
     重复领用幂等。**后来的质量变化不抹掉已领用/已运输事实**。
8. **取消与共享段保护**：只有未领用（`active`/`missed`）预约可取消；已
   `checked_out` → `409 reservation_checked_out`。取消后全局重排：仍被其他在办
   预约依赖的运输段会被保留（同一行程求解继续把它分配给剩余预约）或被替换
   （改排尚未出发的车/选用新车）；不再被需要的段从待装清单移除，待发运力只用于
   可兑现场次。取消幂等。
9. **并发与重启**：每个 HTTP 请求一个连接，所有写工作流包在 `BEGIN IMMEDIATE`
   中；并发预约按提交顺序形成受理顺序，并发装车由车次状态 + 唯一清单串行化为
   “恰好一次执行”。所有状态在 SQLite；重启同一 `--db` 后时钟、承诺、行程、
   已装车/已实到清单与预约状态原样可查，可从任一已发生交接继续
   （`examples/tour_walkthrough.py` Act 2 在 T-201 装车后杀进程重启验证）。

### 8.3 HTTP API（基址默认 `http://127.0.0.1:8791`，JSON）

错误体沿用 `{"error","message","details"}`；巡演域特有错误码包括
`bad_minute/bad_interval/interval_in_past/bad_acceptable`、
`venue_not_found/venue_exists/truck_same_venue/truck_exists/bad_truck_time/
truck_depart_in_past/truck_departure_passed/bad_capacity`、
`costume_not_registered/costume_exists/costume_assembly_conflict/
bad_costume_parts/bad_anchor_sig/duplicate_item/duplicate_seam/item_not_found/
bad_verdict/seam_not_found`、
`no_tour_arrangement`(422)、`reservation_not_found/reservation_code_exists/
reservation_cancelled/reservation_checked_out/reservation_missed/show_not_started/
costume_not_available_for_checkout`、
`truck_not_found/truck_already_dispatched/truck_already_arrived/
load_window_not_open/load_window_closed/costume_not_in_arrangement/
costume_not_qualified/costume_not_at_origin/costume_checked_out/
truck_capacity_exceeded/truck_not_dispatched/arrival_before_eta`。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/tour/clock` | 当前业务分钟 `{current_minute}` |
| POST | `/api/tour/clock/advance` | `{minutes:正整数}` 向前推进；落账错过预约；返回 `missed` |
| GET | `/api/tour/overview` | 总览：时钟、场馆、戏服(合格/位置)、车次(清单计数/窗口态)、预约、计数 |
| GET/POST | `/api/tour/venues` | 场馆列表（含 home/present 戏服）/ 登记 `{code,name?}` |
| GET | `/api/tour/venues/{code}` | 场馆详情 + 出/入站车次 + 在办预约 |
| GET/POST | `/api/tour/costumes` | 戏服列表（含 qualified/当前位置/在办数）/ 登记装配（见 8.4）→ 201 详情 |
| GET | `/api/tour/costumes/{code}` | 戏服全图：部位质量、接缝锚点 matched、质量日志、实际位置、关联预约 |
| POST | `/api/tour/items/{item_code}/judge` | 质量判定 `{verdict:"usable"|"unusable",note?,reporter?}` → ok/damaged + 全局重排 |
| POST | `/api/tour/costumes/{code}/seams/{seam_code}/state` | 接缝开合 `{closed:bool,note?,reporter?}` + 全局重排 |
| GET/POST | `/api/tour/trucks` | 车次列表（含 `actual_loads`/`pending_loads`/窗口态）/ 登记单程车 |
| GET | `/api/tour/trucks/{id或code}` | 车次详情：实际装车清单 + 安排待装清单（聚合预约号）+ 容量余量 |
| POST | `/api/tour/trucks/{id}/reschedule` | 改未发车车次 `{depart_at?,eta_at?,capacity?}` → 重排 |
| POST | `/api/tour/trucks/{id}/load` | 发车分钟登记装车 `{costumes:[编号...],report_id?,reporter?,note?}`（可少装/幂等） |
| POST | `/api/tour/trucks/{id}/arrive` | 预计到货分钟或之后登记实到 `{reporter?,note?}`；重复幂等 |
| GET/POST | `/api/tour/reservations` | 预约列表（含 effective_status/行程腿代码）/ 受理（见 8.4）；无解 422 且不落库 |
| GET | `/api/tour/reservations/{id}` | **预约查询**：行字段 + `view`（实时状态、`itinerary_live` 每腿 `leg_state`、`location`、`blockers`、`ready_to_checkout`、`plan_health`）+ 承诺戏服详情 |
| POST | `/api/tour/reservations/{id}/checkout` | 场馆开始分钟领用 `{reporter?,note?,report_id?}`；重复幂等 |
| POST | `/api/tour/reservations/{id}/cancel` | 取消未领用预约 `{reason?}`；重复幂等；随后重排保段 |
| POST | `/api/tour/reservations/{id}/replan` | 手动触发一次全局重排 |

所有 `tour_*` 关键动作同时写入全局审计事件流（`GET /api/events`）。

### 8.4 请求体示例

登记一件可安排的戏服（编号沿用整件戏服编号，`home_venue` 是初始在馆位置）：

```json
POST /api/tour/costumes
{
  "code": "CW-KING", "name": "《国王》整件戏服", "home_venue": "V1",
  "parts": [
    {"code": "BODY",  "name": "衣身", "item_code": "CW-KING-BODY"},
    {"code": "CROWN", "name": "冠冕", "item_code": "CW-KING-CROWN"}
  ],
  "seams": [
    {"code": "S1", "name": "衣身-冠主缝", "part_a": "BODY", "part_b": "CROWN",
     "closed": true,
     "anchors": [{"seq": 1, "sig_a": [8, 8, 0, 0], "sig_b": [8, 8, 0, 0]}]}
  ]
}
```

受理预约（成功 201，返回体即预约详情；`itinerary` 是锁定的权威安排）：

```json
POST /api/tour/reservations
{
  "code": "TOUR-A2", "venue_code": "V3",
  "start_minute": 300, "end_minute": 360,
  "acceptable": ["CW-KING", "CW-QUEEN"]
}
```

一条可复跑的最小 curl 流程（完整剧情与 82 项断言见
`examples/tour_walkthrough.py`，或 `bash run_tour_demo.sh`）：

```bash
B=http://127.0.0.1:8791
python3 costume_backend/server.py --host 127.0.0.1 --port 8791 &
curl -s $B/api/health
curl -s -X POST $B/api/tour/venues -H 'Content-Type: application/json' -d '{"code":"V1","name":"仓库"}'
curl -s -X POST $B/api/tour/venues -H 'Content-Type: application/json' -d '{"code":"V2","name":"剧院"}'
curl -s -X POST $B/api/tour/costumes -H 'Content-Type: application/json' -d @cw.json   # 见 8.4
curl -s -X POST $B/api/tour/trucks -H 'Content-Type: application/json' \
  -d '{"code":"T1","origin":"V1","dest":"V2","depart_at":10,"eta_at":20,"capacity":1}'
curl -s -X POST $B/api/tour/reservations -H 'Content-Type: application/json' \
  -d '{"code":"R1","venue_code":"V2","start_minute":30,"end_minute":40,"acceptable":["CW-KING"]}'
curl -s -X POST $B/api/tour/clock/advance -H 'Content-Type: application/json' -d '{"minutes":10}'
curl -s -X POST $B/api/tour/trucks/1/load -H 'Content-Type: application/json' -d '{"costumes":["CW-KING"]}'
curl -s -X POST $B/api/tour/clock/advance -H 'Content-Type: application/json' -d '{"minutes":10}'
curl -s -X POST $B/api/tour/trucks/1/arrive -H 'Content-Type: application/json' -d '{}'
curl -s -X POST $B/api/tour/clock/advance -H 'Content-Type: application/json' -d '{"minutes":10}'
curl -s -X POST $B/api/tour/reservations/1/checkout -H 'Content-Type: application/json' -d '{"reporter":"V2"}'
curl -s $B/api/tour/reservations/1 | python3 -m json.tool
curl -s $B/api/tour/trucks/1 | python3 -m json.tool
```

### 8.5 可复跑示例与测试

* `python3 examples/tour_walkthrough.py`（或 `bash run_tour_demo.sh`）：自动拉起
  全新临时库 + 临时端口的真实服务器，**82 项 HTTP 断言**完整演示题目要求的三段剧情：
  1. **两场共用运输**：A1@V2 `[200,260)` 与 A2@V3 `[300,360)` 共用 CW-KING 的
     T-101/T-102 链；T-101 容量 1 的待装清单只有一件但聚合两个预约；200 领用 A1、
     260（结束整点）装 T-102、300（到货=开始）实到并领用 A2；
  2. **取消中途演出 + 重启**：MID 取消后 FIN 的 T-201/T-202 链被保住（T-202 待装
     只剩 FIN）；T-201 装车后杀掉并重启服务器（同一库、新端口），在途清单与时钟
     仍在，续办实到/装车/末场领用；
  3. **上站晚到断链**：T-301 过 ETA 未实到，780 上站领用 409；840 连接车装车因
     戏服仍在途被拒；900 下站领用 409 且查询显示 `truck_overdue_unarrived` +
     `leg_departure_closed` + `costume_not_present` 缺口；补登 T-301 晚点实到、
     登记替补 T-303 与新预约 Q-RECOVER 后，1000 成功领用。
  另有 6 线程并发预约抢容量 1（恰好 1 成功 5 个 422、失败单不落库）与 2 线程并发
  装车（恰好 1 执行 + 1 个 `truck_already_dispatched`、清单一行）。
  `COSTUME_TOUR_KEEPDB=1` 保留临时目录与 `server.log`。
* `python3 tests/test_tour.py`：19 个进程内规则用例（含真实线程并发与重启重开
  连接）；`python3 -m unittest discover -s tests` 跑全部 50 个测试。
* 与既有子系统一样，例子与测试一律使用 `tempfile` 全新库，可重复执行、互不污染；
  默认库仍为 `data/costume.db`（`--db` / `COSTUME_DB` 覆盖），旧库首次启动自动
  补建 `tr_*` 表。

---

## 9. 承运运费分摊 / 账单签发 / 收款与原路退款（`/api/finance/*`）

巡演途中剧团凭**实际运衣与用服记录**向各场主办方结算运费。本模块在同一 HTTP
后端、同一 SQLite 库上，把巡演域的事实（车次实到、实际装车、开始分钟实际领用）
接到一条完整财务链：录/更正车次总运费 → 两阶平分分摊 → 按主办方账号独立试算与
差额签发 → 按车次登记部分收款 → 超收后从原收款凭据 FIFO 原路分次退款。

* 纯标准库；新表全部 `fin_` 前缀，`init_db` 用 `CREATE TABLE IF NOT EXISTS`
  自动为旧库补表；与裁料/返工/巡演表互不写对方台账（只读 `tr_*` 事实表）。
* 金额一律是**非负整数“分”**；所有写操作在 `BEGIN IMMEDIATE` 内串行，
  配合 `busy_timeout=20s`，并发签发/收款/退款按提交顺序得到一致的先后结果；
  全部状态在 SQLite，重启同一 `--db` 后可继续核对与办理。
* 内置剧团自担账号 `TROUPE`（`kind=troupe`，不对外收款）；无合格场次、或场次
  尚未登记主办方时，相应费用自动归入该账号，且剧团自担也独立出账。

### 9.1 分摊规则（与题目逐条对应）

1. **仅实到车次能录运费**：`tr_trucks.status='arrived'` 才接受
   `POST /api/tour/trucks/{id}/freight`；总运费为非负整数分，可更正——更正只向
   `fin_freights` 追加一行，当前值以最新行为准，历史全部保留。
2. **第一阶平分（按实际装车清单）**：把车次总运费平分给 `tr_truck_loads` 中
   每件实际装车的戏服；**空车**（无装车行）的全部运费由剧团自担。
3. **第二阶平分（按实际领用场次）**：每件戏服的份额，再平分给满足下列**全部**
   条件的演出（`tr_reservations`）：
   * 该车**实到之后**（`checked_out_at >= actual_arrive_at`，计入实到分钟）；
   * 在该件**下次实际发运之前**（`checked_out_at < 下一条 tr_truck_loads 的
     loaded_at`；不计下一次发运分钟及之后的领用）；
   * 在该车**到货场馆**、且是对**这件戏服**的**实际领用**（`status='checked_out'`）。
   还没有下次发运时窗口右端为无穷，后续在该馆的实领会改变既有分摊，重新试算即可。
4. **字典序补余分**：两阶平分都先取整商，再把余数按戏服编号、预约编号的字典序
   依次 +1（largest-remainder），保证每车分摊合计与总运费**严格相等**。
5. **费用归属**：每场演出按其预约**当前**登记的主办方结算账号归属；没有合格
   场次、或场次尚未登记主办方的份额归 `TROUPE`。**预约的承诺或变动本身不产生
   费用归属**——只有实际领用事实参与分摊。
6. 试算可沿车次追到实际装车、实到分钟、每件份额、每场再平分及其账号
   （`GET /api/finance/overview` 与账单 `basis_snapshot` 均含完整 trace）。

### 9.2 试算与差额账单

* 财务按主办方账号**独立试算**（`GET /api/finance/accounts/{code}/bills/trial`），
  剧团自担 `TROUPE` 也单独试算；逐车次列出**目前应计 / 该账号此前累计签发 /
  本次差额**（差额可负，即红冲），并附该账号的实收、实退、还应收。
* 每次试算对“所据金额 + 分摊事实”做规范化哈希得到 `basis_fingerprint`；
  `stale=true` 表示自上次签发后金额或事实已变化、须重新试算。
* 签发 `POST .../bills/issue` 针对**本次试算**：写入一张不可变账单及其逐车次行，
  并把完整试算快照存进 `basis_json`。**相同依据重送返回原账单**（`replayed=true`），
  不重复入账；提交过期 `basis_fingerprint` 返回 `409 trial_basis_changed`。
* 后来的实际领用、主办方更正、承运金额更正，都只通过**差额出下一张账单**；
  先前已签账单及其当时分摊依据原样可查（`GET /api/finance/bills/{id|code}`）。

### 9.3 收款与原路退款

* 对外账号的实际收款按 **(账号, 车次)** 登记，可部分支付；每笔以财务回单号
  `receipt_no` 为幂等键。新增收款额不得超过当时**还应收**
  `= 该账号该车次累计已签 − (实收 − 实退)`，否则 `409 receipt_exceeds_receivable`
  （还应收为 0 时为 `nothing_receivable`）。
* 完全相同的回单号重送返回原回执；**同号变更内容拒绝**
  （`409 receipt_no_conflict`）。
* 需要退款时（已签下降导致净收 > 已签，即超收），按该车次各笔收款的**登记顺序
  FIFO**：优先保留最早仍未退的款，跳过更早的未退凭据先退后面的会得到
  `409 refund_fifo_violation`。每笔实退必须指定**原收款凭据**
  `origin_receipt_no`，且：① 不超过该笔当前可退额
  （`refund_exceeds_receipt_balance`）；② 不超过当前应退超收额
  （`refund_exceeds_due`）；无超收待退时 `no_refund_due`。允许对同一凭据分次实退。
* 不同车次或账号的收退**不能互相顶替**（退款继承原凭据的账号与车次）；
  尚未签发的试算、待退余额都不算资金实绩。退款回单号 `refund_no` 同样全局幂等、
  同号变更拒绝。

### 9.4 HTTP API（基址默认 `http://127.0.0.1:8791`，JSON）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/finance/overview` | 总览：账号、各车次运费与完整分摊 trace、台账计数 |
| GET/POST | `/api/finance/accounts` | 账号列表 / 登记主办方结算账号 `{code,name?,note?}`（重复 code 为更正名称） |
| GET | `/api/finance/accounts/{code}` | 账号详情：累计签发/实收/实退/还应收、账单、收款、退款 |
| GET/POST | `/api/tour/reservations/{id}/settlement-account` | 预约主办方账号登记/更正 `{account_code}`（GET 查当前与历史；不登记即剧团自担） |
| GET/POST | `/api/tour/trucks/{id}/freight` | 车次总运费查询（含更正历史）/ 录入或更正 `{amount_cents:非负整数分}` |
| GET | `/api/finance/accounts/{code}/bills/trial` | 按账号独立试算：逐车次应计/此前签发/差额、指纹、stale、资金实绩 |
| POST | `/api/finance/accounts/{code}/bills/issue` | 针对本次试算签发差额账单 `{basis_fingerprint?,reporter?,note?}`；相同依据重送返回原账单 |
| GET | `/api/finance/bills?account_code=` | 账单列表（可按账号过滤） |
| GET | `/api/finance/bills/{id或code}` | 账单详情：逐车次行 + `basis_snapshot` 当时完整试算/分摊依据 |
| GET/POST | `/api/finance/receipts` | 收款列表（可按账号过滤）/ 登记收款 `{receipt_no,account_code,truck_id,amount_cents}` |
| GET | `/api/finance/receipts/{receipt_no}` | 收款凭据详情：已退/当前可退额、关联退款 |
| GET/POST | `/api/finance/refunds` | 退款列表 / 登记原路退款 `{refund_no,origin_receipt_no,amount_cents}` |

财务域错误码包括 `truck_not_arrived/bad_amount/account_not_found/account_not_external/
troupe_account_reserved/no_freight_to_bill/trial_basis_changed/
receipt_exceeds_receivable/nothing_receivable/receipt_no_conflict/receipt_not_found/
no_refund_due/refund_exceeds_due/refund_exceeds_receipt_balance/refund_fifo_violation/
refund_no_conflict`（状态码 400/404/409/422）。所有关键动作写入全局审计事件流
（`finance_freight_recorded/finance_freight_corrected/finance_bill_issued/
finance_receipt_registered/finance_refund_registered/finance_reservation_account_set`，
见 `GET /api/events`）。

### 9.5 可复跑示例与测试

* `python3 examples/finance_walkthrough.py`（或 `bash run_finance_demo.sh`）：自动
  拉起全新临时库 + 临时端口的真实服务器，**68 项 HTTP 断言**完整演示题目要求——
  1. 一辆车装两件戏服、三场实领，100 分运费经两阶平分+字典序补余分给两个主办方
     与剧团自担（25/50/25）；
  2. 逐账号试算、签发，重送返回原账单、过期指纹拒绝；
  3. 部分收款与还应收上限、回单号幂等/同号冲突、剧团账号不收款；
  4. 补登记主办方与承运金额 100→120 更正通过差额出新账单，旧账单及当时依据可查；
  5. 承运金额核减到 20 形成超收，按 FIFO 从原收款凭据原路、分次退款（含跳单被拒、
     超凭据可退额/超应退额被拒、退尽即止），最后杀进程重启核对台账与试算一致。
  `COSTUME_FIN_KEEPDB=1` 保留临时目录与 `server.log`。
* `python3 tests/test_finance.py`：26 个进程内规则用例（含真实线程并发收款恰好不
  超还应收、并发签发恰好一张账单、重启重开连接续办）。
* 全量：`python3 -m unittest discover -s tests`（76 个测试：裁料 9 + 返工 22 +
  巡演 19 + 财务 26）。旧库首次启动自动补建 `fin_*` 表。
