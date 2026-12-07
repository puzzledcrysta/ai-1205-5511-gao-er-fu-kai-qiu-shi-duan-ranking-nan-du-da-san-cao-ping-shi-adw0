# 架构与核心设计 · golf_tee_rank (5511)

- **运行栈**：Python 3.11 标准库（CLI + HTTP JSON API + SQLite WAL）
- **核心机制**：串联高尔夫时段效用与 OOD 拒识打分、半开草坪维护与露水窗口衰减、果岭开放仲裁、球道难度滑动窗分散、精确分数最大余额配额守恒，以及 `config_hash` 驱动的跨模块缓存失效。
- **业务场景**：球场运营与推荐算法工程师在露水清理/打孔维护临界时刻、霜冻锁场、极端 OOD 特征与策略热切换场景下检验开球表重排稳定性。

## 子系统与模块边界

| 子系统 | 核心职责 | 核心源码 | 单元测试 |
| --- | --- | --- | --- |
| 球道效用打分与校准 | 球道效用打分与校准；逐时段效用内核、稳定 Softmax、温度 ECE 校准与 Mahalanobis OOD 拦截 | `src/golf_tee_rank/fairway_utility_scorer/contracts.py` `src/golf_tee_rank/fairway_utility_scorer/utility_kernel.py` `src/golf_tee_rank/fairway_utility_scorer/service.py` | `tests/test_fairway_utility_scorer.py` |
| 露水与维护窗口衰减 | 露水与维护窗口衰减；半开区间 `[start_ts, end_ts)` 草坪维护黑窗判定与黄金时段指数衰减 | `src/golf_tee_rank/dew_window_decay/contracts.py` `src/golf_tee_rank/dew_window_decay/turf_window.py` `src/golf_tee_rank/dew_window_decay/service.py` | `tests/test_dew_window_decay.py` |
| 果岭开放规则仲裁 | 果岭开放规则仲裁；过滤霜冻/满员/维护阻塞时段，按显式规则权重执行确定性冲突仲裁 | `src/golf_tee_rank/green_open_reranker/contracts.py` `src/golf_tee_rank/green_open_reranker/open_slot_arbiter.py` `src/golf_tee_rank/green_open_reranker/service.py` | `tests/test_green_open_reranker.py` |
| 球道难度滑动分散 | 球道难度滑动分散；对锦标赛/度假村/短洞难度等级做滑动窗惩罚，分散同难度聚集 | `src/golf_tee_rank/par_tier_spread/contracts.py` `src/golf_tee_rank/par_tier_spread/difficulty_spread.py` `src/golf_tee_rank/par_tier_spread/service.py` | `tests/test_par_tier_spread.py` |
| 开球块配额守恒分配 | 开球块配额守恒分配；采用精确 `Fraction` 最大余额法分配早/午/黄昏开球块槽位 | `src/golf_tee_rank/tee_cap_allocator/contracts.py` `src/golf_tee_rank/tee_cap_allocator/hamilton_tee_quota.py` `src/golf_tee_rank/tee_cap_allocator/service.py` | `tests/test_tee_cap_allocator.py` |
| 球场策略世代版本库 | 球场策略世代版本库；SQLite WAL 乐观锁发布/回滚世代，计算 `config_hash` 并广播缓存失效 | `src/golf_tee_rank/course_rank_versioner/contracts.py` `src/golf_tee_rank/course_rank_versioner/epoch_registry.py` `src/golf_tee_rank/course_rank_versioner/service.py` | `tests/test_course_rank_versioner.py` |
| 开球重排评估账本 | 开球重排评估账本；统计 NDCG@K、MRR 与难度熵，防护空开放/零标签除零边界并持久化账本 | `src/golf_tee_rank/golf_rerank_ledger/contracts.py` `src/golf_tee_rank/golf_rerank_ledger/tee_eval_metrics.py` `src/golf_tee_rank/golf_rerank_ledger/service.py` | `tests/test_golf_rerank_ledger.py` |
| 订场确认与整组留位裁定 | 开球重排入口的订场确认；实际余位回写驱动难度打散与排序；四人组按距开球时长与替代时段裁定留位；SQLite 事务并发防超卖；重试幂等；霜冻退出原时段并保留原安排→当前去向账本 | `src/golf_tee_rank/booking_confirmation/contracts.py` `src/golf_tee_rank/booking_confirmation/group_hold_arbiter.py` `src/golf_tee_rank/booking_confirmation/booking_store.py` `src/golf_tee_rank/booking_confirmation/service.py` | `tests/test_booking_confirmation.py` |

## 关键工程约束与不变量

| 约束编号 | 边界场景与工程实现 | 实现位置 | 回归测试 |
| --- | --- | --- | --- |
| INV-01 | M3：黄金露水加分与仅车道惩罚同时命中同一时段：按 `(-weight, rule_name)` 排序确定主导规则并生成 `TeeRuleArbitration` | `src/golf_tee_rank/green_open_reranker/open_slot_arbiter.py:23` | `tests/test_green_open_reranker.py::TestGreenOpenReranker::test_multi_rule_priority_resolution_is_order_independent` |
| INV-02 | M2：开球时刻恰好落在维护窗口端点 `start_ts` 或 `end_ts`：采用半开区间 `[start_ts, end_ts)` 判定维护黑窗并隔离 `tee_ts <= now_ts` | `src/golf_tee_rank/dew_window_decay/turf_window.py:44` | `tests/test_dew_window_decay.py::TestDewWindowDecay::test_half_open_maintenance_window_blocks_start_and_opens_exact_end` |
| INV-03 | M5：三时段块均分 8 个开球槽位时发生舍入缺口：`Fraction` 精确分数 + Hamilton 最大余额补齐确保 `assigned_total == total_sheet_slots` | `src/golf_tee_rank/tee_cap_allocator/hamilton_tee_quota.py:30` | `tests/test_tee_cap_allocator.py::TestTeeCapAllocator::test_hamilton_tee_quota_conserves_exact_total_across_equal_thirds` |
| INV-04 | M1：Logits 达 `±450` 时 Softmax 发生指数溢出：局部最大值平移后再指数归一化，与 50 位 `Decimal` Oracle 误差 `<1e-6` | `src/golf_tee_rank/fairway_utility_scorer/utility_kernel.py:13` | `tests/test_fairway_utility_scorer.py::TestFairwayUtilityScorer::test_max_shift_softmax_matches_decimal_oracle_on_extreme_logits` |
| INV-05 | M7：全场封场导致开放时段为空或相关标签为空：显式短路返回 `NO_OPEN_TEES` / `EMPTY_RELEVANT_SET` 与空桶计数 | `src/golf_tee_rank/golf_rerank_ledger/tee_eval_metrics.py:31` | `tests/test_golf_rerank_ledger.py::TestGolfRerankLedger::test_all_closed_or_empty_open_tees_guard_avoids_zero_division` |
| INV-06 | M1：分布外异常特征球道时段获得高置信度放行：计算 Mahalanobis z-半径 `ood_distance` 拦截超限样本并截断概率 | `src/golf_tee_rank/fairway_utility_scorer/utility_kernel.py:74` | `tests/test_fairway_utility_scorer.py::TestFairwayUtilityScorer::test_mahalanobis_ood_radius_blocks_extreme_feature_outlier` |
| INV-07 | M1：`batch=1` 单独评估与 `batch=N` 混入异常值结果不一致：逐条独立内核计算，严禁跨样本批统计量耦合 | `src/golf_tee_rank/fairway_utility_scorer/utility_kernel.py:74` | `tests/test_fairway_utility_scorer.py::TestFairwayUtilityScorer::test_batch_one_vs_batch_n_utility_invariance` |
| INV-08 | M6：发布新策略世代后下游继续复用旧缓存结果：发布/回滚更新 SHA-256 `config_hash` 并触发 M2/M4/M5 缓存失效回调 | `src/golf_tee_rank/course_rank_versioner/epoch_registry.py:86` | `tests/test_course_rank_versioner.py::TestCourseRankVersioner::test_rollout_and_revert_broadcast_config_hash_invalidation` |
| INV-09 | 并发确认不同订场同一时段超卖：所有“读余位→扣减→落账”在单个 `BEGIN IMMEDIATE` 事务内，扣减使用 `WHERE baseline-booked-held >= ?` 条件更新并校验 `rowcount`，SQLite 写锁串行化 | `src/golf_tee_rank/booking_confirmation/booking_store.py` | `tests/test_booking_confirmation.py::TestBookingConfirmationService::test_concurrent_distinct_bookings_never_oversell` |
| INV-10 | 同一订场重试重复确认/占位：`booking_id` 主键 + `idempotency_key` 部分唯一索引，事务内先查回放；留位按 `hold_id`/幂等键/同组活跃留位去重；同组至多一条活跃留位 | `src/golf_tee_rank/booking_confirmation/booking_store.py` `src/golf_tee_rank/booking_confirmation/service.py` | `tests/test_booking_confirmation.py::TestBookingConfirmationService::test_same_booking_retry_is_idempotent` |
| INV-11 | 四人组留位裁定确定性：余位够整组→`confirm_full`；无余位→`no_remaining_spots`；有替代时段→`alternative_slot_available`；距开球小于 `min_lead_minutes`→`tee_too_soon_to_gather`；过点开球→`past_tee_time`；其余 `hold` 全部现存余位，多候选按 `(-arbiter_score, tee_ts, -remaining, tee_id)` 选一个 | `src/golf_tee_rank/booking_confirmation/group_hold_arbiter.py` | `tests/test_booking_confirmation.py::TestGroupHoldArbiter` |
| INV-12 | 突发霜冻后受影响已确认订场退出原时段且账本可查原安排与当前去向：单事务内释放原时段占用、更新状态、按映射改派目标时段（余量不足整笔回滚），只增事件记录 `frost_booking_exit`/`booking_rebooked`，以 `frost_event_id` 幂等回放 | `src/golf_tee_rank/booking_confirmation/booking_store.py` | `tests/test_booking_confirmation.py::TestBookingConfirmationService::test_frost_disruption_exits_original_and_records_destination` |
| INV-13 | 实际余位参与重排：`rerank_tee_sheet` 先同步基线、处理随表订场与留位，再把账本 `remaining_spots` 经 `dataclasses.replace` 回写 `TeeSlotCandidate.open_spots` 后进入打分/仲裁/打散/配额；被留位冻结到 0 的时段以 `group_hold_reserved` 原因闭环 | `src/golf_tee_rank/__init__.py` | `tests/test_booking_confirmation.py::TestRerankEntryBookingIntegration` |
