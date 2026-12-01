"""接续裁决与封路规则重判后的短单机会。

裁决只看工单自身是否还能接续：
- 有效区间能覆盖下一班起点（或收工时刻），且没有必须桌面补证的硬缺陷，
  则留到下一班（CARRY_NEXT_SHIFT）；
- 有效窗口在下一班前关闭，或存在测绘/验签/承包类硬缺陷，则退回待核
  （RETURN_TO_REVIEW）。

封路规则变化会带来新激活代际，现有 RunKey 按 epoch 隔离回执，旧排位不会被
复用；重判队列在普通紧迫/分数排序前，为短单保留 ``short_chance`` 个机会位，
避免临收工被时间栈刷下的短单在重判中被旧高分长单彻底淹没。
"""
from .contracts import (CARRY_NEXT_SHIFT, RETURN_TO_REVIEW, CLOSURE_CLEARS,
                        CLOSURE_RULE_REJUDGE, VALIDITY_CARRIES,
                        VALIDITY_CLOSES, RECHECK_OPERATION_CODES)


def closure_clears_before(row, horizon) -> bool:
    """工单自带的限时封路公告是否在接续 horizon 前解除。"""
    if horizon is None:
        return False
    notices = row.get('attributes', {}).get('closures', [])
    if not isinstance(notices, list):
        return False
    for raw in notices:
        if not isinstance(raw, dict):
            continue
        try:
            closes = raw.get('closes')
            clears = raw.get('clears')
            confirmed = raw.get('confirmed_at')
            if type(closes) is not int or type(clears) is not int or type(confirmed) is not int:
                continue
            if clears <= closes:
                continue
            if raw.get('closed') is False:
                continue
            if clears <= horizon:
                return True
        except (TypeError, ValueError):
            continue
    return False


def continuity_decision(row, config, operation_denial=None):
    """返回 (disposition, continuable, reasons)。"""
    if operation_denial in RECHECK_OPERATION_CODES:
        return RETURN_TO_REVIEW, False, [f'OPERATION_{operation_denial}']

    horizon = config.continuity_horizon
    if horizon is None:
        # 裁决启用时 close_at 必然存在；这里仅作防御。
        return CARRY_NEXT_SHIFT, True, [VALIDITY_CARRIES]

    if row['ends'] > horizon:
        reasons = [VALIDITY_CARRIES]
        if operation_denial == 'NO_APPROVED_DETOUR':
            if closure_clears_before(row, horizon):
                reasons.append(CLOSURE_CLEARS)
            reasons.append(CLOSURE_RULE_REJUDGE)
        elif operation_denial == 'SHIFT_NOT_AUTHORIZED':
            reasons.append('SHIFT_CHECKPOINT_RETRY_NEXT_SHIFT')
        return CARRY_NEXT_SHIFT, True, reasons

    return RETURN_TO_REVIEW, False, [VALIDITY_CLOSES]


def rollover_rank_key(entry):
    return (-float(entry.get('urgency') or 0.0),
            -float(entry.get('score') if entry.get('score') is not None else 0.0),
            entry['key'])


def build_rollover_queue(entries, config):
    """短单机会位 + 真实余窗紧迫度排序，返回 (queue, protected_keys)。"""
    carry = [entry for entry in entries if entry.get('disposition') == CARRY_NEXT_SHIFT]
    short_carry = sorted((entry for entry in carry if entry.get('short_job')),
                         key=rollover_rank_key)
    reserved = short_carry[:max(0, config.short_chance)]
    reserved_keys = {entry['key'] for entry in reserved}
    rest = sorted((entry for entry in carry if entry['key'] not in reserved_keys),
                  key=rollover_rank_key)
    queue = []
    for position, entry in enumerate([*reserved, *rest], start=1):
        queue.append({
            'key': entry['key'],
            'position': position,
            'kind': entry.get('kind'),
            'short_job': bool(entry.get('short_job')),
            'short_opportunity': entry['key'] in reserved_keys,
            'urgency': entry.get('urgency'),
            'score': entry.get('score'),
            'disposition': entry['disposition'],
            'reasons': entry.get('reasons', []),
        })
    return queue, sorted(reserved_keys)
