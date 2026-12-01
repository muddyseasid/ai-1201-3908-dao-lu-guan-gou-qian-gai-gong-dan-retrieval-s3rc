"""班次收工裁决的 shift_queue 侧入口。

收工余窗、时间栈与接续分流的实现位于 :mod:`gridmark.shift_close`；
本模块提供按班次队列语义命名的再导出，原有 M5 配额算法保持不变。
"""
from ..shift_close.adjudication import build_rollover_queue, continuity_decision
from ..shift_close.contracts import (CARRY_NEXT_SHIFT, RETURN_TO_REVIEW, ShiftConfig,
                                     closure_signature)
from ..shift_close.service import Closeout, adjudicate_shift, validate
from ..shift_close.timing import Timing, measure

adjudicate_closeout = adjudicate_shift
build_shift_closeout = adjudicate_shift
shift_window_config = ShiftConfig

__all__ = ['ShiftConfig', 'Timing', 'Closeout', 'adjudicate_shift',
           'adjudicate_closeout', 'build_shift_closeout', 'shift_window_config',
           'validate', 'measure', 'closure_signature', 'build_rollover_queue',
           'continuity_decision', 'RETURN_TO_REVIEW', 'CARRY_NEXT_SHIFT']
