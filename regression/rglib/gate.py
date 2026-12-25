# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Test Data Services Pty. Ltd.
"""The recon gate: every test of the run is reconciled through the API's own recon service.

  * After collection, every test is EXPECTED under one recon key, with the field
    outcome=passed and its node id kept (info=, never compared).
  * As each test finishes, it is CONFIRMED with the outcome it actually had,
    plus the build that served it and its duration (info, not compared).
  * At the end, recon/get must agree with pytest itself:
        groups.matched    == tests that passed
        groups.mismatched == tests that failed, errored or were skipped
        outstanding       == tests that never reported
        unexpected        == 0
    and the run passes only if pytest passed AND recon agrees.

recon is not trusted on its own word: if it disagrees with pytest, or cannot be
reached, the run fails. pytest's own result still decides pass/fail.
"""
import csv
import hashlib
import io
import json
import threading
import time

import pytest

BATCH = 200


def test_value(nodeid):
    return 't' + hashlib.sha1(nodeid.encode('utf-8')).hexdigest()[:15]


def _csv(header, rows):
    out = io.StringIO()
    w = csv.writer(out, lineterminator='\n')
    w.writerow(header)
    w.writerows(rows)
    return out.getvalue().encode('utf-8')


class Gate:
    def __init__(self, api, key, report_path=None):
        self.api, self.key, self.report_path = api, key, report_path
        self.expected = {}          # nodeid -> value
        self.outcomes = {}          # nodeid -> outcome
        self.durations = {}
        self.pending = []
        self.lock = threading.Lock()
        self.error = None
        self.result = None

    # ---- the two sides
    def _post(self, action, header, rows, info):
        r = self.api.post(f'recon/{action}', {'key': self.key, 'format': 'csv', 'info': info},
                          data=_csv(header, rows), headers={'Content-Type': 'text/csv'})
        if r.status != 200 or r.json.get('recorded') != len(rows):
            raise RuntimeError(f'recon/{action}: {r.describe(400)}')

    def expect(self, nodeids):
        for n in nodeids:
            self.expected[n] = test_value(n)
        rows = [(self.expected[n], 'passed', n[-400:]) for n in nodeids]
        try:
            for i in range(0, len(rows), 2000):
                self._post('expect', ('value', 'outcome', 'nodeid'), rows[i:i + 2000], 'nodeid')
        except Exception as e:      # noqa: BLE001 - reported at the end, fails the run
            self.error = f'could not register the tests with recon: {e}'

    def record(self, report):
        n = report.nodeid
        if n not in self.expected:
            return
        if report.when == 'setup':
            if report.failed:
                self.outcomes[n] = 'error'
            elif report.skipped:
                self.outcomes[n] = 'skipped'
        elif report.when == 'call':
            self.outcomes[n] = 'passed' if report.passed else ('skipped' if report.skipped else 'failed')
            self.durations[n] = int(report.duration * 1000)
        elif report.when == 'teardown':
            if report.failed:
                self.outcomes[n] = 'error'
            with self.lock:
                self.pending.append((self.expected[n], self.outcomes.get(n, 'error'),
                                     ','.join(sorted(self.api.stats.builds)) or '-', self.durations.get(n, 0)))
                flush = len(self.pending) >= BATCH
            if flush:
                self.flush()

    def flush(self):
        with self.lock:
            rows, self.pending = self.pending, []
        if not rows or self.error:
            return
        try:
            self._post('confirm', ('value', 'outcome', 'build', 'durationms'), rows, 'build,durationms')
        except Exception as e:      # noqa: BLE001
            self.error = f'could not confirm test results with recon: {e}'

    # ---- the verdict
    def finish(self):
        self.flush()
        counts = {'passed': 0, 'failed': 0, 'error': 0, 'skipped': 0}
        for n in self.expected:
            o = self.outcomes.get(n)
            if o:
                counts[o] += 1
        reported = sum(counts.values())
        mine = {'tests': len(self.expected), **counts, 'notReported': len(self.expected) - reported}
        self.result = {'key': self.key, 'pytest': mine, 'recon': None, 'agrees': False, 'problems': [],
                       'unreconciled': []}
        if self.error:
            self.result['problems'].append(self.error)
            return self._write()
        try:
            g = self.api.ok('recon/get', {'key': self.key})
            if mine['notReported'] or counts['failed'] or counts['error'] or counts['skipped']:
                lst = self.api.ok('recon/list', {'key': self.key, 'status': 'unreconciled', 'limit': 1000})
                self.result['unreconciled'] = [
                    {'test': (x.get('expectedInfo') or {}).get('nodeid'), 'status': x['status'],
                     'outcome': (x.get('confirmedFields') or {}).get('outcome')} for x in lst['groups']]
        except Exception as e:      # noqa: BLE001
            self.result['problems'].append(f'recon/get failed: {e}')
            return self._write()
        self.result['recon'] = {k: g.get(k) for k in ('expected', 'confirmed', 'matched', 'outstanding',
                                                       'unexpected', 'mismatched', 'groups', 'reconciled')}
        want = {'groups.matched': (g['groups']['matched'], counts['passed']),
                'groups.mismatched': (g['groups']['mismatched'],
                                      counts['failed'] + counts['error'] + counts['skipped']),
                'outstanding': (g['outstanding'], mine['notReported']),
                'unexpected': (g['unexpected'], 0),
                'expected': (g['expected'], len(self.expected))}
        for name, (got, exp) in want.items():
            if got != exp:
                self.result['problems'].append(f'recon {name} is {got}, pytest says {exp}')
        all_passed = counts['passed'] == len(self.expected)
        if bool(g['reconciled']) != all_passed:
            self.result['problems'].append(
                f"recon reconciled={g['reconciled']} but {counts['passed']} of {len(self.expected)} passed")
        self.result['agrees'] = not self.result['problems']
        return self._write()

    def _write(self):
        if self.report_path:
            with open(self.report_path, 'w', encoding='utf-8') as f:
                json.dump(self.result, f, indent=1)
        return self.result


class GatePlugin:
    """Registered on the process that sees every report: the only process, or the xdist controller."""

    def __init__(self, gate):
        self.gate = gate
        self._expected = False

    def pytest_collection_finish(self, session):
        if session.config.option.collectonly:
            return
        if not self._expected and session.items:
            self._expected = True
            self.gate.expect([i.nodeid for i in session.items])

    @pytest.hookimpl(optionalhook=True)
    def pytest_xdist_node_collection_finished(self, node, ids):
        if not self._expected:
            self._expected = True
            self.gate.expect(list(ids))

    def pytest_runtest_logreport(self, report):
        self.gate.record(report)

    @pytest.hookimpl(tryfirst=True)
    def pytest_sessionfinish(self, session, exitstatus):
        if not self._expected:
            return
        t0 = time.monotonic()
        res = self.gate.finish()
        res['gateSeconds'] = round(time.monotonic() - t0, 1)
        if not res['agrees'] and session.exitstatus == 0:
            session.exitstatus = 1

    def pytest_terminal_summary(self, terminalreporter):
        res = self.gate.result
        if not res:
            return
        tr = terminalreporter
        tr.section('recon gate')
        p = res['pytest']
        tr.write_line(f"key {res['key']}: {p['tests']} tests, {p['passed']} passed, {p['failed']} failed, "
                      f"{p['error']} errors, {p['skipped']} skipped, {p['notReported']} not reported")
        if res['recon']:
            r = res['recon']
            tr.write_line(f"recon: expected {r['expected']}, confirmed {r['confirmed']}, matched groups "
                          f"{r['groups']['matched']}, mismatched groups {r['groups']['mismatched']}, "
                          f"outstanding {r['outstanding']}, reconciled {r['reconciled']}")
        for x in res['unreconciled'][:50]:
            tr.write_line(f"  {x['status']:<10} {x['outcome'] or '-':<8} {x['test']}")
        if res['agrees']:
            tr.write_line('recon agrees with pytest.', green=True)
        else:
            for prob in res['problems']:
                tr.write_line('GATE: ' + prob, red=True)
