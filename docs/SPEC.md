# 道路管沟迁改工单检索接口契约

## 请求与状态

`at`、`starts`、`ends` 使用同一时钟的整数秒，区间包含开始、不包含结束。`region` 与 `roles` 由运营入口提供。`actor` 表示业务主体，`request_id` 是一次决定的幂等键，在同一个激活代际内必须绑定相同请求体。

`records[]` 是登记的完整修订，含 `key`、`revision`、`title`、`body`、有效区间、敏感角色、展示分组、标签、分面和业务属性。删除写入 `remove[]`，元素只需业务键和新修订号。发版、回滚和实时冻结均比较 `expected_epoch`。固定 `version` 标识内容版本，`epoch` 则在激活内容版本或实时冻结变化时前进。

## 决策

- 匹配现场或公开发放许可的版本与角色，并计算最迟可领时间。
- 按变更键更新倒排项，打分使用可见集合内 BM25 统计量。
- 每个来源仅取最新有效观测，由中位数和 MAD 统计预计负载。在线得分是候选相关性与信号权重之积。`signals.origins` 声明各信号来源及退化原因计数。
- 核对有效验签，搜索避开封路的最短到场路径。通过的条目在 `operator_check` 证据中附带该场景的计算结果。
- 按组权重使用最大余数法分配位置，可在类别稀缺时回收容量。候选分数必须有限，`selection_metrics` 来自当前可见集合及最终展示条目。
- 班次收工裁决（M8）在上述链路之后运行：放行仍只按 `guard.lead` 固定提前量判定，等待（M3 负载估计秒数）与绕行（M7 跳数 × `shift.hop_seconds`）只进入时间栈与折分，不回写放行截止。请求可用 `shift_end`（别名 `close_at`/`shift_close`）与 `next_shift_start`（别名 `next_start`）声明本班收工与下一班起点，策略 `shift` 段提供同名默认与 `hop_seconds`、`queue_default`、`short_seconds`、`urgency_horizon`、`short_chance`。未声明收工时刻时 `shift.enabled=false`，配额输入与历史结果完全一致。
- 每张单计算 `lead_seconds + queue_seconds + detour_seconds` 的时间栈与真实余窗 `close_at-at`：走不完三段的单标记 `fits_window=false`，不进入 M5 配额池、不占名额；`release_deadline=ends-lead` 是固定提前量放行边界，`deadline=close_at-required` 是按类别倒推的本班截止——无 `facets.dispatch_from` 的审单没有绕行段，有出发点的派单额外计入绕行，两者截止必然不同（存在绕行时相差 `detour_seconds`）。紧迫度 `urgency` 按到该截止的真实余量归一。
- 被余窗刷下或被 M7 拒绝的单不消失：`shift.adjudication` 逐单给出 `state`（`window_released`/`operation_denied`）、时间分量与裁决；`shift.rollover.return_to_review` 收退回事务性待核的单（有效区间不覆盖下一班 horizon，或 `WORK_NODE_UNMAPPED`/`INSPECTION_PENDING`/`CONTRACTOR_CLEARANCE_REQUIRED`/`INVALID_OPERATION_FIELDS` 等硬缺陷），`shift.rollover.next_shift` 收仍可接续的单（有效区间越过 horizon，或阻塞仅为本班余窗/当前路由）。`shift.rollover_queue` 是封路规则变化、旧排位随激活代际失效后的重判队列：短单（排队秒数 ≤ `short_seconds`）先占 `short_chance` 个机会位，其余按真实紧迫度与分数重排，`short_job_guard.protected_keys` 标明受保护短单。`shift.closure_rule.digest` 为封路图/固定封路/步行上限指纹，跨代际同 `request_id` 重判时 `ranking.rule_changed_since_last_run` 与 `old_ranking_invalidated` 置真。响应同时以 `shift_closeout`、`closeout` 为同一裁决块的别名键。

## 返回状态

- `ready` 返回可执行的条目，`no_match` 返回空列表和解释字段。
- 发布回执中的 `rejected` 标识未进入状态的坏行，歧义变更与陈旧输入分别返回 422 与 409。
- 不可见的条目由后台在召回前排除。实时冻结在回滚时继续生效。已提交的决定可以通过原来相同条件重试，当前登记代际变化后使用新状态重新求值。

## 本地样本

`register.json` 初始化在班记录以及策略，`request.json` 重放带新旧井号映射的停工管沟移交记录，`late_changes.json` 同时携带修订、撤回和期限上下界颠倒的坏行。`hold.json` 适合交接时临时冻结备用项。`shift_review_request.json` 与 `shift_dispatch_request.json` 分别重放临收工的无出发点审单（短单走不完余窗、裁决留班）和带 `dispatch_from=north` 的派单（计入封路绕行）。
