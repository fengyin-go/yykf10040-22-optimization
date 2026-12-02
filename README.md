# 施工作业日志台

施工员、监理和项目经理协同填报每日作业日志、核对工序验收、追踪材料进场与设备调度。

界面使用 Vue 3 + Vite + TypeScript，服务使用 FastAPI（Python）。
两边各自独立启动，前端 dev server 已关掉自动打开页面，启动后按终端打印的地址手工打开。

## 目录结构

```text
.
├── frontend/                 Vue 3 + Vite + TypeScript 前端
│   ├── src/views/WorkbenchView.vue|tsx  全部模块共享工作台
│   ├── src/data/modules.ts              18个业务模块配置
│   ├── src/api/              统一请求封装
│   └── vite.config.ts        dev server 配置（open: false）
├── backend/                  FastAPI（Python） 后端
│   ├── app/routers/resource.py  通用查询/导出/登记/动作接口
│   ├── app/services/<key>.py    每个模块独立领域逻辑
│   ├── app/services/base.py     共享服务骨架
│   └── app/store.py          内存数据仓库与示例数据
├── .gitignore
└── docker-compose.yml
```

## 启动

### 后端

```bash
cd backend
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
./run.sh
```

健康检查：`curl http://127.0.0.1:8000/api/health`

### 前端

```bash
cd frontend
npm ci
npm run dev
```

前端默认监听 `http://127.0.0.1:5173/`，dev server 不会自动打开浏览器，
需要自己访问。`/api` 由 vite 代理到后端 `http://127.0.0.1:8000`。

## 业务模块

| 模块 | 目录 | 业务对象 | 主要字段 |
| --- | --- | --- | --- |
| 作业日志 | `daily_log` | 日志 | 施工日期、施工部位、作业内容 |
| 材料进场 | `material_in` | 材料进场 | 材料名称、规格型号、进场数量 |
| 设备调度 | `equipment` | 设备 | 设备名称、设备型号、调度时间 |
| 工序验收 | `inspection` | 工序验收 | 工序名称、验收日期、验收结果 |
| 安全检查 | `safety` | 安全检查 | 检查日期、检查部位、隐患描述 |
| 班组登记 | `worker` | 班组 | 班组名称、值班日期、出勤人数 |
| 砼浇筑记录 | `concrete` | 砼浇筑 | 浇筑部位、浇筑方量、配合比编号 |
| 钢筋验收 | `rebar` | 钢筋验收 | 验收部位、规格等级、绑扎间距 |
| 模板拆除 | `formwork` | 模板拆除 | 拆除部位、浇筑日期、养护天数 |
| 检测报告 | `test_report` | 检测报告 | 报告编号、检测项目、检测结果 |
| 变更签证 | `change_order` | 变更签证 | 变更内容、变更原因、工程量增减 |
| 气象观测 | `weather_log` | 气象观测 | 观测时间、温度读数、风速等级 |
| 余料退场 | `material_out` | 余料退场 | 材料名称、退场数量、退场原因 |
| 节点计划 | `milestone` | 节点计划 | 节点名称、计划日期、实际日期 |
| 现场影像 | `photo_log` | 现场影像 | 拍摄日期、拍摄部位、影像描述 |
| 分包管理 | `subcontractor` | 分包管理 | 分包单位、承包范围、进场日期 |
| 工器具领用 | `tooling` | 工器具 | 工具名称、规格型号、领用数量 |
| 止水节点 | `water_stop` | 止水节点 | 节点部位、止水材料、施工日期 |
| 整改记录 | `rectify` | 整改记录 | 整改事项、责任班组、整改期限 |
| 竣工移交 | `completion` | 竣工移交 | 移交项目、移交日期、接收单位 |

## 约定

- 全部模块共享`frontend/src/views/WorkbenchView.vue|tsx`和一套资源路由。
- 各模块的校验和状态流转位于对应的服务文件中。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message }`。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。

## 余料退场回执持久化与失败恢复（M7 场景）

`material_out`（余料退场）与 `material_in`（材料进场）之间新增了一套按到货批次
核算的退场核销回执子系统，代码在 `backend/app/services/exit_ledger.py`（SQLite
关系表：批次 / 退场票 / 终端事件 / 回执 / 扣减明细 / 流水）与
`backend/app/services/exit_receipt.py`（领域编排、三量核对、幂等结算），接口在
`backend/app/routers/exit_flow.py`，前端面板在
`frontend/src/views/material/ExitFlowPanel.vue`（余料退场页）与
`frontend/src/views/material/MaterialInWithdrawPanel.vue`（材料进场页）。

### 业务规则

- **批次身份独立**：材料进场记录新增 `批号` 字段；有批号按批号建台账（M7、M8 互不混办）。
  旧登记只有材料名、无法验明批号时，保留原值并以 `PENDING:material_in:<id>` 隔离，
  标记 `待核`，不能开退场票、也不与同名已验明批次合并。
- **三量分别核对**：每张票/每个批次都算出
  `已装（实装签字，含离线待补传主张）`、`仍交由装车点确认（未装在点）`、
  `已交回仓里（核对交回）`，并给出批次当前可办理量
  `进场 - 领票承诺 + 交回释放 + 中止释放`。
- **只扣一次**：只有补传核验通过的装车签字事件才写 `writeoff` 流水与批次扣减明细，
  事件主键与流水唯一约束保证补传、重放同一张票、重复提交都不重复扣账。
- **未装量不提前释放**：交回必须经装车点核对并按实交数量写 `return_release`；
  库管线上中止时若已存在离线装车证据，票进入 `冲突待核`，中止不自动回库，
  必须走「交回 2 → 补传签字 4 → 重放同票」完成恢复。
- **签字按票绑定**：签字摘要由 `票号|终端事件号|批次键|数量|签字人|班次` 生成；
  同班另一笔退料（如同班次同装车员的 M8 票）的事件号或摘要不能互认到 M7 票。
- **回执同步进场撤回页**：回执（原票号即回执号，内含原确认结果、实际扣减批次、
  事件链与流水）可按 `material_in_id` 查询；材料进场的通用 `撤回记录` 动作在
  三量未结清时会被拒绝，核对通过后才允许实际撤回并把回执号挂到进场记录上。

### 接口（前缀 `/api/exit-flow`）

| 方法与路径 | 作用 |
| --- | --- |
| `GET /batches` | 批次台账 + 三量核对 + 可办理量 |
| `GET /tickets` / `GET /tickets/{ticket_no}` | 票列表 / 票详情（回执、事件、明细、流水） |
| `POST /tickets` | 按批号开退场票（body：`batch_no`、`planned_qty`、`ticket_no?`、`shift`、`loader`） |
| `POST /tickets/{no}/offline-sign` | 登记现场离线签实装（`event_id`、`actual_qty`、`signer`、`shift`、`signature_digest?`） |
| `POST /tickets/{no}/sign-upload` | 终端补传签字并幂等结算核销 |
| `POST /tickets/{no}/return` | 装车点核对交回（`returned_qty`、`checker`） |
| `POST /tickets/{no}/abort` | 库管线上中止（有离线证据则冲突待核） |
| `POST /tickets/{no}/replay` | 重放同一张票（幂等，返回同一回执） |
| `GET /receipts?batch_no=&material_in_id=` / `GET /receipts/{receipt_no}` | 回执查询 |
| `GET /material-in/{id}/reconciliation` | 进场撤回三量报告 |
| `POST /material-in/{id}/withdrawal-check` / `POST /material-in/{id}/withdraw` | 撤回核对 / 核对通过后执行撤回 |

### 验收脚本与测试

```bash
# 1) 启动后端（全新数据库即可；数据库路径可用 WORKBENCH_DB 覆盖）
cd backend && ./run.sh

# 2) 另开终端运行题述 M7 主线的 HTTP 验收（46 项断言）
cd backend && .venv/bin/python scripts/verify_m7.py --base-url http://127.0.0.1:8000

# 3) 领域层 unittest（含完整 M7 故事、跨票互认、待核历史、同名 M8）
cd backend && .venv/bin/python -m unittest discover -s tests -v
```

验收脚本覆盖：M7 进场 10 → 领 6 签回执 → 离线签实装 4 → 进场撤回被三量核对拦截
（4/2/0）→ 线上中止冲突不释放 → 交回 2（可用量恢复 6）→ 补传签字核销 4 →
重放幂等（回执原号不变、流水仍 1 条 4 袋）→ 同班 M8 签字不得互认 →
回执同步进场页并实际撤回 → 剩余 6 可新办、超量被拒 → 无批号旧登记保持「待核」、
同名 M8 独立办理。后端重启后回执、事件链与流水仍在，重放依旧幂等。

前端启动 `cd frontend && npm run dev` 后，在「余料退场」页使用
「退场回执与离线恢复」面板逐步办理；在「材料进场」页使用
「材料进场撤回核对 · 退场核销回执同步」面板核对三量与回执。
