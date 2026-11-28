# 社区电台漏播补排系统

基于 FastAPI + SQLite 的播出安排服务：编播员登记当天应播片目与互不重叠的可用空档，
播出机按安排号领播、回报实际起止秒；系统判定完播/报短，并支持漏播后的自动补排。

## 业务规则

| 规则 | 落地方式 |
| --- | --- |
| 同号同内容只记一次，改报拒收 | `POST /pieces` 幂等；片长或内容不同返回 409 |
| 空档互不重叠（半开区间 `[start, end)`） | `POST /slots` 新旧区间一起校验，重叠返回 409 |
| 播出机按安排号领播 | `POST /arrangements/{code}/claim`，发播出号 `PL...` |
| 首播凭播出号回报，补播凭安排号回报 | `/reports/first` 与 `/reports/makeup` 分别校验，走错通道 400 |
| 同安排只记一次，改报/重报拒收 | 回报后 `report_kind` 非空，再次回报 409 |
| 一次连续播足片长才算完播 | `actual_end - actual_start >= duration` → `is_full` |
| 补排可替换**未领**安排 | 仅 `pending` 安排可被替换；`claimed` 一律保护 |
| 最多未完播短片各占一个装得下的档，每档一条 | 短片优先（片长升序）+ 最佳适配（最小可容纳档） |
| 被替换安排号随即失效 | 状态置 `invalid`，记录 `replaced_by` |
| 计算期间照常领播/回报，补排以生效时状态为准 | 全部写操作走应用写锁 + `BEGIN IMMEDIATE` 事务 |
| 迟到的完播回执 | 撤同片所有**未领**安排（`cancelled`）并腾出空档；已领照播 |
| 补播报短 | 原空档仍算已用，片留在未完播清单，可再次补排 |
| 交接单时段左闭右开 | 签发区间为 `[start_sec, end_sec)`；只有起止秒完全相同才算续签，其余与已签时段有交集即 409 |
| 交接明细按实播时间归段 | 首播、补播回报都入单，报短也入；每行给出安排号、片号与**裁剪到本段**的实播起止秒 |
| 每张单收齐本段尚未入单的回报 | 签发事务内收集本段内、且此刻已落库的回报；同一续签链内同一回报只收一次 |
| 原单可为空；迟到回报走补单 | 新时段签发原单（可 0 行）；同段续签仅有新增时才发关联原单的补单，无新增不重复发单 |
| 整理明细不挡回报 | 签发与回报共用写锁：先提交的回报入本单，签发后才到的留待同段续签 |
| 重启可查、继续领播回报 | SQLite 持久化到 `/data/radio.db`（Docker 卷）；交接单明细签发即冻结 |

安排状态机：

```
pending ──claim──▶ claimed ──回报──▶ reported（is_full=true/false）
   │                  │
   ├──补排替换──▶ invalid
   └──同片完播──▶ cancelled（仅 pending；claimed 不受影响）
```

## 启动（Docker Compose）

```bash
docker compose up --build
# API:  http://localhost:8000
# 文档: http://localhost:8000/docs   （可直接在页面上试走全部请求）
```

数据保存在命名卷 `radio-data` 的 `/data/radio.db`，容器重启不丢数据。

## 本地开发（无 Docker 时）

```bash
python3 -m pip install -r requirements.txt
RADIO_DB_PATH=./radio.db uvicorn app.main:app --reload --port 8000
```

## 接口一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/pieces` | 登记片目（片号、片长秒、内容） |
| POST | `/slots` | 批量登记空档（起止秒） |
| POST | `/schedule/initial` | 初排：只占空挡，不替换已有安排 |
| POST | `/schedule/makeup` | 补排：可替换未领安排，短片优先、最佳适配 |
| POST | `/arrangements` | 手工把片排进指定空档 |
| POST | `/arrangements/{code}/claim` | 领播，返回播出号 |
| POST | `/reports/first` | 首播回报（凭播出号） |
| POST | `/reports/makeup` | 补播回报（凭安排号） |
| POST | `/handovers` | 签发交接单（时段左闭右开；同段续签有新增才发补单） |
| GET | `/handovers/{sheet_no}` | 凭单号查询交接单及冻结明细 |
| GET | `/handovers?start_sec=&end_sec=` | 按时段列交接单（含续签补单） |
| GET | `/pieces` / `/pieces/incomplete` | 片目 / 未完播片清单 |
| GET | `/slots` | 空档及占用情况 |
| GET | `/arrangements?status=pending` | 安排查询（可按状态过滤） |

## 典型流程

```bash
# 1. 登记
curl -X POST localhost:8000/pieces -H 'Content-Type: application/json' \
  -d '{"piece_id":"P01","duration":60,"content":"新闻A"}'
curl -X POST localhost:8000/slots -H 'Content-Type: application/json' \
  -d '{"slots":[{"start_sec":0,"end_sec":60},{"start_sec":100,"end_sec":200}]}'

# 2. 初排 → 领播 → 首播回报（凭播出号）
curl -X POST localhost:8000/schedule/initial
TOKEN=$(curl -s -X POST localhost:8000/arrangements/A0001/claim | jq -r .play_token)
curl -X POST localhost:8000/reports/first -H 'Content-Type: application/json' \
  -d "{\"play_token\":\"$TOKEN\",\"piece_id\":\"P01\",\"actual_start\":0,\"actual_end\":60}"

# 3. 漏播/报短后补排 → 领播 → 补播回报（凭安排号）
curl -X POST localhost:8000/schedule/makeup
curl -X POST localhost:8000/arrangements/A0005/claim
curl -X POST localhost:8000/reports/makeup -H 'Content-Type: application/json' \
  -d '{"arrangement_code":"A0005","piece_id":"P02","actual_start":0,"actual_end":30}'
```

## 交接单

值班员按班次填起止秒签单，接班人凭单号查明细。

```bash
# 第一班 0-300 秒签原单：收齐本段已落库的首播/补播回报
curl -X POST localhost:8000/handovers -H 'Content-Type: application/json' \
  -d '{"start_sec":0,"end_sec":300,"operator":"值班甲"}'
# -> {"sheet_no":"H0001","row_count":3,"rows":[...]}

# 凭单号查询（重启后原样可查）
curl localhost:8000/handovers/H0001

# 交接后才到的回报：同段再次签发 -> 201，生成关联原单的补单
curl -X POST localhost:8000/handovers -H 'Content-Type: application/json' \
  -d '{"start_sec":0,"end_sec":300,"operator":"值班甲"}'
# -> {"sheet_no":"H0002","is_supplement":true,"parent_sheet_no":"H0001", ...}

# 再无新增时重复签发 -> 200，不重复发单，返回该段最新单
curl -X POST localhost:8000/handovers -H 'Content-Type: application/json' \
  -d '{"start_sec":0,"end_sec":300}'

# 与已签时段部分/完全重叠但不是同一组起止秒 -> 409
curl -X POST localhost:8000/handovers -H 'Content-Type: application/json' \
  -d '{"start_sec":200,"end_sec":400}'
```

交接明细行：`arrangement_code`、`piece_id`、`report_kind`、`actual_start`、
`actual_end`（已裁剪到本段半开区间）、`played_seconds`、`is_full`、`reported_at`。

## 测试

```bash
.venv/bin/python -I tests/test_flows.py            # 全规则端到端（45 项断言）
.venv/bin/python -I tests/test_makeup_replace.py   # 补排替换与并发（12 项断言）
.venv/bin/python -I tests/test_handover.py         # 交接单归单/续签/并发/持久化（46 项断言）
```
