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
| `group_waiting_for_spots` | `booking_confirmation`（`GroupHoldArbiter`） | 四人组余位不足、无替代时段且距开球 ≥ `min_lead_minutes`，裁定 `hold` 全部实际余位 |
| `alternative_slot_available` | `booking_confirmation` | 整组还有别的时段，当前余位释放给拼组散客 |
| `tee_too_soon_to_gather` | `booking_confirmation` | 距开球小于留位下限（默认 60 分钟），来不及凑齐，释放余位 |
| `past_tee_time` / `no_remaining_spots` / `full_spots_available` | `booking_confirmation` | 过点开球 / 已无实际余位 / 余位够整组可直接确认 |
| `group_hold_reserved` | `golf_tee_rank` 协调层 | 重排闭环中某时段实际余位为 0 且全部由活跃整组留位冻结 |
| `slot_oversold`（HTTP 409） | `booking_confirmation` | 并发确认或改派导致时段余位不足，条件更新失败并回滚事务 |
| `sudden_frost` | `booking_confirmation` | 突发霜冻中断原因码；受影响订场退出原时段并记录 `frost_booking_exit` / `booking_rebooked` 事件 |

## 4. 订场确认契约（booking_confirmation）

- **库存不变式**：`remaining_spots = baseline_spots - booked_spots - held_spots >= 0`；`baseline_spots` 由开球重排表首次同步登记，后续同步只刷新 `tee_ts/par_tier` 描述字段，不覆盖占用。
- **并发防超卖**：确认 / 留位 / 霜冻改派均在 `BEGIN IMMEDIATE` 事务内执行条件扣减 `UPDATE ... SET booked_spots/held_spots = ... WHERE baseline - booked - held >= ?` 并校验 `rowcount == 1`，失败抛 `SlotOversellFault` 并回滚；多线程并发不同 `booking_id` 时成功数恰等于初始余位数。
- **幂等**：订场以 `booking_id` 为主键、`idempotency_key` 为部分唯一索引；重试返回同一回执且 `replayed=true`，不新增占用与 `booking_confirmed` 事件。留位以 `hold_id` / 幂等键 / `(course_id, group_id)` 活跃留位去重，同一整组至多一条活跃留位。霜冻以 `frost_event_id` 为主键去重，重放返回已落账结果且不重复退出 / 改派。
- **留位裁定阈值**：`GroupHoldPolicy(min_lead_minutes=60.0, hold_ttl_minutes=120.0, select_best=True)`；边界 `lead_minutes == min_lead_minutes` 仍判定 `hold`。多候选选择键为 `(-arbiter_score, tee_ts, -remaining_spots, tee_id)`，与候选输入顺序无关。
- **霜冻账本可追溯**：`booking_ledger_events` 为只增事件表（`event_seq` 自增），每笔订场可经 `booking_trail(booking_id)` 查到 `booking_confirmed` → `frost_booking_exit` → `booking_rebooked`（或停留 `exited` 且 `current_tee_id` 为空表示待改派）；`booking_records.original_tee_id` 永久保留原时段，`current_tee_id` 记录当前去向。
- **重排入口集成**：`GolfTeeCoordinator.rerank_tee_sheet` 接受可选 `bookings` / `booking_confirmations` 与 `group_hold` 载荷，先同步基线、处理确认与裁定，再以账本实际余位替换候选 `open_spots` 后进入既有七模块流水线；响应新增 `booking_confirmations`、`group_hold_results`、`availability`，`ranked_tees` 每项带 `remaining_spots`。
