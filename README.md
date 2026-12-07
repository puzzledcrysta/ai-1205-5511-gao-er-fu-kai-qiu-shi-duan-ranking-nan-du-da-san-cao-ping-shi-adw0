> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# golf_tee_rank (5511)

高尔夫开球时段精排、露水与草坪维护窗口衰减、球道难度等级打散与时段配额重排服务（纯 Python 3.11 标准库实现）。

## 领域职责与模块构成

- **方向归属**：AI/ML - 搜索与推荐（精排重排与多样性-时效约束）
- **八大独立子包**：
  1. `fairway_utility_scorer`：逐时段效用内核打分、局部极值平移稳定 Softmax、温度拟合与 Mahalanobis z-半径 OOD 异常拦截，严格保证 `batch=1` 与 `batch=N` 一致性。
  2. `dew_window_decay`：半开区间 `[start_ts, end_ts)` 露水清扫与打孔维护禁售判定及黄金开球时段指数衰减计算，缓存随 `config_hash` 自动失效。
  3. `green_open_reranker`：果岭开放状态（霜冻延误、仅车道、零空位）过滤与确定性优先级多规则冲突仲裁。
  4. `par_tier_spread`：针对锦标赛/度假村/短洞三种难度等级执行滑动窗分散惩罚，避免同质难度连排。
  5. `tee_cap_allocator`：基于 `Fraction` 精确分数的最大余额法分配早场/午场/黄昏时段配额，保证总槽位严格守恒。
  6. `course_rank_versioner`：基于 SQLite WAL、`expected_epoch` 乐观锁与原子 JSON 快照管理球场策略版本，广播 `config_hash` 失效信号至下游缓存。
  7. `golf_rerank_ledger`：计算 NDCG@K、MRR 与难度香农熵，安全防护全关闭或零标注分桶，并记录 SQLite 重排账本。
8. `booking_confirmation`：开球重排入口上的订场确认层。以 SQLite WAL `BEGIN IMMEDIATE` + 余位条件更新保证并发确认不同订场同一时段不超卖；`booking_id`/幂等键与整组活跃留位双重去重保证重试不重复确认或占位；四人组留位裁定器结合距开球分钟数与整组是否还有别的时段，确定性裁定每个余位 `hold`/`release`/`confirm_full`；突发霜冻后受影响已确认订场退出原时段并登记改派去向，只增账本事件保留“原安排 → 当前去向”完整轨迹；重排入口用账本实际余位回写候选 `open_spots`，让真实余位参与果岭过滤、难度打散与排序。

## 本地验证命令

```bash
# 运行全部单元测试（原有 48 条 + booking_confirmation 31 条）
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
# 或使用仓库虚拟环境（conftest.py 会自动把 src/ 加入路径）
.venv/bin/python -m pytest -q

# 运行 CLI 演示与退化场景（demo 内含订场确认 / 四人组留位 / 霜冻改派全链路）
PYTHONPATH=src python3 -m golf_tee_rank.cli demo
PYTHONPATH=src python3 -m golf_tee_rank.cli degraded

# 订场确认 / 留位裁定 / 霜冻中断的单请求 CLI（样例见 sample_data/）
PYTHONPATH=src python3 -m golf_tee_rank.cli booking-confirm --request-file sample_data/booking_confirm_request.json
PYTHONPATH=src python3 -m golf_tee_rank.cli group-hold --request-file sample_data/group_hold_request.json
PYTHONPATH=src python3 -m golf_tee_rank.cli frost-disrupt --request-file sample_data/frost_disruption_request.json
PYTHONPATH=src python3 -m golf_tee_rank.cli booking-ledger --limit 20

# 启动 HTTP 服务（Compose 映射 18511:8000）
PYTHONPATH=src python3 -m golf_tee_rank.server --bind 127.0.0.1 --port 18511
```

## HTTP 接口表

- `GET /healthz`：检查服务存活与 SQLite WAL 状态
- `GET /routes`：列出注册路由
- `POST /api/v1/tees/rerank`：运行高尔夫开球表端到端精排重排
- `POST /api/v1/booking/calibrate`：拟合订场校准温度并报告 ECE 变化
- `GET /api/v1/course/epoch`：读取当前生效球场策略世代
- `POST /api/v1/course/epoch/rollout`：带乐观锁发布新世代配置并广播失效
- `POST /api/v1/course/epoch/revert`：回退至指定历史世代
- `GET /api/v1/course/epochs`：查询世代历史记录
- `GET /api/v1/ledger/entries`：读取重排账本记录
- `POST /api/v1/booking/confirm`：订场确认（幂等；并发同段不超卖，超卖返回 409 `slot_oversold`；别名 `/api/v1/booking/confirmation`、`/api/v1/bookings/confirm`）
- `POST /api/v1/booking/group-hold`：四人组留位裁定并落账（按距开球时长与替代时段裁定 hold/release；别名 `/api/v1/booking/group_hold`、`/api/v1/booking/group/hold`）
- `POST /api/v1/booking/hold/release`：释放活跃整组留位并归还余位（重复释放幂等）
- `POST /api/v1/booking/frost-disruption`：突发霜冻中断，受影响已确认订场退出原时段并登记改派去向（按 `frost_event_id` 幂等；别名 `/api/v1/booking/frost`、`/api/v1/disruption/frost`）
- `GET /api/v1/booking/ledger`：读取订场只增事件账本（确认 / 留位 / 退出 / 改派）
- `GET /api/v1/booking/trail?booking_id=`：查询单笔订场“原安排 → 当前去向”完整轨迹
- `GET /api/v1/booking/disruption?frost_event_id=`：重建某次霜冻处置结果
- `GET /api/v1/booking/inventory`：查询各时段基线 / 已确认 / 留位 / 实际余位
- `GET /api/v1/booking/records`：查询订场记录（可按 `status` 过滤）
