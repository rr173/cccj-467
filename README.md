# 戏服工作室 · 布卷排料与裁单后端（Python + SQLite + HTTP）

在真正裁布之前，判断一组异形裁片能否同时排到现有布卷上，并在裁片确认、仓库补记
疵点/短裁/退卷之后，保证旧裁单只沿用仍然成立的落点、未裁部分可重新排布、已裁片
与纹样永久固定。

在此之上，`/api/rework/*` 提供**已缝戏服的换片返工**：登记部位/实物/接缝锚点与
施工通路，求解拆缝最少的返工单，逐步回报施工、中途补报问题后换备选片换单，
全程保留实绩并可重启续办（详见第 5 节）。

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

# 6) 换片返工规则单元测试（22 个用例：通路环/最少拆缝/联立选片/换单/
#    并发回报/重启持久化/布卷格不释放等）；或一次跑全部 31 个测试
python3 tests/test_rework.py
python3 -m unittest discover -s tests
```

一键跑原有裁料演示：

```bash
bash run_demo.sh
```

> 例子与并发脚本都会自己 `spawn` 一个使用全新临时数据库的服务器，跑完即停，
> 可重复执行、互不污染。设置 `COSTUME_WALK_KEEPDB=1`（返工例子用
> `COSTUME_RW_KEEPDB=1`）可保留演示数据库与日志。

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
concurrency 全部通过
（6 抢 1 恰好 1 成功；12 轮竞态中 9 轮“先认领后疵点→自动作废”、3 轮“先疵点后认领→409”，
两种合法串行顺序都出现，零不变量违规）；unittest 31/31 通过（裁料 9 + 换片返工 22）。**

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
│   ├── db.py        # SQLite schema、连接、IMMEDIATE 事务、JSON 辅助（含 rw_* 返工表）
│   ├── layout.py    # 网格变换、相位签名、候选枚举、CSP 求解、缺料诊断
│   ├── service.py   # 全部裁料业务工作流与事务（卷/片/单/确认/疵点/短裁/退卷/判定）
│   ├── rework.py    # 换片返工：戏服登记核对、通路环/最少拆缝优化、联立选片 CSP、
│   │                #   返工单发布、逐步回报守卫、换单、幂等/并发/终检
│   └── server.py    # stdlib ThreadingHTTPServer 路由与 JSON 序列化（/api/rework/*）
├── examples/
│   ├── walkthrough.py         # 裁料端到端例子（下单→确认→疵点→缺料→续裁，50 断言）
│   ├── rework_walkthrough.py  # 换片返工端到端 HTTP 例子（75 断言：最少拆缝/换单/并发/重启）
│   └── concurrency_check.py   # HTTP 并发认领 + 疵点竞态检查
├── tests/
│   ├── test_backend.py  # 9 个裁料规则测试（相位全锚点/朝向/区域/短裁/退卷/判废补裁/...）
│   └── test_rework.py   # 22 个换片返工规则测试（通路/最少拆缝/联立选片/换单/并发/重启...）
├── run_demo.sh          # 一键跑裁料演示
├── run_rework_demo.sh   # 一键跑换片返工演示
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
