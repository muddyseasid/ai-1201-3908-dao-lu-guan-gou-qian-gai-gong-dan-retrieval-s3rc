"""班次收工裁决的顶层兼容入口，实现位于 :mod:`gridmark.shift_close`。"""
from .shift_close import (CARRY_NEXT_SHIFT, RETURN_TO_REVIEW, Closeout, ShiftConfig,
                          Timing, adjudicate_shift, closure_signature, measure, validate)
from .shift_close.adjudication import build_rollover_queue, continuity_decision

adjudicate_closeout = adjudicate_shift
closeout_shift = adjudicate_shift

__all__ = ['ShiftConfig', 'Timing', 'Closeout', 'adjudicate_shift',
           'adjudicate_closeout', 'closeout_shift', 'validate', 'measure',
           'closure_signature', 'build_rollover_queue', 'continuity_decision',
           'RETURN_TO_REVIEW', 'CARRY_NEXT_SHIFT']
