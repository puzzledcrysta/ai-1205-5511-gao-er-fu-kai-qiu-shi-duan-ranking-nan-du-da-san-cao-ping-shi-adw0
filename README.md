> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# golf_tee_rank (5511)

高尔夫开球时段精排、露水与草坪维护窗口衰减、球道难度等级打散与时段配额重排服务（纯 Python 3.11 标准库实现）。

## 领域职责与模块构成

- **方向归属**：AI/ML - 搜索与推荐（精排重排与多样性-时效约束）
- **七大独立子包**：
  1. `fairway_utility_scorer`：逐时段效用内核打分、局部极值平移稳定 Softmax、温度拟合与 Mahalanobis z-半径 OOD 异常拦截，严格保证 `batch=1` 与 `batch=N` 一致性。
  2. `dew_window_decay`：半开区间 `[start_ts, end_ts)` 露水清扫与打孔维护禁售判定及黄金开球时段指数衰减计算，缓存随 `config_hash` 自动失效。
  3. `green_open_reranker`：果岭开放状态（霜冻延误、仅车道、零空位）过滤与确定性优先级多规则冲突仲裁。
  4. `par_tier_spread`：针对锦标赛/度假村/短洞三种难度等级执行滑动窗分散惩罚，避免同质难度连排。
  5. `tee_cap_allocator`：基于 `Fraction` 精确分数的最大余额法分配早场/午场/黄昏时段配额，保证总槽位严格守恒。
  6. `course_rank_versioner`：基于 SQLite WAL、`expected_epoch` 乐观锁与原子 JSON 快照管理球场策略版本，广播 `config_hash` 失效信号至下游缓存。
  7. `golf_rerank_ledger`：计算 NDCG@K、MRR 与难度香农熵，安全防护全关闭或零标注分桶，并记录 SQLite 重排账本。

## 本地验证命令

```bash
# 运行全部 48 条单元测试
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# 运行 CLI 演示与退化场景
PYTHONPATH=src python3 -m golf_tee_rank.cli demo
PYTHONPATH=src python3 -m golf_tee_rank.cli degraded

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
