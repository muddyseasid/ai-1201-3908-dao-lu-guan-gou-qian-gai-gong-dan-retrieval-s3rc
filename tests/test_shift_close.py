"""M8 班次收工裁决回归：真实余窗、固定提前量、名额释放、接续分流与短单机会。"""
from unittest import TestCase

from gridmark.model import Candidate, ContractError, Request, record
from gridmark.shift_close.adjudication import build_rollover_queue, continuity_decision
from gridmark.shift_close.contracts import (CARRY_NEXT_SHIFT, RETURN_TO_REVIEW,
                                           ShiftConfig, closure_signature)
from gridmark.shift_close.timing import measure
from tests.fixture import Base, QUERY


AT = 10000


def load_reports(seconds, *, at=9990):
    return [{'source': 'a', 'at': at, 'seconds': seconds},
            {'source': 'b', 'at': at + 5, 'seconds': seconds}]


def work_order(key, *, title=None, ends=20000, starts=0, group='g', queue=10,
               clearance='rel', lead_label=True, work_node='site', closures=None,
               issuer_checks=None, roles=None, revision=1, attributes=None):
    attrs = {'load': load_reports(queue), 'clearance': clearance if lead_label else None}
    attrs.pop('clearance', None) if clearance is None else None
    if lead_label and clearance:
        attrs['clearance'] = clearance
    if work_node is not None:
        attrs['work_node'] = work_node
    if closures is not None:
        attrs['closures'] = closures
    if issuer_checks is not None:
        attrs['issuer_checks'] = issuer_checks
    if attributes:
        attrs.update(attributes)
    return {
        'key': key, 'revision': revision,
        'title': title or f'迁改工单{key}', 'body': f'迁改作业内容 {key}',
        'region': 'central', 'group': group, 'roles': roles or [],
        'tags': ['迁改'], 'facets': {'class': '迁改'},
        'starts': starts, 'ends': ends, 'attributes': attrs,
    }


def shift_policy(*, close_at=10100, next_start=15000, hop_seconds=100,
                short_seconds=120, short_chance=1, guard_lead=0,
                graph=None, closed=None, shift_extra=None, weights=None):
    shift = {'close_at': close_at, 'next_shift_start': next_start,
             'hop_seconds': hop_seconds, 'queue_default': 0,
             'short_seconds': short_seconds, 'urgency_horizon': 3600,
             'short_chance': short_chance}
    if shift_extra:
        shift.update(shift_extra)
    return {
        'aliases': {},
        'selection': {'weights': weights or {'g': 1}, 'max_per_group': 10,
                      'request_cap': 30},
        'guard': {'lead': guard_lead, 'clearances': {'rel': {'revision': 1}}},
        'signal': {},
        'operation': {'district_graph': graph if graph is not None else {'o': ['site'], 'site': []},
                      'closed_locations': closed or [], 'detour_hops': 6},
        'shift': shift,
    }


def registry_payload(records, policy=None, expected_epoch=0):
    return {'expected_epoch': expected_epoch, 'operator': 'test-desk',
            'records': records, 'policy': policy or shift_policy()}


def shift_request(*, request_id='shift-case', at=AT, query='迁改',
                  shift_end=10100, next_start=15000, facets=None, limit=10):
    body = {'query': query, 'actor': 'desk', 'at': at, 'limit': limit,
            'request_id': request_id}
    if shift_end is not None:
        body['shift_end'] = shift_end
    if next_start is not None:
        body['next_shift_start'] = next_start
    if facets:
        body['facets'] = facets
    return body


class TestShiftConfigParsing(TestCase):
    def test_missing_shift_section_means_disabled(self):
        config = ShiftConfig.from_policy({})
        self.assertFalse(config.enabled)
        self.assertEqual(config.hop_seconds, 60)
        self.assertEqual(config.short_seconds, 120)

    def test_request_window_overrides_policy_and_accepts_alias(self):
        policy = shift_policy(close_at=9000)
        request = Request.parse({'at': AT, 'close_at': 10500})
        config = ShiftConfig.for_request(request, policy)
        self.assertTrue(config.enabled)
        self.assertEqual(config.close_at, 10500)
        self.assertEqual(config.next_start, 15000)

    def test_facet_string_window_is_parsed(self):
        request = Request.parse({'at': AT, 'facets': {'shift_end': '10800'}})
        config = ShiftConfig.for_request(request, {})
        self.assertEqual(config.close_at, 10800)

    def test_policy_values_are_validated(self):
        with self.assertRaises(ContractError):
            ShiftConfig.from_policy({'shift': {'short_chance': 99}})
        with self.assertRaises(ContractError):
            ShiftConfig.from_policy({'shift': {'hop_seconds': 0}})

    def test_closure_signature_changes_with_road_rules(self):
        base = shift_policy(graph={'o': ['site']})
        changed = shift_policy(graph={'o': ['x'], 'x': ['site']})
        self.assertEqual(closure_signature(base), closure_signature(base))
        self.assertNotEqual(closure_signature(base), closure_signature(changed))
        closed = shift_policy(graph={'o': ['site']}, closed=['site'])
        self.assertNotEqual(closure_signature(base), closure_signature(closed))

    def test_policy_duration_derives_real_close_from_request_clock(self):
        policy = {'shift': {'duration': 300, 'hop_seconds': 30}}
        request = Request.parse({'at': 10000})
        config = ShiftConfig.for_request(request, policy)
        self.assertTrue(config.enabled)
        self.assertEqual(config.close_at, 10300)
        self.assertEqual(config.hop_seconds, 30)

    def test_request_alias_shift_close_at_is_recognized(self):
        request = Request.parse({'at': AT, 'shift_close_at': 10777})
        config = ShiftConfig.for_request(request, {})
        self.assertEqual(config.close_at, 10777)

    def test_nested_shift_window_object_is_recognized(self):
        request = Request.parse({'at': AT, 'shift': {'close_at': 10888,
                                                    'next_shift_start': 15000}})
        config = ShiftConfig.for_request(request, {})
        self.assertEqual((config.close_at, config.next_start), (10888, 15000))


class TestDeadlineSplit(TestCase):
    def setUp(self):
        self.policy = shift_policy(close_at=20000, hop_seconds=100, guard_lead=60)
        self.row = record(work_order('a', queue=60, ends=100000, work_node='site'))
        self.config = ShiftConfig(20000, None, hop_seconds=100, short_seconds=120)

    def test_review_and_dispatch_deadlines_are_not_the_same(self):
        review_request = Request.parse({'query': '迁改', 'at': AT})
        review = measure(Candidate('a', self.row, 1.0), review_request,
                         self.policy, self.config)
        self.assertEqual(review.kind, 'review')
        self.assertEqual(review.detour_seconds, 0)
        self.assertEqual(review.required_seconds, 120)  # lead 60 + queue 60
        self.assertEqual(review.deadline, 19880)
        self.assertEqual(review.release_deadline, 99940)  # ends - fixed lead

        dispatch_request = Request.parse(
            {'query': '迁改', 'at': AT, 'facets': {'dispatch_from': 'o'}})
        hit = Candidate('a', self.row, 1.0,
                       ({'type': 'operator_check', 'detour_hops': 2},))
        dispatch = measure(hit, dispatch_request, self.policy, self.config)
        self.assertEqual(dispatch.kind, 'dispatch')
        self.assertEqual(dispatch.detour_hops, 2)
        self.assertEqual(dispatch.detour_seconds, 200)
        self.assertEqual(dispatch.required_seconds, 320)
        self.assertEqual(dispatch.deadline, 19680)
        # 同一工单、同一真实余窗：派单截止因绕行段比审单早 exactly 绕行耗时
        self.assertEqual(dispatch.deadline, review.deadline - dispatch.detour_seconds)
        self.assertNotEqual(review.deadline, dispatch.deadline)
        # 固定提前量放行边界对两类完全一致，不被时间栈改写
        self.assertEqual(dispatch.release_deadline, review.release_deadline)

    def test_urgency_uses_real_margin(self):
        tight = ShiftConfig(close_at=10100, next_start=15000)
        timing = measure(Candidate('a', self.row, 1.0),
                         Request.parse({'query': '迁改', 'at': AT}),
                         self.policy, tight)
        self.assertTrue(timing.fits_window is False)
        self.assertEqual(timing.margin_seconds, timing.deadline - AT)
        self.assertEqual(timing.urgency, 1.0)


class TestContinuityAndGuard(TestCase):
    def config(self, **over):
        params = dict(close_at=10100, next_start=15000, short_chance=1)
        params.update(over)
        return ShiftConfig(**params)

    def test_validity_beyond_next_shift_is_continuable(self):
        row = {'ends': 16000}
        decision = continuity_decision(row, self.config())
        self.assertEqual(decision[0], CARRY_NEXT_SHIFT)
        self.assertTrue(decision[1])

    def test_validity_closing_before_next_shift_returns_to_review(self):
        row = {'ends': 14000}
        disposition, continuable, reasons = continuity_decision(row, self.config())
        self.assertEqual(disposition, RETURN_TO_REVIEW)
        self.assertFalse(continuable)
        self.assertIn('VALIDITY_CLOSES_BEFORE_NEXT_SHIFT', reasons)

    def test_mapping_defect_forces_review_even_if_window_carries(self):
        row = {'ends': 20000}
        disposition, _, reasons = continuity_decision(
            row, self.config(), operation_denial='WORK_NODE_UNMAPPED')
        self.assertEqual(disposition, RETURN_TO_REVIEW)
        self.assertEqual(reasons[0], 'OPERATION_WORK_NODE_UNMAPPED')

    def test_bounded_closure_clearing_before_next_shift_is_carried(self):
        row = {'ends': 20000, 'attributes': {'closures': [
            {'location': 'site', 'confirmed_at': 9990, 'closes': 10000,
             'clears': 14000, 'closed': True}]}}
        disposition, _, reasons = continuity_decision(
            row, self.config(), operation_denial='NO_APPROVED_DETOUR')
        self.assertEqual(disposition, CARRY_NEXT_SHIFT)
        self.assertIn('CLOSURE_CLEARS_BEFORE_NEXT_SHIFT', reasons)
        self.assertIn('ROUTE_REJUDGED_ON_RULE_CHANGE', reasons)

    def test_rollover_queue_reserves_short_opportunity_ahead_of_old_high_score(self):
        entries = [
            {'key': 'long-a', 'disposition': CARRY_NEXT_SHIFT, 'short_job': False,
             'urgency': 0.2, 'score': 9.9, 'kind': 'dispatch', 'reasons': []},
            {'key': 'short-b', 'disposition': CARRY_NEXT_SHIFT, 'short_job': True,
             'urgency': 0.1, 'score': 1.0, 'kind': 'review', 'reasons': []},
            {'key': 'short-c', 'disposition': CARRY_NEXT_SHIFT, 'short_job': True,
             'urgency': 0.9, 'score': 2.0, 'kind': 'review', 'reasons': []},
        ]
        queue, protected = build_rollover_queue(entries, self.config(short_chance=1))
        self.assertEqual(protected, ['short-c'])
        self.assertEqual(queue[0]['key'], 'short-c')
        self.assertTrue(queue[0]['short_opportunity'])
        # 其余单仍按真实紧迫度/分数重排，长单不被短单机会位挤出队列
        self.assertEqual([q['key'] for q in queue], ['short-c', 'long-a', 'short-b'])

        queue2, protected2 = build_rollover_queue(entries, self.config(short_chance=2))
        self.assertEqual(protected2, ['short-b', 'short-c'])  # 名单键稳定排序
        self.assertEqual([q['key'] for q in queue2], ['short-c', 'short-b', 'long-a'])


class TestShiftCloseEndToEnd(Base):
    def publish_payload(self, records, policy=None, expected_epoch=0):
        return self.desk.catalog.promote(registry_payload(records, policy, expected_epoch))

    def find(self, payload):
        return self.desk.find(payload)

    def test_released_orders_do_not_occupy_quota_but_roll_over(self):
        records = [
            work_order('fit-short', title='迁改可抢短单', queue=10, ends=20000),
            work_order('window-long', title='迁改排队久单', queue=150, ends=20000),
        ]
        self.publish_payload(records, shift_policy(close_at=10100, guard_lead=0))
        result = self.find(shift_request(request_id='fit-case'))
        block = result['shift']
        self.assertTrue(block['enabled'])
        # 只有余窗走得完的短单进入本班名额
        self.assertEqual([item['key'] for item in result['items']], ['fit-short'])
        self.assertEqual(result['allocation'], {'g': 1})
        self.assertEqual(block['occupied'], ['fit-short'])
        self.assertEqual(block['slot_pool'], ['fit-short'])
        self.assertEqual(block['counts']['window_fit'], 1)
        self.assertEqual(block['counts']['window_released'], 1)
        # 被刷下的长单没有消失：裁决留到下一班
        self.assertEqual(block['rollover'],
                         {'return_to_review': [], 'next_shift': ['window-long']})
        entry = block['adjudication'][0]
        self.assertEqual(entry['key'], 'window-long')
        self.assertEqual(entry['state'], 'window_released')
        self.assertEqual(entry['disposition'], CARRY_NEXT_SHIFT)
        self.assertIn('VALIDITY_CARRIES_TO_NEXT_SHIFT', entry['reasons'])
        # 兼容别名指向同一裁决块
        self.assertIs(result['shift_closeout'], block)
        self.assertIs(result['closeout'], block)

    def test_validity_ending_before_next_shift_returns_to_review(self):
        records = [work_order('expiring', title='迁改临期单', queue=150, ends=10500)]
        self.publish_payload(records, shift_policy(close_at=10100, next_start=15000, guard_lead=0))
        result = self.find(shift_request(request_id='review-case'))
        self.assertEqual(result['items'], [])
        self.assertEqual(result['status'], 'no_match')
        block = result['shift']
        self.assertEqual(block['rollover'],
                         {'return_to_review': ['expiring'], 'next_shift': []})
        entry = block['adjudication'][0]
        self.assertEqual(entry['disposition'], RETURN_TO_REVIEW)
        self.assertEqual(entry['reasons'], ['VALIDITY_CLOSES_BEFORE_NEXT_SHIFT'])

    def test_operation_defect_is_adjudicated_not_counted_away(self):
        records = [work_order('unmapped', title='迁改无测点单', queue=10, work_node=None)]
        policy = shift_policy(close_at=10100, graph={'o': ['site'], 'site': []})
        self.publish_payload(records, policy)
        result = self.find(shift_request(
            request_id='defect-case', facets={'dispatch_from': 'o'}))
        self.assertEqual(result['items'], [])
        self.assertEqual(result['filtered'].get('WORK_NODE_UNMAPPED'), 1)
        block = result['shift']
        self.assertEqual(block['rollover']['return_to_review'], ['unmapped'])
        entry = block['adjudication'][0]
        self.assertEqual(entry['state'], 'operation_denied')
        self.assertEqual(entry['operation_denial'], 'WORK_NODE_UNMAPPED')
        self.assertEqual(entry['disposition'], RETURN_TO_REVIEW)

    def test_review_and_dispatch_requests_produce_different_deadlines(self):
        records = [work_order('route-order', title='迁改绕行单', queue=10,
                              work_node='site', ends=20000)]
        policy = shift_policy(close_at=10400, hop_seconds=100, guard_lead=0,
                              graph={'o': ['site'], 'site': []})
        self.publish_payload(records, policy)
        review = self.find(shift_request(request_id='kind-review', shift_end=10400))
        dispatch = self.find(shift_request(
            request_id='kind-dispatch', shift_end=10400,
            facets={'dispatch_from': 'o'}))
        rt = review['shift']['deadlines']['route-order']
        dt = dispatch['shift']['deadlines']['route-order']
        self.assertEqual(rt['kind'], 'review')
        self.assertEqual(dt['kind'], 'dispatch')
        self.assertEqual(rt['deadline'] - dt['deadline'], 100)
        self.assertEqual(dt['detour_hops'], 1)
        # 派单结果的操作员证据附带绕行跳数，且入选条目自带收工裁决摘要
        dispatch_item = next(item for item in dispatch['items']
                              if item['key'] == 'route-order')
        evidence = [e for e in dispatch_item['evidence'] if e['type'] == 'operator_check']
        self.assertEqual(evidence[0]['detour_hops'], 1)
        self.assertEqual(dispatch_item['shift']['deadline'], dt['deadline'])
        self.assertTrue(dispatch_item['shift']['fits_window'])

    def test_missing_shift_window_preserves_legacy_decision_and_replay(self):
        self.publish()  # 仓库样本 register.json
        first = self.desk.find(QUERY)
        self.assertEqual(first['shift'], {'enabled': False, 'reason': 'SHIFT_WINDOW_UNDECLARED'})
        self.assertEqual([item['key'] for item in first['items']], ['backup', 'first'])
        second = self.desk.find(QUERY)
        self.assertEqual(second, first)

    def test_fixed_lead_release_gate_is_not_replaced_by_shift_stack(self):
        # 工单 ends=10050，固定提前量 lead=60：at=10000 时 10060 >= 10050，
        # M4 仍按固定提前量判 MISSED_RELEASE_CUTOFF；即使收工余窗很大也不放行。
        records = [work_order('lead-blocked', queue=10, ends=10050)]
        policy = shift_policy(close_at=20000, guard_lead=60)
        self.publish_payload(records, policy)
        result = self.find(shift_request(request_id='lead-gate'))
        self.assertEqual(result['items'], [])
        self.assertNotIn('lead-blocked', result['shift']['deadlines'])
        self.assertEqual(result['filtered'].get('MISSED_RELEASE_CUTOFF'), 1)
        # 对照：同一工单把 at 提前到 9900（9960 < 10050）即可放行并进入裁决
        earlier = self.find(shift_request(request_id='lead-gate-ok', at=9900,
                                          shift_end=20000))
        self.assertEqual([i['key'] for i in earlier['items']], ['lead-blocked'])

    def test_bad_shift_policy_fails_publication(self):
        records = [work_order('x')]
        payload = registry_payload(records, shift_policy(shift_extra={'short_chance': 99}))
        with self.assertRaises(ContractError):
            self.desk.catalog.promote(payload)
        self.assertEqual(self.desk.catalog.read().version, 0)

    def test_closure_rule_change_invalidates_old_ranking_and_short_keeps_chance(self):
        records = [
            work_order('short-one', title='迁改抢修短单', queue=10, work_node='site',
                       ends=20000),
            work_order('long-one', title='迁改长时作业单', queue=150, work_node='site',
                       ends=20000),
        ]
        blocked = shift_policy(close_at=10100, hop_seconds=10, guard_lead=0,
                               graph={'o': [], 'site': []})
        self.publish_payload(records, blocked)
        request = shift_request(request_id='closure-rejudge',
                                facets={'dispatch_from': 'o'})
        first = self.find(request)
        s1 = first['shift']
        self.assertFalse(s1['ranking']['rule_changed_since_last_run'])
        self.assertEqual(first['items'], [])
        self.assertEqual(set(s1['rollover']['next_shift']), {'short-one', 'long-one'})
        self.assertEqual(s1['rollover_queue'][0]['key'], 'short-one')
        self.assertTrue(s1['rollover_queue'][0]['short_opportunity'])
        digest_before = s1['closure_rule']['digest']

        # 封路规则变化（图上补出 o->site）：新激活代际，旧排位失效并重判
        opened = shift_policy(close_at=10100, hop_seconds=10, guard_lead=0,
                              graph={'o': ['site'], 'site': []})
        promoted = self.desk.catalog.promote(
            {'expected_epoch': 1, 'operator': 'test-desk', 'policy': opened})
        self.assertEqual(promoted['epoch'], 2)
        second = self.find(request)
        s2 = second['shift']
        self.assertNotEqual(s2['closure_rule']['digest'], digest_before)
        self.assertTrue(s2['ranking']['rule_changed_since_last_run'])
        self.assertTrue(s2['ranking']['old_ranking_invalidated'])
        # 重判后短单时间栈 10 排队 + 10 绕行 <= 100 余窗，拿到本班名额
        self.assertEqual([item['key'] for item in second['items']], ['short-one'])
        # 长单仍走不完余窗，被刷下但留在下一班名单
        self.assertEqual(s2['rollover']['next_shift'], ['long-one'])
        long_entry = s2['adjudication'][0]
        self.assertEqual(long_entry['key'], 'long-one')
        self.assertEqual(long_entry['disposition'], CARRY_NEXT_SHIFT)

    def test_carried_order_is_claimable_in_next_shift_replay(self):
        records = [work_order('carry-me', title='迁改接续短单', queue=150, ends=30000)]
        self.publish_payload(records, shift_policy(close_at=10100, next_start=15000,
                                                   guard_lead=0))
        first = self.find(shift_request(request_id='shift-one', shift_end=10100,
                                        next_start=15000))
        self.assertEqual(first['items'], [])
        self.assertEqual(first['shift']['rollover']['next_shift'], ['carry-me'])

        # 下一班在 15000 开工，给出新的收工余窗：同一工单沿现有检索重新裁决并占名额
        next_shift = self.find(shift_request(
            request_id='shift-two', at=15000, shift_end=16000, next_start=20000))
        self.assertEqual([item['key'] for item in next_shift['items']], ['carry-me'])
        self.assertEqual(next_shift['shift']['window']['remaining_seconds'], 1000)
        self.assertTrue(next_shift['shift']['deadlines']['carry-me']['fits_window'])

    def test_decision_is_idempotent_for_same_shift_request(self):
        records = [work_order('fit-short', queue=10, ends=20000)]
        self.publish_payload(records, shift_policy(close_at=10100, guard_lead=0))
        payload = shift_request(request_id='idempotent-shift')
        once = self.find(payload)
        twice = self.find(payload)
        self.assertEqual(twice, once)
        self.assertEqual(self.desk.receipts.summary(1)['requests'], 1)
