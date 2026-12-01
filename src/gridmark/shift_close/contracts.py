"""班次收工裁决：真实余窗、时间栈、接续裁决与短单机会。

检索放行仍只认 work_clearance 的固定提前量；本模块不改变召回、打分与配额
排位，只在现有检索结果之上裁决“本班能不能走完放行/排队/绕行”，并把被余窗
刷下的工单分流为退回待核或留到下一班。
"""
from dataclasses import dataclass
from typing import Mapping

from ..model import ContractError, fingerprint, integer, mapping


REVIEW = 'review'
DISPATCH = 'dispatch'

RETURN_TO_REVIEW = 'RETURN_TO_REVIEW'
CARRY_NEXT_SHIFT = 'CARRY_NEXT_SHIFT'
THIS_SHIFT = 'THIS_SHIFT'

# 裁决原因码
WINDOW_INSUFFICIENT = 'WINDOW_REMAINING_INSUFFICIENT'
VALIDITY_CARRIES = 'VALIDITY_CARRIES_TO_NEXT_SHIFT'
VALIDITY_CLOSES = 'VALIDITY_CLOSES_BEFORE_NEXT_SHIFT'
QUOTA_OR_FLOOR = 'QUOTA_OR_SCORE_FLOOR'
CLOSURE_RULE_REJUDGE = 'ROUTE_REJUDGED_ON_RULE_CHANGE'
CLOSURE_CLEARS = 'CLOSURE_CLEARS_BEFORE_NEXT_SHIFT'

# 需要桌面复核/补证的操作类拒绝，不能仅凭余窗接续
RECHECK_OPERATION_CODES = frozenset({
    'CONTRACTOR_CLEARANCE_REQUIRED',
    'INSPECTION_PENDING',
    'WORK_NODE_UNMAPPED',
    'INVALID_OPERATION_FIELDS',
})

SHIFT_SECTION = 'shift'


def _optional_int(raw, label, minimum=0, maximum=2**53 - 1):
    if raw is None:
        return None
    return integer(raw, label, minimum, maximum)


def _facet_int(facets, names):
    for name in names:
        value = facets.get(name)
        if value is None:
            continue
        if type(value) is int:
            return integer(value, name)
        text = str(value).strip()
        if text.lstrip('-').isdigit():
            return integer(int(text), name)
        raise ContractError(f'{name}: INVALID_INTEGER')
    return None


@dataclass(frozen=True)
class ShiftConfig:
    """本班收工窗口与时间栈参数。

    ``close_at`` 是收工时刻；缺省时收工裁决关闭，检索结果与旧行为完全一致。
    ``next_start`` 是下一班开始时刻，用于判断工单有效性能否接续；缺省时以
    收工时刻作为接续 horizon。
    """

    close_at: int | None
    next_start: int | None
    hop_seconds: int = 60
    queue_default: int = 0
    short_seconds: int = 120
    urgency_horizon: int = 3600
    short_chance: int = 1
    duration: int | None = None

    @property
    def enabled(self) -> bool:
        return self.close_at is not None

    @property
    def continuity_horizon(self) -> int | None:
        return self.next_start if self.next_start is not None else self.close_at

    @classmethod
    def from_policy(cls, policy: Mapping) -> 'ShiftConfig':
        settings = mapping(policy.get(SHIFT_SECTION, {}), SHIFT_SECTION)

        def opt_int(*names, minimum=0, maximum=2**53 - 1):
            for name in names:
                if settings.get(name) is not None:
                    return _optional_int(settings.get(name), f'shift.{names[0]}', minimum, maximum)
            return None

        duration = opt_int('duration', 'shift_duration', 'shift_length',
                           minimum=1, maximum=604800)
        return cls(
            opt_int('close_at', 'shift_end', 'close'),
            opt_int('next_start', 'next_shift_start'),
            integer(settings.get('hop_seconds', 60), 'shift.hop_seconds', 1, 86400),
            integer(settings.get('queue_default', 0), 'shift.queue_default', 0, 86400),
            integer(settings.get('short_seconds', 120), 'shift.short_seconds', 1, 86400),
            integer(settings.get('urgency_horizon', 3600), 'shift.urgency_horizon', 1, 86400),
            integer(settings.get('short_chance', 1), 'shift.short_chance', 0, 30),
            duration,
        )

    @classmethod
    def for_request(cls, request, policy: Mapping) -> 'ShiftConfig':
        base = cls.from_policy(policy)
        close_at = request.shift_end
        if close_at is None:
            close_at = _facet_int(request.facets, ('shift_end', 'close_at', 'shift_close',
                                                    'shift_end_at', 'close_time'))
        next_start = request.next_shift_start
        if next_start is None:
            next_start = _facet_int(request.facets, ('next_shift_start', 'next_start'))
        if close_at is None and base.close_at is not None:
            close_at = base.close_at
        if close_at is None and base.duration is not None:
            # 策略只给班次时长时，收工时刻由同一时钟的 at 推出真实余窗。
            close_at = request.at + base.duration
        if next_start is None and base.next_start is not None:
            next_start = base.next_start
        return cls(close_at, next_start, base.hop_seconds, base.queue_default,
                   base.short_seconds, base.urgency_horizon, base.short_chance,
                   base.duration)

    def public(self) -> dict:
        return {'close_at': self.close_at, 'next_shift_start': self.next_start,
                'hop_seconds': self.hop_seconds, 'queue_default': self.queue_default,
                'short_seconds': self.short_seconds, 'urgency_horizon': self.urgency_horizon,
                'short_chance': self.short_chance, 'duration': self.duration}


def closure_signature(policy: Mapping) -> str:
    """封路规则指纹：图、固定封路点与步行上限任一变化都会改变指纹。"""
    operation = mapping(policy.get('operation', {}), 'operation')
    graph = operation.get('district_graph', {})
    closed = operation.get('closed_locations', [])
    payload = {
        'district_graph': graph if isinstance(graph, dict) else {},
        'closed_locations': sorted(closed) if isinstance(closed, (list, tuple)) else closed,
        'detour_hops': operation.get('detour_hops', 6),
        'inspection_validity': operation.get('inspection_validity', 3600),
    }
    return fingerprint(payload)


def clamp01(value: float) -> float:
    return min(1.0, max(0.0, value))
