"""班次收工裁决服务：在现有检索链路之后产出 ``shift`` 裁决块。

用法见 ``gridmark.flow.Inquiry.decide``：

1. M1-M7 照常产出信号调整后的候选 ``scored`` 与操作员核对通过的 ``checked``；
2. ``adjudicate_shift`` 计算每张单的真实余窗、时间栈与两类截止，并给出
   “本班可占名额”的候选池 ``fit_pool``；
3. 现有 M5 配额只在 ``fit_pool`` 上分配，走不完三段的单不占名额；
4. ``Closeout.build_block`` 汇总被刷下单的接续裁决、退回/留班名单与短单机会队列。

未声明收工时刻（请求与策略都没有 ``shift_end/close_at``）时裁决关闭，
配额输入与响应保持历史行为。
"""
from dataclasses import dataclass, field

from ..crew_load.contracts import Cohort
from ..model import ContractError
from ..permit_detours.permit_detours_rules import check as detour_check, settings as detour_settings
from .adjudication import build_rollover_queue, continuity_decision
from .contracts import (CARRY_NEXT_SHIFT, RETURN_TO_REVIEW, ShiftConfig,
                        closure_signature)
from .timing import safe_measure


def validate(policy):
    """发布期校验 shift 策略段（与其他组件一样在 compile 时执行）。"""
    return ShiftConfig.from_policy(policy)


@dataclass
class Closeout:
    config: ShiftConfig
    timings: dict
    denied: dict
    scores: dict
    rows: dict
    checked_keys: frozenset
    prior_closure_digest: str | None = None
    enabled: bool = True
    fit_pool: list = field(default_factory=list)

    def _entry(self, key, *, state, operation_denial=None, kind=None, origin=None):
        timing = self.timings.get(key)
        row = self.rows.get(key, {})
        effective_denial = operation_denial
        if effective_denial is None and timing is not None and timing.detour_status.startswith((
                'NO_APPROVED', 'WORK_NODE', 'INSPECTION', 'SHIFT', 'CONTRACTOR', 'INVALID')):
            effective_denial = timing.detour_status
        disposition, continuable, reasons = continuity_decision(row, self.config, effective_denial)
        score = self.scores.get(key)
        entry_kind = kind or (timing.kind if timing else 'review')
        entry_origin = origin if origin is not None else (timing.origin if timing else None)
        return {
            'key': key,
            'title': row.get('title'),
            'group': row.get('group'),
            'kind': entry_kind,
            'origin': entry_origin,
            'state': state,
            'short_job': bool(timing.short_job) if timing else False,
            'score': round(score, 7) if isinstance(score, (int, float)) else score,
            'required_seconds': timing.required_seconds if timing else None,
            'remaining_seconds': timing.remaining_seconds if timing else None,
            'margin_seconds': timing.margin_seconds if timing else None,
            'urgency': timing.urgency if timing else 1.0,
            'deadline': timing.deadline if timing else None,
            'release_deadline': timing.release_deadline if timing else None,
            'detour_hops': timing.detour_hops if timing else None,
            'detour_seconds': timing.detour_seconds if timing else None,
            'queue_seconds': timing.queue_seconds if timing else None,
            'lead_seconds': timing.lead_seconds if timing else None,
            'operation_denial': operation_denial,
            'disposition': disposition,
            'continuable': continuable,
            'reasons': reasons,
        }

    def annotate_items(self, screen) -> dict:
        """把每张入选单的余窗/截止摘要挂到 M5 渲染条目上（附加键，不改排位）。"""
        if not self.enabled:
            return screen
        for item in screen.get('items', []) or []:
            timing = self.timings.get(item['key'])
            if timing is None:
                continue
            item['shift'] = {
                'kind': timing.kind, 'origin': timing.origin,
                'deadline': timing.deadline,
                'release_deadline': timing.release_deadline,
                'remaining_seconds': timing.remaining_seconds,
                'margin_seconds': timing.margin_seconds,
                'required_seconds': timing.required_seconds,
                'lead_seconds': timing.lead_seconds,
                'queue_seconds': timing.queue_seconds,
                'detour_hops': timing.detour_hops,
                'detour_seconds': timing.detour_seconds,
                'urgency': timing.urgency,
                'short_job': timing.short_job,
                'fits_window': timing.fits_window,
            }
        return screen

    def build_block(self, screen, snapshot, request) -> dict:
        if not self.enabled:
            return {'enabled': False, 'reason': 'SHIFT_WINDOW_UNDECLARED'}

        items = screen.get('items', []) or []
        occupied = [item['key'] for item in items]
        occupied_set = set(occupied)

        deadlines = {key: timing.public() for key, timing in self.timings.items()}

        adjudication = []
        # 1) 通过 M7 核对、但余窗走不完三段的单：不进配额，进入接续裁决。
        for key, timing in self.timings.items():
            if key in occupied_set or timing.fits_window:
                continue
            adjudication.append(self._entry(key, state='window_released'))
        # 2) M7 硬核对未通过、因而根本不在 checked 里的单：不能只剩一个计数。
        origin = request.facets.get('dispatch_from')
        for key, denial in self.denied.items():
            if key in occupied_set:
                continue
            adjudication.append(self._entry(
                key, state='operation_denied', operation_denial=denial,
                kind='dispatch' if origin else 'review', origin=origin or None))

        # 稳定顺序：余窗刷下单按紧迫度/分数，操作拒绝按 key。
        adjudication.sort(key=lambda e: (0 if e['state'] == 'window_released' else 1,
                                        -float(e['urgency'] or 0), e['key']))

        review_keys = [e['key'] for e in adjudication if e['disposition'] == RETURN_TO_REVIEW]
        carry_keys = [e['key'] for e in adjudication if e['disposition'] == CARRY_NEXT_SHIFT]
        queue, protected = build_rollover_queue(adjudication, self.config)

        digest = closure_signature(snapshot.policy)
        rule_changed = bool(self.prior_closure_digest and self.prior_closure_digest != digest)
        operation_limits = detour_settings(snapshot.policy.get('operation', {}))
        window = {'at': request.at, 'close_at': self.config.close_at,
                  'next_shift_start': self.config.next_start,
                  'remaining_seconds': self.config.close_at - request.at}
        counts = {
            'retrieved': len(self.scores),
            'operation_accepted': len(self.checked_keys),
            'window_fit': len(self.fit_pool),
            'occupied': len(occupied),
            'window_released': sum(1 for key in self.checked_keys
                                   if (timing := self.timings.get(key)) is not None
                                   and not timing.fits_window),
            'operation_denied': len(self.denied),
            'return_to_review': len(review_keys),
            'next_shift': len(carry_keys),
            'short_jobs': sum(1 for timing in self.timings.values() if timing.short_job),
        }
        return {
            'enabled': True,
            'window': window,
            'timing_policy': self.config.public(),
            'closure_rule': {
                'digest': digest,
                'graph_nodes': sorted(operation_limits.connections),
                'closed_locations': sorted(operation_limits.crossings),
                'detour_hops_limit': operation_limits.crew_depth,
            },
            'ranking': {
                'epoch': snapshot.epoch,
                'version': snapshot.version,
                'basis': 'current_generation',
                'closure_digest': digest,
                'previous_closure_digest': self.prior_closure_digest,
                'rule_changed_since_last_run': rule_changed,
                'old_ranking_invalidated': rule_changed,
                'recomputed': True,
            },
            'deadlines': deadlines,
            'slot_pool': [hit.key for hit in self.fit_pool],
            'occupied': occupied,
            'adjudication': adjudication,
            'rollover': {'return_to_review': review_keys, 'next_shift': carry_keys},
            'rollover_queue': queue,
            'short_job_guard': {'threshold_seconds': self.config.short_seconds,
                               'reserved_chance': self.config.short_chance,
                               'protected_keys': protected},
            'counts': counts,
        }


def adjudicate_shift(snapshot, request, scored, checked, *, prior_closure_digest=None):
    config = ShiftConfig.for_request(request, snapshot.policy)
    checked_by_key = {hit.key: hit for hit in checked}
    # 配额与排位使用 M7 折分后的 checked 分数；被操作核对拒绝的单保留信号分数。
    scores = {hit.key: hit.score for hit in scored}
    for hit in checked:
        scores[hit.key] = hit.score
    rows = snapshot.rows
    if not config.enabled:
        return Closeout(config=config, timings={}, denied={}, scores=scores, rows=rows,
                        checked_keys=frozenset(checked_by_key),
                        prior_closure_digest=prior_closure_digest, enabled=False,
                        fit_pool=list(checked))

    timings = {}
    for hit in scored:
        # 已通过 M7 的单从带 operator_check 证据的 checked 副本计量，绕行跳数才可见。
        source = checked_by_key.get(hit.key, hit)
        timing = safe_measure(source, request, snapshot.policy, config)
        if timing is not None:
            timings[hit.key] = timing

    checked_keys = frozenset(checked_by_key)
    limits = detour_settings(snapshot.policy.get('operation', {}))
    denied = {}
    for hit in scored:
        if hit.key in checked_keys:
            continue
        try:
            verdict = detour_check(hit.row, request, limits, Cohort())
        except ContractError:
            denied[hit.key] = 'INVALID_OPERATION_FIELDS'
            continue
        if verdict.denial:
            denied[hit.key] = verdict.denial

    fit_pool = [hit for hit in checked
                if (timing := timings.get(hit.key)) is not None and timing.fits_window]
    return Closeout(config=config, timings=timings, denied=denied, scores=scores, rows=rows,
                    checked_keys=checked_keys, prior_closure_digest=prior_closure_digest,
                    enabled=True, fit_pool=fit_pool)
