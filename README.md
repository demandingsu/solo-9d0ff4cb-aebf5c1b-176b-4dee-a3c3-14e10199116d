# 口述影像补录排期服务（FastAPI + SQLite + Docker Compose）

短片补标对白后，口述影像编辑需要知道**哪些已录解说撞了新对白、必须重录**，
并为**未录段 + 待补录段**重新排出尽可能多的合法时段。本服务把
「对白表、录音锁定状态、排期」放在同一个 SQLite 事务里维护，并提供
`/docs` Swagger 页面直接演示完整的对白补标流程。

---

## 1. 快速开始

### 方式 A：Docker Compose（推荐）

```bash
docker compose up --build
```

启动后：

- Swagger 文档（可直接 Try it out 演示对白补标）：<http://localhost:8000/docs>
- 健康检查：<http://localhost:8000/health>
- SQLite 数据保存在命名卷 `ad-scheduler-data`（容器内 `/data/ad_scheduler.db`），重启不丢。

### 方式 B：本地 Python 运行

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload --port 8000
# 打开 http://127.0.0.1:8000/docs
```

运行自测：

```bash
pip install -r requirements-dev.txt
pytest
```

---

## 2. 在 /docs 里 30 秒演示“对白补标”

1. 打开 `POST /demo/seed`，点 **Try it out → Execute**。
   服务会建好一部 120 秒短片，返回：
   - 初始排期与锁定结果；
   - 补标对白 `[22,27)` 后的完整状态；
   - `film_id` 与后续可直接调用的接口。
2. 调 `GET /films/{film_id}` 查看每一段的时段与状态：
   - 段 1：`locked`，`[0,6)` 不撞新对白，原位保留；
   - 段 2：`rerecord`，新排期 `[27,35)`，`original_start/end = 20/28` 保留原时段；
   - 段 3、4：`scheduled`，原定起点 `40 / 70` 被保住；
   - 段 5：`unscheduled`（窗口长度不足）。
3. 调 `GET /films/{film_id}/rerecord-queue`：这就是编辑要的**补录名单**。
4. 调 `POST /segments/{segment_id}/recording`：
   - 提交 `{"start": 20, "end": 28}`（旧时段）→ **409 `interval_mismatch`**，不能锁定；
   - 提交 `{"start": 27, "end": 35}`（与当前排期完全一致）→ **200 锁定**，补录队列清空。

也可以不用一键 demo，按下面顺序手工走：

```bash
# 1) 建片（≤600 秒）
curl -X POST localhost:8000/films -H 'Content-Type: application/json' \
  -d '{"title":"示例","duration":120}'

# 2) 提交对白 + 最多 20 段解说（立即排期）
curl -X POST localhost:8000/films/1/intake -H 'Content-Type: application/json' \
  -d @docs/intake.example.json

# 3) 实录与现排期完全一致才锁定
curl -X POST localhost:8000/segments/1/recording -H 'Content-Type: application/json' \
  -d '{"recorded_start":0,"recorded_end":6}'

# 4) 补标 / 整表更新对白（碰撞判定 + 状态 + 重排同一事务生效）
curl -X PUT localhost:8000/films/1/dialogues -H 'Content-Type: application/json' \
  -d @docs/dialogues.example.json

# 5) 查询排期与补录队列
curl localhost:8000/films/1/schedule
curl localhost:8000/films/1/rerecord-queue
```

---

## 3. 审片核对：找出需要改稿的解说段（`POST /films/{id}/script-review`）

补录排期解决“解说放在哪几秒”，审片接口解决“**解说稿这样讲行不行**”。
审片员提交一份事实标注，服务按**当前对白表与当前排期**逐条核对，只读、不写库，
对白或排期一变，再调一次即可重查。

### 提交内容

```json
{
  "facts": [
    {"fact_id": "F1", "reveal_at": 0,  "dialogue_number": 1},
    {"fact_id": "F2", "reveal_at": 30, "dialogue_number": 1}
  ],
  "annotations": [
    {"order_index": 1, "fact_ids": ["F1"], "requisite_ids": []},
    {"order_index": 2, "fact_ids": ["F2"], "requisite_ids": ["F1"]}
  ]
}
```

- `facts`：剧情事实表。每条给出 `fact_id`、`reveal_at`（该事实**最早可由解说揭晓**
  的秒数）、`dialogue_number`（**讲明它的对白编号**，按当前对白表的 1 起始顺序号，
  即对白接口 `order_index + 1`；响应的 `dialogues` 快照同时给出两个编号）。
- `annotations`：逐解说段（用 `order_index` 对应排期段）注明
  `fact_ids`（这段要讲哪些事实）与 `requisite_ids`（开口前观众得知道哪些前情）。
- 字段兼容常见别名（`id/fact_id`、`dialogue/dialogue_number`、`facts` 裸字符串、
  `prerequisites/requisites`、`segments/annotations` 等）。

### 核对口径

1. 事实在**对白播完**（对白 `end` 时刻）或**通过检查的解说段播完**后才算观众已知；
   通过段的 `end` 恰好等于下一段 `start`（首尾相接）时，下一段开口即视为已知。
2. 解说段开口 `start` **早于**任一要讲事实的 `reveal_at`（`start < reveal_at`）
   → `early_reveal` 提前揭晓（等号不算违规）。
3. 开口时任一前情还没有有效来源 → `missing_requisite` 前情缺失，并给出原因码：
   `self_reference`（本段才讲）、`only_in_failed_segment`（只由未通过段讲）、
   `only_in_unscheduled_segment`（只由未排期段讲）、`later_segment`（更晚的段才讲）、
   `stale_dialogue_ref`（讲明对白已不存在且无其它来源）、`no_source`（无任何来源）。
4. **出问题的段不通过**，它讲的事实不能为后面的段提供前情（失败会级联）。
5. **未排期的解说段**单列在 `unscheduled_annotations`，不参与时间线核对，
   也不能讲明事实或提供前情。
6. 引用了对白表中**已不存在的对白编号**（整表替换/删除导致）单列在
   `stale_dialogue_refs`，失效引用不产生讲明事件。
7. 对每条**已满足**的前情，响应给出最早讲明它的来源（对白或通过的解说段 + 时刻）；
   `problems` 是扁平问题清单，直接带段号与事实 id。

### 在 /docs 里演示「删掉一条对白后重查」

1. `POST /demo/seed` 造片，拿到 `film_id`（片内对白 3 条、解说 5 段，段 5 未排期）。
2. `POST /films/{id}/script-review`，用内置示例（或 `docs/script-review.example.json`）：
   - 段 2 在 27 秒开口讲 `F2`，但 `reveal_at=30` → `early_reveal`；
   - 段 3 的前情 `F3` 只由失败的段 2 讲 → `missing_requisite / only_in_failed_segment`；
   - 段 5 未排期 → 进 `unscheduled_annotations`；`F3` 引用的对白 9 不存在 → 进
     `stale_dialogue_refs`。
3. `PUT /films/{id}/dialogues` 用 `docs/dialogues.without-third.example.json`
   **删掉第 3 条对白**。
4. 再调一次同一个 `script-review`：`F5` 对对白 3 的引用新出现在
   `stale_dialogue_refs`（`stale_dialogue_ref_count` 从 1 变 2），对白快照只剩两条。

```bash
# 等价 curl 流程
curl -X POST localhost:8000/demo/seed
curl -X POST localhost:8000/films/1/script-review \
  -H 'Content-Type: application/json' -d @docs/script-review.example.json
curl -X PUT localhost:8000/films/1/dialogues \
  -H 'Content-Type: application/json' -d @docs/dialogues.without-third.example.json
curl -X POST localhost:8000/films/1/script-review \
  -H 'Content-Type: application/json' -d @docs/script-review.example.json
```

结构类问题（事实 id 重复、引用了未定义事实/不存在的段号、`reveal_at` 超片长等）
返回 422 并带错误码；状态类问题（提前揭晓、缺前情、失效引用、未排期）统一在 200
响应的各清单里体现。

---

## 4. 领域规则（实现口径）

### 时间与区间

- 全部为**整秒**；小数秒（如 `12.5`）、布尔值会被 422 拒绝；整数值浮点 / 整数字符串会归一化。
- 区间采用半开区间 `[start, end)`。
- **严格重叠才算“撞”**：`max(start1,start2) < min(end1,end2)`；
  `[a,b)` 与 `[b,c)` 首尾相接是允许的（“首尾可相接”）。

### 输入限制

- 短片时长 `1..600` 秒（10 分钟）。
- 每部片最多 `20` 段解说（整表替换与追加都校验总数）。
- 对白要求 `0 <= start < end <= duration`；窗口要求
  `0 <= window_start < window_end <= duration`，时长 `>= 1`。
- 窗口长度装不下时长的段不会被拒绝，而是正常参与最大化排期并得到
  `unscheduled` + `unschedule_reason = window_too_short`（查询可见未排状态）。

### 录音锁定

- 只有提交的实录区间与该段**当前排期逐秒相等**，才置为 `locked`。
- 不一致返回 `409 interval_mismatch`（响应里带 `expected` / `actual`），状态不变。
- 当前没有有效排期时返回 `409 segment_not_scheduled`。

### 对白更新时的碰撞处理

`PUT /films/{id}/dialogues`（整表替换）或 `POST /films/{id}/dialogues`
（追加补标，单个对象或批量均可）在**同一事务**内完成：

1. 写入新对白表；
2. 对每个 `locked` 已录段，用其实录区间检查是否撞新对白：
   - 不撞 → 保持 `locked`，时间不动，重排时作为**固定段**（同时是顺序边界与时间阻挡）；
   - 相撞 → `record_status = pending_rerecord`，并把原时段写入
     `original_start/original_end` 永久保留到补录重新锁定；
3. 对所有 `unrecorded` 与 `pending_rerecord` 段重新排期；
4. 写一条 `schedule_runs` 审计记录，然后一起 COMMIT；任一步抛错则整体 ROLLBACK。

### 排期目标与算法

约束：按剧情顺序；完整落在各自窗口；段间不重叠（可首尾相接）；
避开对白；同时不能越过原位保留的固定已录段的先后顺序。

目标按优先级：

1. **排进尽量多的段**（未录 + 待补录；固定段不计入优化数量，它们恒在）；
2. 数量相同的方案中，**保住最多原定起点**：
   - 待补录段取保留的 `original_start`；
   - 普通未录段取当前（上一版）排期起点；
   - 从未排过的段没有原定起点，不贡献保住数；
3. 仍相同则取“起点之和最小”的方案（整体尽量靠前、结果确定；规范未规定第三优先级）。

实现见 `app/scheduler.py`：先枚举每段避开对白的全部整数可行起点，
再用 `(段 i, 末段结束时刻 e)` 前向 DP + 前缀最优转移精确求解，复杂度 `O(n·T)`
（`n ≤ 20, T ≤ 600`，实测最坏碎片场景约 0.1 秒）。测试中有 80 组随机小实例
与穷举 oracle 对照最优目标值。

---

## 5. 状态字段怎么读

`GET /films/{id}` 的每个 segment 同时给出正交状态与组合状态，避免歧义：

| 字段 | 含义 |
| --- | --- |
| `scheduled_start/end` / `start` / `end` | 当前有效排期；未排时为 `null` |
| `original_start/end` | 撞对白后保留的原时段（仅待补录段） |
| `recorded_start/end` | 已锁定那版实录时段 |
| `record_status` | `unrecorded` / `locked` / `pending_rerecord` |
| `schedule_status` | `scheduled` / `unscheduled` |
| `status` | 组合状态：`scheduled` / `unscheduled` / `locked` / `rerecord` / `rerecord_unscheduled` |
| `status_zh` | 中文状态（如“待补录·未排期”） |
| `is_scheduled` / `needs_rerecord` / `locked` | 便捷布尔位 |
| `unschedule_reason` | `window_too_short` / `no_free_slot_before_dialogue` / `skipped_to_fit_more_segments` |

`GET /films/{id}/schedule` 额外给出 `scheduled`、`unscheduled`、
`rerecord_queue`、统计 `stats` 与 `last_run`。

---

## 6. API 一览

| 方法 & 路径 | 说明 |
| --- | --- |
| `POST /films` | 建短片（`duration ≤ 600`） |
| `GET /films` / `GET /films/{id}` | 列表 / 全量详情 |
| `PATCH /films/{id}` | 改标题 |
| `POST /films/{id}/intake` | 一次提交对白 + 解说并排期 |
| `GET/PUT /films/{id}/dialogues` | 查 / 整表替换对白（触发原子碰撞判定 + 重排） |
| `POST /films/{id}/dialogues` | 追加补标对白（单对象 / `{dialogues:[]}` / 裸数组均可） |
| `GET/PUT/POST /films/{id}/segments` | 查 / 整表替换 / 追加解说 |
| `GET /segments/{sid}` | 单段详情 |
| `POST /segments/{sid}/recording` | 提交实录，与现排期逐秒一致才锁定 |
| `POST /segments/{sid}/lock` | 上一接口的别名 |
| `GET /films/{id}/schedule` | 排期视图（已排 / 未排 / 补录队列 + 最近一次运行） |
| `POST /films/{id}/schedule/run` | 手动重排（幂等）；别名 `/reschedule` |
| `GET /films/{id}/rerecord-queue` | **补录名单** |
| `POST /films/{id}/script-review` | **审片核对**：按当前对白与排期检查事实标注，列出要改稿的解说段 |
| `POST /demo/seed` | 一键生成对白补标演示场景 |
| `GET /health` | 健康检查（含 SQLite 连通性） |

同一套路由也挂在 `/api` 与 `/api/v1` 前缀下（不在 `/docs` 重复展示）。
输入字段兼容常见别名：`duration/length/duration_seconds`、
`order/order_index/index`、`window:[start,end]`、`start/end` 等。

---

## 7. 配置

| 环境变量 | 默认值 | 说明 |
| --- | --- | --- |
| `AD_DB_PATH` | `data/ad_scheduler.db` | SQLite 文件路径；Compose 中为 `/data/ad_scheduler.db` |
| `PORT` | `8000` | 容器启动端口 |

---

## 8. 目录结构

```
app/
  main.py        # FastAPI 路由 / OpenAPI 示例 / 异常处理 / CORS
  schemas.py     # Pydantic 模型、整秒校验、字段别名兼容
  services.py    # 事务脚本：录入、碰撞、锁定、重排、查询视图、审片核对编排
  scheduler.py   # 纯函数排期 DP（无框架依赖，可独立单测）
  review.py      # 纯函数审片核对（提前揭晓/前情/失效引用/未排期，可独立单测）
  db.py          # SQLite 建表、连接、行映射、事务上下文
  demo.py        # /demo/seed 演示场景
tests/
  test_scheduler.py          # 排期规则单测 + 80 组穷举 oracle
  test_review.py             # 审片纯算法单测（边界、级联、原因分类）
  test_script_review_api.py  # 审片 API 端到端（含删对白后重查、422、只读）
  test_api_flow.py           # 排期 HTTP + SQLite 端到端与原子性测试
docs/
  script-review.example.json                  # 审片标注示例（配合 /demo/seed）
  dialogues.without-third.example.json        # 删掉第 3 条对白后的对白表
Dockerfile
docker-compose.yml
requirements.txt / requirements-dev.txt
```
