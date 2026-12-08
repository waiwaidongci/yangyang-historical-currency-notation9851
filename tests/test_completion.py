"""Regression tests for context-aware mark completion (补字建议)."""
from http.client import HTTPConnection
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from threading import Thread
import unittest
from unittest import mock

from service.application import Application
from service.domain import completion, workflow
from service.errors import ServiceError
from service.http_api import ApiServer


def table(record_id, region='Arbitration Reach', ledger='Record Hall',
          start=1860, end=1890, denominations=None, base='minim'):
    return {
        'id': record_id, 'region': region, 'ledger': ledger, 'base_unit': base,
        'start_year': start, 'end_year': end,
        'denominations': denominations or {'a': '10'},
        'authority': f'{ledger} folio {record_id}',
    }


class CompletionTestBase(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / 'completion.sqlite3'
        self.app = Application(self.path, workflow.configure, workflow.ACTIONS,
                               workflow.REPLAY_ACTIONS)

    def stage(self, entries, packet='completion-packet'):
        return self.app.dispatch('stage-ledger-table',
                                 {'packet': packet, 'source': 'completion test',
                                  'entries': entries})[0]

    def activate(self, packet='completion-packet', expected=0):
        return self.app.dispatch('activate-ledger-table',
                                 {'packet': packet, 'expected_version': expected})[0]

    def suggest(self, payload, action='suggest-ledger-completion'):
        return self.app.dispatch(action, payload)[0]

    def flag(self, record, incident='hold-case', effect='block', sequence=0):
        return self.app.dispatch('flag-evidence', {
            'incident': incident, 'record': record, 'effect': effect,
            'cause': 'test withdrawal', 'expected_incident_sequence': sequence})[0]

    def case_count(self):
        with self.app.storage.connection() as db:
            return db.execute('SELECT COUNT(*) FROM suggestion_case').fetchone()[0]


class SuggestionContractTests(CompletionTestBase):
    def test_one_unique_primary_one_alternative_and_rejection_reasons(self):
        self.stage([
            table('tbl-c', denominations={'c': '12', 'm': '1', 'g': '144'}),
        ])
        self.activate()
        result = self.suggest({'region': 'Arbitration Reach', 'year': 1870,
                               'ledger': 'Record Hall', 'fragment': ''})
        self.assertEqual(result['outcome'], 'completion_suggested')
        primary = result['primary']
        alternative = result['alternative']
        self.assertIsNotNone(primary)
        self.assertIsNotNone(alternative)
        self.assertNotEqual(primary['mark'], alternative['mark'])
        self.assertEqual(result['primary_mark'], primary['mark'])
        self.assertEqual(result['alternative_mark'], alternative['mark'])
        # Exactly the ranked candidates plus explicit per-symbol reasons.
        marks = [item['mark'] for item in result['candidates']]
        self.assertEqual(len(marks), len(set(marks)))
        self.assertIn(primary['mark'], marks)
        self.assertIn(alternative['mark'], marks)
        self.assertTrue(primary['reason_code'])
        self.assertTrue(primary['reason'])
        for item in result['not_selected']:
            self.assertTrue(item['reason_code'])
            self.assertTrue(item['reason'])
            self.assertNotIn(item['mark'], (primary['mark'], alternative['mark']))
        self.assertEqual({entry['mark'] for entry in result['not_selected_reasons']},
                         {item['mark'] for item in result['not_selected']})
        # Policy evidence is exposed for the evidence-based arbitration.
        decision = result['decision']
        self.assertIn(primary['mark'], decision['archive_ranking'])
        self.assertIn(primary['mark'], decision['accounting_ranking'])
        self.assertIn(decision['chosen_by'], {
            'consensus', 'archive_frequency_dominant', 'unique_conversion',
            'combined_evidence'})

    def test_fragment_prefix_narrows_candidates(self):
        self.stage([table('tbl-c', denominations={'c': '12', 'm': '1', 'g': '144'})])
        self.activate()
        result = self.suggest({'region': 'Arbitration Reach', 'year': 1870,
                               'fragment': 'c'})
        self.assertEqual([c['mark'] for c in result['candidates']], ['c'])
        self.assertEqual(result['primary_mark'], 'c')
        self.assertIsNone(result['alternative'])
        self.assertIsNone(result['alternative_mark'])

    def test_empty_region_returns_structured_empty_result(self):
        result = self.suggest({'region': 'Nowhere Zone', 'year': 1870})
        self.assertEqual(result['outcome'], 'no_completion_candidate')
        self.assertIsNone(result['primary'])
        self.assertIsNone(result['alternative'])
        self.assertEqual(result['candidates'], [])
        self.assertEqual(result['not_selected'], [])


class PerformanceAndScopeTests(CompletionTestBase):
    def test_twelve_same_region_ledgers_return_within_300_ms(self):
        entries = []
        for index in range(1, 13):
            entries.append(table(
                f'perf-ledger-{index:02d}', region='Perf Region',
                ledger=f'Perf Book {index:02d}',
                denominations={'a': str(index), 'b': str(100 + index),
                                'c': str(1000 + index)}))
        self.stage(entries, packet='perf-twelve')
        self.assertEqual(self.activate('perf-twelve')['record_count'], 12)
        payload = {'region': 'Perf Region', 'year': 1870, 'fragment': ''}
        self.suggest(payload)  # warm up SQLite/page caches
        timings = []
        for _ in range(5):
            started = time.perf_counter()
            result = self.suggest(payload)
            timings.append(time.perf_counter() - started)
        self.assertLess(max(timings), 0.300, f'timings={timings}')
        self.assertIsNotNone(result['primary'])
        self.assertIsNotNone(result['alternative'])
        # All twelve tables contributed evidence to the region scan.
        self.assertEqual(result['version'], 1)
        self.assertGreaterEqual(result['primary']['region_frequency'], 1)

    def test_primary_and_alternative_share_region_and_pinned_version(self):
        self.stage([
            table('east-1', region='East Zone', ledger='East Book',
                  denominations={'e': '1', 'x': '2'}),
            table('west-1', region='West Zone', ledger='West Book',
                  denominations={'w': '1'}),
        ], packet='zone-packet')
        self.activate('zone-packet')
        self.stage([table('east-2', region='East Zone', ledger='East Book',
                          denominations={'x': '3', 'n': '9'})], packet='zone-packet-2')
        self.activate('zone-packet-2', expected=1)

        current = self.suggest({'region': 'East Zone', 'year': 1870, 'fragment': ''})
        self.assertEqual(current['version'], 2)
        for choice in (current['primary'], current['alternative']):
            self.assertEqual(choice['region'], 'east-zone')
            self.assertEqual(choice['version'], 2)
        self.assertIn('n', [c['mark'] for c in current['candidates']])

        pinned = self.suggest({'region': 'East Zone', 'year': 1870,
                               'fragment': '', 'version': 1})
        self.assertEqual(pinned['version'], 1)
        self.assertNotIn('n', [c['mark'] for c in pinned['candidates']])
        for choice in (pinned['primary'], pinned['alternative']):
            self.assertEqual(choice['region'], 'east-zone')
            self.assertEqual(choice['version'], 1)


class EvidenceArbitrationTests(CompletionTestBase):
    def test_archive_dominant_same_ledger_frequency_beats_conflicting_unique_pick(self):
        entries = []
        for i in range(1, 7):
            denominations = {'a': '10' if i <= 3 else '11'}
            if i in (1, 2):  # the accounting-style unique mark appears only twice
                denominations['b'] = '2'
            entries.append(table(f'arch-a-{i}', denominations=denominations))
        entries.append(table('arch-u-1', denominations={'u': '7'}))
        self.stage(entries, packet='archive-packet')
        self.activate('archive-packet')
        result = self.suggest({'region': 'Arbitration Reach', 'year': 1870,
                               'ledger': 'Record Hall', 'fragment': ''})
        decision = result['decision']
        self.assertEqual(decision['archive_winner'], 'a')
        self.assertEqual(decision['accounting_winner'], 'b')
        self.assertEqual(decision['chosen_by'], 'archive_frequency_dominant')
        self.assertEqual(result['primary_mark'], 'a')
        self.assertFalse(result['primary']['unique_conversion'])
        self.assertEqual(result['primary']['distinct_ratios'], ['10', '11'])
        self.assertEqual(result['primary']['ledger_frequency'], 6)
        # The losing accounting recommendation is the single alternative.
        self.assertEqual(result['alternative_mark'], 'b')
        self.assertEqual(result['alternative']['reason_code'], 'other_policy_preference')

    def test_unique_conversion_wins_when_frequency_lead_is_tied(self):
        entries = [
            table('acc-1', denominations={'a': '1', 'u': '9'}),
            table('acc-2', denominations={'a': '2', 'u': '9'}),
        ]
        self.stage(entries, packet='accounting-packet')
        self.activate('accounting-packet')
        result = self.suggest({'region': 'Arbitration Reach', 'year': 1870,
                               'ledger': 'Record Hall', 'fragment': ''})
        decision = result['decision']
        self.assertEqual(decision['archive_winner'], 'a')
        self.assertEqual(decision['accounting_winner'], 'u')
        self.assertEqual(decision['chosen_by'], 'unique_conversion')
        self.assertEqual(result['primary_mark'], 'u')
        self.assertTrue(result['primary']['unique_conversion'])
        self.assertEqual(result['primary']['conversion'], '9')
        self.assertEqual(result['alternative_mark'], 'a')
        self.assertEqual(result['alternative']['reason_code'], 'other_policy_preference')

    def test_consensus_symbol_is_primary_with_next_evidence_alternative(self):
        self.stage([table('consensus-1', denominations={'c': '12', 'm': '1', 'g': '144'})])
        self.activate()
        result = self.suggest({'region': 'Arbitration Reach', 'year': 1870,
                               'ledger': 'Record Hall', 'fragment': ''})
        self.assertEqual(result['decision']['chosen_by'], 'consensus')
        self.assertEqual(result['primary_mark'], 'c')
        self.assertEqual(result['decision']['archive_winner'], 'c')
        self.assertEqual(result['decision']['accounting_winner'], 'c')
        self.assertEqual(result['alternative_mark'], 'g')


class CandidateValidityTests(CompletionTestBase):
    def test_quarantined_entries_and_hard_withdrawn_records_never_enter(self):
        packet = {
            'packet': 'validity-packet', 'source': 'validity',
            'entries': [
                table('vis-one', region='Hold Region', ledger='Hold Book',
                      denominations={'v': '1', 's': '2'}),
                table('blocked-one', region='Hold Region', ledger='Hold Book',
                      denominations={'b': '1'}),
                table('bad-ratio', region='Hold Region', ledger='Hold Book',
                      denominations={'q': '1/0'}),
            ],
        }
        staged = self.app.dispatch('stage-ledger-table', packet)[0]
        self.assertEqual((staged['accepted'], staged['rejected']), (2, 1))
        self.activate('validity-packet')
        self.flag('blocked-one', incident='hard-block', sequence=0)

        result = self.suggest({'region': 'Hold Region', 'year': 1870,
                               'ledger': 'Hold Book', 'fragment': ''})
        marks = [c['mark'] for c in result['candidates']]
        self.assertIn('v', marks)
        self.assertIn('s', marks)
        self.assertNotIn('b', marks)
        self.assertNotIn('q', marks)
        self.assertNotIn(result['primary_mark'], ('b', 'q'))
        self.assertNotIn(result['alternative_mark'], ('b', 'q'))
        excluded = {item['mark']: item['reason_code'] for item in result['excluded']}
        self.assertEqual(excluded.get('b'), 'hard_withdrawn')
        # The quarantined q was never published, so it has no posting at all.
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute(
                "SELECT COUNT(*) FROM term_posting WHERE term LIKE 'hold-region/q%'").fetchone()[0], 0)

    def test_warning_overlay_keeps_symbol_eligible(self):
        self.stage([table('warned-one', region='Warn Region', ledger='Warn Book',
                          denominations={'w': '1'})], packet='warn-packet')
        self.activate('warn-packet')
        self.flag('warned-one', incident='soft-warn', effect='warn', sequence=0)
        result = self.suggest({'region': 'Warn Region', 'year': 1870,
                               'ledger': 'Warn Book', 'fragment': ''})
        self.assertEqual(result['primary_mark'], 'w')
        self.assertEqual(result['excluded'], [])


class RetryAndBasisTests(CompletionTestBase):
    QUERY = {'region': 'Arbitration Reach', 'year': 1870,
             'ledger': 'Record Hall', 'fragment': ''}

    def _accounting_data(self):
        self.stage([
            table('acc-1', denominations={'a': '1', 'u': '9'}),
            table('acc-2', denominations={'a': '2', 'u': '9'}),
        ], packet='retry-packet')
        self.activate('retry-packet')

    def test_retry_adds_no_row_and_rechecks_original_basis(self):
        self._accounting_data()
        first = self.suggest(dict(self.QUERY, case='snap-1'))
        self.assertTrue(first['created'])
        self.assertEqual((first['primary_mark'], first['alternative_mark']), ('u', 'a'))
        self.assertEqual(self.case_count(), 1)

        second = self.suggest(dict(self.QUERY, case='snap-1'))
        self.assertFalse(second['created'])
        self.assertEqual(self.case_count(), 1)
        self.assertEqual(second['primary_mark'], 'u')
        self.assertEqual(second['alternative_mark'], 'a')
        self.assertEqual(second['recheck']['status'], 'verified')
        self.assertFalse(second['recheck']['changed'])
        self.assertEqual(second['recheck']['basis_incident_sequence'], 0)

        # A later hard withdrawal changes current evidence but not the pinned
        # original basis; the retry keeps serving the stored old advice.
        self.flag('acc-1', incident='later-hold', sequence=0)
        third = self.suggest(dict(self.QUERY, case='snap-1'))
        self.assertFalse(third['created'])
        self.assertEqual(self.case_count(), 1)
        self.assertEqual(third['primary_mark'], 'u')
        # The served advice is the old stored version, bound to its basis.
        self.assertEqual(third['incident_sequence'], 0)
        self.assertEqual(third['recheck']['status'], 'verified')
        self.assertEqual(third['recheck']['basis_incident_sequence'], 0)
        self.assertEqual(third['recheck']['current_incident_sequence'], 1)

        report = self.suggest({'case': 'snap-1'}, action='recheck-ledger-completion')
        self.assertEqual(report['status'], 'verified')
        self.assertEqual(report['suggestion']['primary_mark'], 'u')
        listed = self.suggest({}, action='list-completion-cases')
        self.assertEqual([c['case_id'] for c in listed['cases']], ['snap-1'])

    def test_same_case_different_query_conflicts(self):
        self._accounting_data()
        self.suggest(dict(self.QUERY, case='snap-2'))
        with self.assertRaises(ServiceError) as caught:
            self.suggest(dict(self.QUERY, region='Other Reach', case='snap-2'))
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(caught.exception.code, 'case_reused')

    def test_recheck_unknown_case_is_404(self):
        with self.assertRaises(ServiceError) as caught:
            self.suggest({'case': 'missing'}, action='recheck-ledger-completion')
        self.assertEqual(caught.exception.status, 404)
        self.assertEqual(caught.exception.code, 'suggestion_unknown')

    def test_recheck_failure_keeps_stored_old_version(self):
        self._accounting_data()
        first = self.suggest(dict(self.QUERY, case='snap-3'))
        self.assertEqual(first['primary_mark'], 'u')
        with mock.patch('service.domain.completion.build_suggestion',
                        side_effect=RuntimeError('basis unavailable')):
            retry = self.suggest(dict(self.QUERY, case='snap-3'))
        self.assertFalse(retry['created'])
        self.assertEqual(retry['recheck']['status'], 'failed_kept_old')
        self.assertTrue(retry['recheck']['kept_old_version'])
        self.assertEqual(retry['recheck']['error'], 'basis unavailable')
        # The old stored advice is still the served response.
        self.assertEqual(retry['primary_mark'], 'u')
        self.assertEqual(retry['alternative_mark'], 'a')
        self.assertEqual(self.case_count(), 1)

    def test_idempotency_key_does_not_duplicate_case(self):
        self._accounting_data()
        first, replayed = self.app.dispatch(
            'suggest-ledger-completion', dict(self.QUERY, case='snap-4'), 'key-1')
        second, replayed_again = self.app.dispatch(
            'suggest-ledger-completion', dict(self.QUERY, case='snap-4'), 'key-1')
        self.assertFalse(replayed)
        self.assertFalse(replayed_again)  # business actions stay volatile
        self.assertTrue(first['created'])
        self.assertFalse(second['created'])
        self.assertEqual(self.case_count(), 1)


class ExistingEntryIntegrationTests(CompletionTestBase):
    def test_damaged_notation_through_interpret_returns_completion(self):
        self.stage([table('river-teller', region='River East', ledger='Old Quay',
                          denominations={'c': '12', 'm': '1', 'g': '144'})],
                   packet='river-packet')
        self.activate('river-packet')
        result = self.app.dispatch('interpret-ledger-notation', {
            'notation': '2 c + 1/2 ?', 'region': 'River East',
            'year': 1865, 'ledger': 'Old Quay'})[0]
        self.assertEqual(result['outcome'], 'damaged_notation_completion')
        self.assertEqual(result['completion']['primary_mark'], 'c')
        self.assertEqual(result['completion']['alternative_mark'], 'g')

    def test_complete_notation_without_completion_request_has_no_suggestion(self):
        self.stage([table('river-teller', region='River East', ledger='Old Quay',
                          denominations={'c': '12', 'm': '1'})], packet='river-packet')
        self.activate('river-packet')
        result = self.app.dispatch('interpret-ledger-notation', {
            'notation': '2 c + 1/2 m', 'region': 'River East',
            'year': 1865, 'ledger': 'Old Quay'})[0]
        self.assertEqual(result['outcome'], 'ledger_expression_confirmed')
        self.assertNotIn('completion', result)

    def test_explicit_completion_flag_attaches_to_normal_interpret(self):
        self.stage([table('river-teller', region='River East', ledger='Old Quay',
                          denominations={'c': '12', 'm': '1'})], packet='river-packet')
        self.activate('river-packet')
        result = self.app.dispatch('interpret-ledger-notation', {
            'notation': '2 c + 1/2 m', 'region': 'River East', 'year': 1865,
            'ledger': 'Old Quay', 'suggest_completion': True})[0]
        self.assertEqual(result['outcome'], 'ledger_expression_confirmed')
        self.assertEqual(result['completion']['primary_mark'], 'c')


class HttpContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = TemporaryDirectory()
        cls.addClassCleanup(cls.directory.cleanup)
        app = Application(Path(cls.directory.name) / 'http-completion.sqlite3',
                         workflow.configure, workflow.ACTIONS, workflow.REPLAY_ACTIONS)
        app.dispatch('stage-ledger-table', {'packet': 'http-packet', 'source': 'http',
            'entries': [table('http-1', region='Http Region', ledger='Http Book',
                               denominations={'c': '12', 'm': '1', 'g': '144'})]})
        app.dispatch('activate-ledger-table', {'packet': 'http-packet', 'expected_version': 0})
        cls.app = app
        cls.api = ApiServer(('127.0.0.1', 0), app)
        cls.addClassCleanup(cls.api.server_close)
        worker = Thread(target=cls.api.serve_forever, kwargs={'poll_interval': 0.02}, daemon=True)
        worker.start()
        cls.addClassCleanup(worker.join, 2)
        cls.addClassCleanup(cls.api.shutdown)

    def request(self, method, path, body=None):
        conn = HTTPConnection(*self.api.server_address, timeout=5)
        self.addCleanup(conn.close)
        raw = json.dumps(body).encode() if body is not None else None
        conn.request(method, path, raw, {'Content-Type': 'application/json'} if raw else {})
        response = conn.getresponse()
        return response.status, json.loads(response.read())

    def test_actions_listing_includes_completion_aliases(self):
        status, body = self.request('GET', '/v1/actions')
        self.assertEqual(status, 200)
        for name in ('suggest-ledger-completion', 'suggest-notation-completion',
                     'suggest-mark-completion', 'complete-ledger-notation',
                     'recheck-ledger-completion'):
            self.assertIn(name, body['actions'])

    def test_post_suggestion_over_http(self):
        status, body = self.request('POST', '/v1/actions/suggest-ledger-completion', {
            'region': 'Http Region', 'year': 1870, 'ledger': 'Http Book', 'fragment': ''})
        self.assertEqual(status, 200)
        self.assertFalse(body['replayed'])
        result = body['result']
        self.assertEqual(result['primary_mark'], 'c')
        self.assertEqual(result['alternative_mark'], 'g')
        self.assertTrue(result['not_selected_reasons'])

    def test_alias_action_over_http(self):
        status, body = self.request('POST', '/v1/actions/suggest-symbol-completion', {
            'region': 'Http Region', 'year': 1870, 'fragment': 'm'})
        self.assertEqual(status, 200)
        self.assertEqual(body['result']['primary_mark'], 'm')


class ModuleAliasTests(unittest.TestCase):
    def test_suggestions_module_reexports_entry_point(self):
        from service.domain import suggestions
        self.assertIs(suggestions.suggest, completion.suggest)
        self.assertTrue(callable(suggestions.recheck))


class TwelveLedgerFixtureScenarioTests(unittest.TestCase):
    def test_fixture_packet_and_completion_scenario_play(self):
        from service.scenario import Step, play
        from tests import FIXTURE_DIRECTORY
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        app = Application(Path(directory.name) / 'fixture.sqlite3',
                         workflow.configure, workflow.ACTIONS)
        packet = json.loads((FIXTURE_DIRECTORY / 'completion-twelve.json').read_text(encoding='utf-8'))
        steps = [
            Step('stage-ledger-table', packet, {'accepted': 12, 'rejected': 0}),
            Step('activate-ledger-table',
                 {'packet': packet['packet'], 'expected_version': 0},
                 {'version': 1, 'record_count': 12}),
            Step('suggest-ledger-completion',
                 {'region': 'Canal West', 'year': 1870,
                  'ledger': 'Canal West Houses', 'fragment': ''},
                 {'outcome': 'completion_suggested', 'primary_mark': 'c',
                  'alternative_mark': 'm', 'version': 1}),
            Step('suggest-ledger-completion',
                 {'case': 'canal-completion', 'region': 'Canal West', 'year': 1870,
                  'ledger': 'Canal West Houses', 'notation': '12 c + 3 m + 1/2 ?'},
                 {'created': True, 'primary_mark': 'c'}),
            Step('suggest-ledger-completion',
                 {'case': 'canal-completion', 'region': 'Canal West', 'year': 1870,
                  'ledger': 'Canal West Houses', 'notation': '12 c + 3 m + 1/2 ?'},
                 {'created': False, 'primary_mark': 'c'}),
        ]
        report = play(app, steps)
        self.assertEqual(report['passed'], len(steps))
        with app.storage.connection() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM suggestion_case').fetchone()[0], 1)
