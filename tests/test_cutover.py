import time
import unittest

from service.domain import strategy, workflow
from service.errors import ServiceError
from tests.test_operator import OperatorSetup


class CutoverReviewTests(OperatorSetup, unittest.TestCase):
    REVIEW = 'review-craft-rotation-cutover'

    def setUp(self):
        self.start()
        self.prepare()
        self.feed()
        self.new_edition = self.invoke('stage', {
            **self.stage,
            'name': 'second-publication',
            'holdout_bp': 0,
            'entries': [
                *self.stage['entries'][:2],
                {'key': 'kiln-stop', 'label': 'kiln-stop operations unit', 'craft': 'kiln',
                 'lanes': ['lane-2'], 'from': 35800, 'until': 40800,
                 'duration_minutes': 12, 'capacity': 18, 'accessible': True},
            ],
        })['edition']

    def condition(self, receipt, *, at=110):
        return {**self.request, 'receipt': receipt, 'at': at}

    def review(self, run, conditions, **extra):
        data = {'run': run, 'edition': self.new_edition, 'epoch': 1, 'at': 130,
                'conditions': conditions, **extra}
        return self.invoke(self.REVIEW, data)

    def feed_kiln(self, *, visitors=2):
        self.invoke('bind', {'scope': self.request['scope'], 'key': 'kiln-stop',
                             'expected_generation': 0, 'at': 105})
        self.invoke('observe', {'scope': self.request['scope'], 'key': 'kiln-stop',
                                'generation': 1, 'sequence': 1, 'schema': 1, 'at': 106,
                                'payload': {'present': True, 'visitors': visitors}})

    def test_publish_is_blocked_without_a_passed_review(self):
        with self.assertRaises(ServiceError) as raised:
            self.invoke('publish', {'edition': self.new_edition, 'epoch': 1, 'at': 140})
        self.assertEqual(raised.exception.code, 'missing_cutover_review')
        active = self.invoke('active-edition', {})
        self.assertEqual((active['edition'], active['epoch']), (1, 1))

    def test_identical_inputs_under_both_editions_are_promotable_and_explainable(self):
        result = self.review('run-1', [self.condition('c-1')])
        self.assertTrue(result['passed'])
        self.assertEqual(result['decision'], 'promotable')
        self.assertEqual(result['coverage_cells'], 1)
        self.assertEqual(result['unsafe'], 0)
        detail = self.invoke('read-cutover-review', {'run': 'run-1'})
        comparison = detail['evidence'][0]['comparison']
        self.assertEqual(comparison['old_selected'], self.alternate)
        self.assertEqual(comparison['new_selected'], self.alternate)
        self.assertEqual(comparison['reason'], 'same_stop')
        self.assertIn('kiln-stop', comparison['added'])

    def test_retry_does_not_create_a_second_set_of_evidence(self):
        first = self.review('run-2', [self.condition('c-1')])
        second = self.review('run-2', [self.condition('c-1')])
        self.assertFalse(first['replayed'])
        self.assertTrue(second['replayed'])
        self.assertEqual(second['conditions'], 1)
        with self.app.storage.connection() as db:
            rows = db.execute('SELECT count(*) FROM cutover_evidence WHERE run=?', ('run-2',)).fetchone()[0]
            runs = db.execute('SELECT count(*) FROM cutover_review').fetchone()[0]
        self.assertEqual(rows, 1)
        self.assertEqual(runs, 1)

    def test_reusing_a_run_with_different_inputs_is_rejected(self):
        self.review('run-3', [self.condition('c-1')])
        with self.assertRaises(ServiceError) as raised:
            self.review('run-3', [self.condition('c-1'), self.condition('c-2', at=111)])
        self.assertEqual(raised.exception.code, 'review_run_conflict')

    def test_unproven_new_stop_stealing_mature_traffic_makes_the_review_unsafe(self):
        # The active edition serves regular traffic (holdout=0); an empty new stall has
        # more free seats and would overtake the mature candidate without the guard rule.
        regular = self.invoke('stage', {**self.stage, 'name': 'regular-publication',
                                        'holdout_bp': 0, 'scope_floor': 1})['edition']
        self.invoke(self.REVIEW, {'run': 'regular-run', 'edition': regular, 'epoch': 1,
                                  'at': 112, 'conditions': [self.condition('regular-c', at=111)]})
        self.invoke('publish', {'edition': regular, 'epoch': 1, 'at': 115})
        candidate = self.invoke('stage', {
            **self.stage, 'name': 'third-publication', 'holdout_bp': 0, 'scope_floor': 1,
            'entries': [
                *self.stage['entries'][:2],
                {'key': 'kiln-stop', 'label': 'kiln-stop operations unit', 'craft': 'kiln',
                 'lanes': ['lane-2'], 'from': 35800, 'until': 40800,
                 'duration_minutes': 12, 'capacity': 18, 'accessible': True},
            ],
        })['edition']
        self.feed_kiln()
        # Give the mature candidate a labelled sample so its maturity is established.
        self.invoke('decide', {**self.request, 'receipt': 'mature-result', 'at': 116})
        self.invoke('feedback', {'receipt': 'mature-result', 'event': 'mature-feedback',
                                 'at': 117, 'received': 118, 'label': 'stayed_for_demo'})
        result = self.invoke(self.REVIEW, {'run': 'run-4', 'edition': candidate, 'epoch': 2,
                                           'at': 130, 'conditions': [self.condition('c-1')]})
        self.assertFalse(result['passed'])
        self.assertEqual(result['decision'], 'blocked')
        self.assertEqual(result['unsafe'], 1)
        detail = self.invoke('read-cutover-review', {'run': 'run-4'})
        comparison = detail['evidence'][0]['comparison']
        self.assertEqual(comparison['new_selected'], 'kiln-stop')
        self.assertEqual(comparison['reason'], 'unproven_new_overtakes_mature')
        with self.assertRaises(ServiceError) as raised:
            self.invoke('publish', {'edition': candidate, 'epoch': 2, 'at': 140})
        self.assertEqual(raised.exception.code, 'missing_cutover_review')

    def test_passed_review_is_the_single_promotion_result(self):
        self.review('run-5', [self.condition('c-1')])
        moved = self.invoke('publish', {'edition': self.new_edition, 'epoch': 1, 'at': 140})
        self.assertEqual(moved, {'edition': self.new_edition, 'epoch': 2, 'changed': True})
        active = self.invoke('active-edition', {})
        self.assertEqual(active['edition'], self.new_edition)

    def test_evidence_is_rejected_once_live_inputs_change(self):
        self.review('run-6', [self.condition('c-1')])
        self.invoke('observe', {**self.frames[1], 'sequence': 2, 'schema': 77, 'at': 135})
        with self.assertRaises(ServiceError) as raised:
            self.invoke('publish', {'edition': self.new_edition, 'epoch': 1, 'at': 140})
        self.assertEqual(raised.exception.code, 'review_evidence_stale')

    def test_failed_promotion_keeps_old_edition_and_its_receipts_continuable(self):
        issued = self.invoke('decide', self.request)
        self.review('run-7', [self.condition('c-1')])
        # Concurrent publication moved the head; the stale promotion must not switch anything.
        self.invoke('observe', {**self.frames[1], 'sequence': 2, 'schema': 77, 'at': 135})
        with self.assertRaises(ServiceError):
            self.invoke('publish', {'edition': self.new_edition, 'epoch': 1, 'at': 140})
        active = self.invoke('active-edition', {})
        self.assertEqual((active['edition'], active['epoch']), (1, 1))
        receipt = self.invoke('read-decision-receipt', {'receipt': self.request['receipt']})
        self.assertTrue(receipt['is_active_epoch'])
        self.assertEqual(receipt['receipt']['edition'], issued['edition'])
        self.assertTrue(self.invoke('decide', self.request)['reused'])

    def test_restore_returns_to_old_edition_and_keeps_receipts_queryable(self):
        self.invoke('decide', self.request)
        self.review('run-8', [self.condition('c-1')])
        self.invoke('publish', {'edition': self.new_edition, 'epoch': 1, 'at': 140})
        restored = self.invoke('restore-edition', {'edition': 1, 'epoch': 2, 'at': 150})
        self.assertEqual(restored, {'edition': 1, 'epoch': 3, 'changed': True})
        receipt = self.invoke('read-decision-receipt', {'receipt': self.request['receipt']})
        self.assertEqual(receipt['receipt']['edition'], 1)
        self.assertEqual(receipt['receipt']['epoch'], 1)
        self.assertFalse(receipt['is_active_epoch'])
        history = self.invoke('edition-history', {'limit': 10})['history']
        self.assertEqual([row['operation'] for row in history], ['restore', 'publish', 'publish'])

    def test_review_requires_a_future_edition_and_current_epoch(self):
        with self.assertRaises(ServiceError) as raised:
            self.review('run-9', [self.condition('c-1')], edition=1)
        self.assertEqual(raised.exception.code, 'review_requires_future_edition')
        with self.assertRaises(ServiceError) as raised:
            self.review('run-10', [self.condition('c-1')], epoch=7)
        self.assertEqual(raised.exception.code, 'stale_review_epoch')

    def test_two_hundred_conditions_return_within_two_seconds(self):
        conditions = [self.condition(f'bulk-{index}', at=110 + index % 5) for index in range(200)]
        started = time.perf_counter()
        result = self.review('run-bulk', conditions)
        elapsed = time.perf_counter() - started
        self.assertEqual(result['conditions'], 200)
        self.assertLess(elapsed, 2.0)
        with self.app.storage.connection() as db:
            rows = db.execute('SELECT count(*) FROM cutover_evidence WHERE run=?',
                              ('run-bulk',)).fetchone()[0]
        self.assertEqual(rows, 200)

    def test_coverage_floor_blocks_a_single_street_when_the_edition_requires_two(self):
        stricter = self.invoke('stage', {**self.stage, 'name': 'stricter-publication',
                                        'scope_floor': 2, 'holdout_bp': 0})['edition']
        result = self.invoke(self.REVIEW, {'run': 'run-floor', 'edition': stricter, 'epoch': 1,
                                           'at': 130, 'conditions': [self.condition('c-1')]})
        self.assertFalse(result['passed'])
        self.assertEqual(result['coverage_cells'], 1)
        self.assertEqual(result['scope_floor'], 2)

    def test_review_validates_its_condition_batch(self):
        for payload in (
            {'run': 'bad-1', 'edition': self.new_edition, 'epoch': 1, 'at': 130, 'conditions': []},
            {'run': 'bad-2', 'edition': self.new_edition, 'epoch': 1, 'at': 130,
             'conditions': [self.condition(f'dup-{i}') for i in range(201)]},
        ):
            with self.assertRaises(ServiceError) as raised:
                self.invoke(self.REVIEW, payload)
            self.assertEqual(raised.exception.status, 422)
        with self.assertRaises(ServiceError) as raised:
            self.invoke(self.REVIEW, {'run': 'bad-3', 'edition': self.new_edition, 'epoch': 1,
                                      'at': 130, 'conditions': [self.condition('x'),
                                                                self.condition('x')]})
        self.assertEqual(raised.exception.status, 422)

    def test_reading_an_unknown_review_is_a_404(self):
        with self.assertRaises(ServiceError) as raised:
            self.invoke('read-cutover-review', {'run': 'never-run'})
        self.assertEqual(raised.exception.status, 404)

    def test_review_evidence_survives_an_application_restart(self):
        self.review('run-restart', [self.condition('c-1')])
        from service.application import Application
        self.app = Application(self.database, workflow.configure, workflow.ACTIONS,
                              workflow.REPLAY_ACTIONS)
        detail = self.invoke('read-cutover-review', {'run': 'run-restart'})
        self.assertEqual(detail['conditions'], 1)
        self.assertEqual(detail['evidence'][0]['receipt'], 'c-1')
        # The persisted pass still gates a successful promotion after the restart.
        moved = self.invoke('publish', {'edition': self.new_edition, 'epoch': 1, 'at': 140})
        self.assertEqual(moved['epoch'], 2)

    def test_exploration_flow_may_route_to_a_new_stop_without_marking_unsafe(self):
        # The active edition keeps holdout=10000: exploratory traffic is allowed to use
        # a newly introduced stall, so the same move must not be treated as unsafe.
        self.feed_kiln()
        self.invoke('decide', {**self.request, 'receipt': 'mature-result'})
        self.invoke('feedback', {'receipt': 'mature-result', 'event': 'mf',
                                 'at': 112, 'received': 113, 'label': 'stayed_for_demo'})
        result = self.review('run-explore', [self.condition('c-1')])
        detail = self.invoke('read-cutover-review', {'run': 'run-explore'})
        comparison = detail['evidence'][0]['comparison']
        self.assertTrue(comparison['bucket'] < 10000)
        self.assertFalse(comparison['unsafe'])
        self.assertTrue(result['passed'])


if __name__ == '__main__':
    unittest.main()
