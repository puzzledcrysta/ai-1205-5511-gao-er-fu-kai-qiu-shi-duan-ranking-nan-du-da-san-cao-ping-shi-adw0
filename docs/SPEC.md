# 规格契约文档 · golf_tee_rank

## 1. 数据结构契约

- **`TeeSlotCandidate`**：`tee_id: str`, `course_loop: str`, `tee_block: str`, `par_tier: str`, `tee_ts: int`, `open_spots: int`, `frost_hold: bool`, `cart_path_only: bool`, 浮点特征 `booking_cvr_prior`, `handicap_slope_fit`, `pace_of_play_score`, `green_fee_value`, `weather_comfort`, `cart_friction`（所有浮点特征均须满足 `math.isfinite`，否则触发 `CorruptTeeSlotFault`）。
- **`CourseEpochSpec`**：包含 `course_id`, `epoch_num`, 规范化 SHA-256 `config_hash`、效用权重、温度参数、OOD 半径阈值、露水衰减参数、果岭规则权重、难度分散参数及开球块配额比。
- **跨模块边界**：七个子包之间仅通过 `__init__.py`、`contracts.py`、`service.py` 交互，严禁引用兄弟子包私有算法实现文件。

## 2. 数学定义与数值容限

- **稳定 Softmax**：`p_i = exp(v_i / tau - max(v / tau)) / sum_j exp(v_j / tau - max(v / tau))`，相对 50 位 `Decimal` 参考结果逐元素最大绝对误差 `< 1e-6`。
- **OOD 距离与温度校准**：`d_ood = sqrt(sum_f ((x_f - mu_f) / sigma_f)^2)`；当 `d_ood > ood_radius_limit` 或 `|utility| > 22.0` 时触发 `ood_blocked = True`，订场概率被截断至 `<= min(confidence_floor, 0.10)`。
- **半开维护黑窗**：维护窗口 `[start_ts, end_ts)` 当 `start_ts <= tee_ts < end_ts` 时判定阻塞；`tee_ts == end_ts` 视为草坪维护完毕可开放开球。
- **分数精确最大余额法**：基于 `fractions.Fraction` 计算精确理论槽位 `exact = sheet_slots * ratio / sum(ratios)`，取整数下界后按余数降序分配差额，确保 `assigned_total == total_sheet_slots`。
- **缓存哈希失效**：`dew_window_decay`、`par_tier_spread` 与 `tee_cap_allocator` 均以 `(epoch_num, config_hash)` 键控内部缓存，收到 `course_rank_versioner` 的哈希变更广播后立即清零重建。

## 3. 分桶状态与诊断原因码

| 状态/原因码 | 产生模块 | 触发条件 |
|---|---|---|
| `ood_radius_exceeded` | `fairway_utility_scorer` | OOD 欧氏 z-距离超过 `ood_radius_limit` |
| `below_confidence_floor` | `fairway_utility_scorer` | 校准后订场概率低于 `confidence_floor` |
| `maintenance_blackout` | `green_open_reranker` | `tee_ts` 落入半开维护区间 `[start_ts, end_ts)` |
| `past_tee_time` | `green_open_reranker` | `tee_ts <= now_ts` |
| `frost_hold` | `green_open_reranker` | 球场处于霜冻延误锁定 |
| `no_open_spots` | `green_open_reranker` | `open_spots <= 0` |
| `NO_OPEN_TEES` | `golf_rerank_ledger` | 全场均被关闭导致开放候选为空 |
| `EMPTY_RELEVANT_SET` | `golf_rerank_ledger` | 未提供相关开球时段标签集 |
| `ZERO_RELEVANT_HITS` | `golf_rerank_ledger` | 终排前 K 位未命中任何标签项 |
