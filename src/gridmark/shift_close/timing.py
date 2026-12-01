"""把固定提前量、排队估计与绕行耗时折成同一时间栈，并计算两类截止。

每张单同时给出两个截止：
- ``release_deadline = ends - lead``：M4 固定提前量放行边界，审单与派单一致，
  放行判定本身不被本模块改写；
- ``deadline = close_at - (lead + queue + detour)``：按真实收工余窗倒推的本班
  截止。审单（请求没有 ``facets.dispatch_from``）绕行段为 0；派单带出发点并计入
  封路图跳数对应的秒数，因此同一工单在两类请求下的 ``deadline`` 必然不同。

这里的时间栈只用于收工名额裁决与紧迫度，不回写 work_clearance 的放行判定，
也不改动候选分数（等待/绕行的折分仍由 crew_load 与 permit_detours 完成）。
"""
import math
from dataclasses import asdict, dataclass

from ..crew_load.contracts import SignalPolicy
from ..crew_load.load_estimator import admissible_reports, configure as configure_load, robust_wait
from ..model import ContractError
from ..work_clearance.clearance import compile_rules
from .contracts import DISPATCH, REVIEW, ShiftConfig, clamp01


@dataclass(frozen=True)
class Timing:
    key: str
    kind: str
    origin: str | None
    lead_seconds: int
    queue_seconds: int
    queue_estimate: float
    queue_provenance: str
    detour_hops: int | None
    detour_seconds: int
    detour_status: str
    required_seconds: int
    remaining_seconds: int
    release_deadline: int
    deadline: int
    margin_seconds: int
    urgency: float
    short_job: bool
    fits_window: bool

    def public(self) -> dict:
        return asdict(self)


def release_lead(row, policy) -> int:
    guard = policy.get('guard', {}) if isinstance(policy, dict) else {}
    controls, baseline = compile_rules(guard)
    label = row['attributes'].get('clearance')
    if label is None:
        return baseline
    requirement = controls.get(label)
    return requirement.lead if requirement is not None else baseline


def queue_estimate(row, request, policy, config: ShiftConfig) -> tuple[int, float, str]:
    """复用 M3 的最新有效观测与中位数/MAD 稳健估计，得到排队（当班负载）秒数。"""
    signal_policy = SignalPolicy.parse(policy)
    limits = configure_load(signal_policy)
    reports = admissible_reports(row['attributes'].get('load', []), request, signal_policy, limits)
    if len(reports) < limits.minimum_reports:
        return config.queue_default, float(config.queue_default), 'SHIFT_QUEUE_DEFAULT'
    reserve = row['attributes'].get('measurement_tolerance', 1)
    if type(reserve) is not int or not 0 <= reserve <= 65:
        reserve = 1
    expected, _spread = robust_wait(reports, reserve)
    seconds = max(0, int(math.ceil(expected)))
    return seconds, round(expected, 6), 'LOAD_MEDIAN'


def detour_of(hit, request, config: ShiftConfig) -> tuple[int | None, int, str]:
    """从 M7 操作员核对证据取绕行跳数；无出发点的审单没有绕行段。"""
    origin = request.facets.get('dispatch_from')
    if not origin:
        return None, 0, 'DESK_REVIEW'
    hops = None
    for evidence in hit.evidence:
        if evidence.get('type') == 'operator_check' and 'detour_hops' in evidence:
            hops = evidence['detour_hops']
            break
    if hops is None:
        return None, 0, 'DETOUR_EVIDENCE_MISSING'
    return int(hops), int(hops) * config.hop_seconds, 'DETOUR_ROUTE'


def urgency_of(margin_seconds: int, horizon: int) -> float:
    # 紧迫度按“真实余窗”（到本单类别截止的剩余秒数）归一，余窗越小越紧迫。
    if margin_seconds <= 0:
        return 1.0
    return round(clamp01(1.0 - margin_seconds / max(1, horizon)), 6)


def measure(hit, request, policy, config: ShiftConfig) -> Timing:
    row = hit.row
    origin = request.facets.get('dispatch_from')
    kind = DISPATCH if origin else REVIEW
    lead = release_lead(row, policy)
    queue_seconds, queue_value, provenance = queue_estimate(row, request, policy, config)
    hops, detour_seconds, detour_status = detour_of(hit, request, config)

    required = lead + queue_seconds + detour_seconds
    remaining = config.close_at - request.at if config.close_at is not None else 0
    # 固定提前量放行边界（M4 同一规则）：at + lead < ends，最迟放行时刻为 ends - lead。
    release_deadline = row['ends'] - lead
    # 本班截止按类别时间栈从真实收工时刻倒推：审单无绕行段，派单含绕行段，
    # 因此同一工单在两类请求下的截止必然相差绕行耗时（存在绕行时）。
    deadline = config.close_at - required if config.close_at is not None else release_deadline
    margin = deadline - request.at
    urgency = urgency_of(margin, config.urgency_horizon)
    short_job = queue_seconds <= config.short_seconds
    fits = required <= remaining
    return Timing(
        key=hit.key, kind=kind, origin=origin or None, lead_seconds=lead,
        queue_seconds=queue_seconds, queue_estimate=queue_value, queue_provenance=provenance,
        detour_hops=hops, detour_seconds=detour_seconds, detour_status=detour_status,
        required_seconds=required, remaining_seconds=remaining,
        release_deadline=release_deadline, deadline=deadline,
        margin_seconds=margin, urgency=urgency,
        short_job=short_job, fits_window=fits,
    )


def safe_measure(hit, request, policy, config: ShiftConfig) -> Timing | None:
    try:
        return measure(hit, request, policy, config)
    except ContractError:
        return None
