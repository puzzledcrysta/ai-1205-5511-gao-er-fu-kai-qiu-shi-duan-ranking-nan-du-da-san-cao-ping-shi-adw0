# 系统设计文档 · 高尔夫开球时段精排与难度打散草坪时效重排（`golf_tee_rank`）

## 1. 系统定位与架构概览

- 领域：AI/ML - 搜索与推荐
- 核心机制：串联高尔夫时段效用与 OOD 拒识打分、半开草坪维护与露水窗口衰减、果岭开放仲裁、球道难度滑动窗分散、精确分数最大余额配额守恒，以及 `config_hash` 驱动的跨模块缓存失效。
- 使用者与场景：球场运营与推荐算法工程师在露水清理/打孔维护临界时刻、霜冻锁场、极端 OOD 特征与策略热切换场景下检验开球表重排稳定性。
- **业务对象与输出**：对象：球友高尔夫开球时段候选集与实时草坪维护及露水窗口；结果：兼顾订场转化、球道难度配额打散与黄金时段衰减重排单
- **运行与存储基线**：零第三方运行时依赖；持久化采用本地 SQLite WAL 事务与原子 JSON 快照写入，支持只读目录挂载下自动回退临时运行目录。

## 2. 子系统职责与模块边界

各功能子系统采用物理子包隔离，仅通过公开契约（`contracts.py` / `service.py` / `__init__.py`）交互，模块依赖保持严格有向无环图（DAG）。

| 子系统 | 核心职责 | 调用入口 | 关键源码 | 对应测试 |
| --- | --- | --- | --- | --- |
| 球道效用打分与校准 | 逐时段效用内核、稳定 Softmax、温度 ECE 校准与 Mahalanobis OOD 拦截 | 模块门面 `service.py` | `src/golf_tee_rank/fairway_utility_scorer/contracts.py` `src/golf_tee_rank/fairway_utility_scorer/utility_kernel.py` `src/golf_tee_rank/fairway_utility_scorer/service.py` | `tests/test_fairway_utility_scorer.py` |
| 露水与维护窗口衰减 | 半开区间 `[start_ts, end_ts)` 草坪维护黑窗判定与黄金时段指数衰减 | 模块门面 `service.py` | `src/golf_tee_rank/dew_window_decay/contracts.py` `src/golf_tee_rank/dew_window_decay/turf_window.py` `src/golf_tee_rank/dew_window_decay/service.py` | `tests/test_dew_window_decay.py` |
| 果岭开放规则仲裁 | 过滤霜冻/满员/维护阻塞时段，按显式规则权重执行确定性冲突仲裁 | 模块门面 `service.py` | `src/golf_tee_rank/green_open_reranker/contracts.py` `src/golf_tee_rank/green_open_reranker/open_slot_arbiter.py` `src/golf_tee_rank/green_open_reranker/service.py` | `tests/test_green_open_reranker.py` |
| 球道难度滑动分散 | 对锦标赛/度假村/短洞难度等级做滑动窗惩罚，分散同难度聚集 | 模块门面 `service.py` | `src/golf_tee_rank/par_tier_spread/contracts.py` `src/golf_tee_rank/par_tier_spread/difficulty_spread.py` `src/golf_tee_rank/par_tier_spread/service.py` | `tests/test_par_tier_spread.py` |
| 开球块配额守恒分配 | 采用精确 `Fraction` 最大余额法分配早/午/黄昏开球块槽位 | 模块门面 `service.py` | `src/golf_tee_rank/tee_cap_allocator/contracts.py` `src/golf_tee_rank/tee_cap_allocator/hamilton_tee_quota.py` `src/golf_tee_rank/tee_cap_allocator/service.py` | `tests/test_tee_cap_allocator.py` |
| 球场策略世代版本库 | SQLite WAL 乐观锁发布/回滚世代，计算 `config_hash` 并广播缓存失效 | 模块门面 `service.py` | `src/golf_tee_rank/course_rank_versioner/contracts.py` `src/golf_tee_rank/course_rank_versioner/epoch_registry.py` `src/golf_tee_rank/course_rank_versioner/service.py` | `tests/test_course_rank_versioner.py` |
| 开球重排评估账本 | 统计 NDCG@K、MRR 与难度熵，防护空开放/零标签除零边界并持久化账本 | 模块门面 `service.py` | `src/golf_tee_rank/golf_rerank_ledger/contracts.py` `src/golf_tee_rank/golf_rerank_ledger/tee_eval_metrics.py` `src/golf_tee_rank/golf_rerank_ledger/service.py` | `tests/test_golf_rerank_ledger.py` |
| 订场确认与整组留位裁定 | 重排入口订场确认；实际余位回写驱动难度打散与排序；四人组留位策略仲裁（距开球时长 + 替代时段）；SQLite 事务并发防超卖与重试幂等；霜冻退出原时段并保留原安排/当前去向账本 | 模块门面 `service.py` | `src/golf_tee_rank/booking_confirmation/contracts.py` `src/golf_tee_rank/booking_confirmation/group_hold_arbiter.py` `src/golf_tee_rank/booking_confirmation/booking_store.py` `src/golf_tee_rank/booking_confirmation/service.py` | `tests/test_booking_confirmation.py` |

## 3. 边界条件与可靠性设计

下表汇总系统在数值计算、时间窗口、并发版本、数据隔离及状态同步等关键边界上的工程保护策略：

| 边界场景 | 异常风险与背景 | 工程实现方案 | 代码位置 | 验证测试 |
| --- | --- | --- | --- | --- |
| 规则优先级冲突仲裁 (M3) | 黄金露水加分与仅车道惩罚同时命中同一时段；常见误区：依赖规则字典插入顺序或候选顺序决定覆盖结果 | 按 `(-weight, rule_name)` 排序确定主导规则并生成 `TeeRuleArbitration` | `src/golf_tee_rank/green_open_reranker/open_slot_arbiter.py:23` | `tests/test_green_open_reranker.py::TestGreenOpenReranker::test_multi_rule_priority_resolution_is_order_independent` |
| 半开时间与数值区间边界 (M2) | 开球时刻恰好落在维护窗口端点 `start_ts` 或 `end_ts`；常见误区：闭区间两端都封锁或两端都放行，造成边界重复/漏封 | 采用半开区间 `[start_ts, end_ts)` 判定维护黑窗并隔离 `tee_ts <= now_ts` | `src/golf_tee_rank/dew_window_decay/turf_window.py:44` | `tests/test_dew_window_decay.py::TestDewWindowDecay::test_half_open_maintenance_window_blocks_start_and_opens_exact_end` |
| 离散配额舍入守恒分配 (M5) | 三时段块均分 8 个开球槽位时发生舍入缺口；常见误区：各自取整或四舍五入得到 2+2+2=6 或 3+3+3=9 | `Fraction` 精确分数 + Hamilton 最大余额补齐确保 `assigned_total == total_sheet_slots` | `src/golf_tee_rank/tee_cap_allocator/hamilton_tee_quota.py:30` | `tests/test_tee_cap_allocator.py::TestTeeCapAllocator::test_hamilton_tee_quota_conserves_exact_total_across_equal_thirds` |
| 极端得分数值溢出稳定性 (M1) | Logits 达 `±450` 时 Softmax 发生指数溢出；常见误区：直接 `math.exp(v)` 触发 `OverflowError` | 局部最大值平移后再指数归一化，与 50 位 `Decimal` Oracle 误差 `<1e-6` | `src/golf_tee_rank/fairway_utility_scorer/utility_kernel.py:13` | `tests/test_fairway_utility_scorer.py::TestFairwayUtilityScorer::test_max_shift_softmax_matches_decimal_oracle_on_extreme_logits` |
| 空集与零正样本安全评测 (M7) | 全场封场导致开放时段为空或相关标签为空；常见误区：分母为 0 抛出 `ZeroDivisionError` 或返回假指标 | 显式短路返回 `NO_OPEN_TEES` / `EMPTY_RELEVANT_SET` 与空桶计数 | `src/golf_tee_rank/golf_rerank_ledger/tee_eval_metrics.py:31` | `tests/test_golf_rerank_ledger.py::TestGolfRerankLedger::test_all_closed_or_empty_open_tees_guard_avoids_zero_division` |
| 置信度校准与分布外拒识 (M1) | 分布外异常特征球道时段获得高置信度放行；常见误区：未校准 Sigmoid 直接把异常极值输出为 `0.999` | 计算 Mahalanobis z-半径 `ood_distance` 拦截超限样本并截断概率 | `src/golf_tee_rank/fairway_utility_scorer/utility_kernel.py:74` | `tests/test_fairway_utility_scorer.py::TestFairwayUtilityScorer::test_mahalanobis_ood_radius_blocks_extreme_feature_outlier` |
| 单条与拼批推理结果一致性 (M1) | `batch=1` 单独评估与 `batch=N` 混入异常值结果不一致；常见误区：使用批内统计归一化导致单条分数随同批数据改变 | 逐条独立内核计算，严禁跨样本批统计量耦合 | `src/golf_tee_rank/fairway_utility_scorer/utility_kernel.py:74` | `tests/test_fairway_utility_scorer.py::TestFairwayUtilityScorer::test_batch_one_vs_batch_n_utility_invariance` |
| 版本与参数变更缓存自动失效 (M6) | 发布新策略世代后下游继续复用旧缓存结果；常见误区：只改数据库参数而未失效下游衰减/分散/配额缓存 | 发布/回滚更新 SHA-256 `config_hash` 并触发 M2/M4/M5 缓存失效回调 | `src/golf_tee_rank/course_rank_versioner/epoch_registry.py:86` | `tests/test_course_rank_versioner.py::TestCourseRankVersioner::test_rollout_and_revert_broadcast_config_hash_invalidation` |

## 4. 核心不变式与一致性约束

- 配额守恒：任意非负槽位数 `sheet_slots` 均严格满足 `assigned_total == total_sheet_slots`。
- 批不变性：`score_single_tee` 与 `score_tee_batch` 在混入 OOD 异常样本时输出误差 `< 1e-9`。
- 跨模块失效：`course_rank_versioner` 每次发布或回滚后，`dew_window_decay`、`par_tier_spread`、`tee_cap_allocator` 失效计数器同步递增并在 `golf_rerank_ledger` 落账。

## 5. 运行边界与非目标范围

- 本系统定位为单机离线自足的检索/推荐核心引擎（CLI + 标准库 HTTP 服务），不依赖外部消息队列、分布式向量库或第三方 Python 运行时包。
- 持久化状态默认写入本地 SQLite WAL 数据库与原子 JSON 快照文件；容器部署支持纯标准库跨架构（`arm64` / `amd64`）无网运行。
