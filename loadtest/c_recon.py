# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Test Data Services Pty. Ltd.
"""Script C - watch recon while the load runs. One user.

From the end of setup until b_load.py is complete it asks recon, for each of the 20 lists in
turn and without pausing, which user ids are short (expected, not confirmed) and which are
over (confirmed, not expected). Then it reads the final counts and gives the verdict.

  short  normal while the test runs (names expects, webhook confirms later); must be 0 at the end
  over   never normal: an expectation is always written before its confirmation can be
"""
import csv
import json
import os
import time

import gevent
from locust import HttpUser, events, task
from locust.exception import StopUser

from ltlib import BASE, NS, StateWatcher, checked, control, get_var

RESULTS = os.environ.get('LOADTEST_RESULTS') or '.'
FINISH_MAX_S = 180          # how long after 'finish' to wait for b_load.py

watcher = StateWatcher()


class Recon(HttpUser):
    host = BASE
    fixed_count = 1

    @task
    def watch(self):
        problems = []
        final = None
        complete = False

        try:
            while not watcher.lists and not watcher.error:
                gevent.sleep(0.25)

            if watcher.lists:
                over = self.sweep_until_complete(problems)

                complete = (
                    get_var('load', 'complete') == 'complete'
                )

                if not complete:
                    problems.append(
                        'load test did not complete'
                    )
                else:
                    final = self.final()
                    problems += judge(final, over)

        except Exception as e:
            problems.append(
                f'the recon watch stopped: {e!r}'
            )

        if watcher.error:
            problems.append(watcher.error)

        stats = self.environment.stats.total

        if stats.num_failures:
            problems.append(
                f'{stats.num_failures} recon watcher '
                'request failures'
            )

        if not stats.num_requests:
            problems.append(
                'no recon watcher requests recorded'
            )

        if final is None:
            problems.append(
                'final reconciliation unavailable'
            )

        passed = not problems

        for p in problems:
            print('RECON: ' + p, flush=True)

        print(
            'RECON: ' + ('PASSED' if passed else 'FAILED'),
            flush=True
        )

        with open(
            os.path.join(RESULTS, 'recon-final.json'),
            'w',
            encoding='utf-8'
        ) as f:
            json.dump({
                'namespace': NS,
                'passed': passed,
                'loadComplete': complete,
                'requests': stats.num_requests,
                'failures': stats.num_failures,
                'problems': problems,
                'totals': final
            }, f, indent=1)

        self.environment.process_exit_code = (
            0 if passed else 1
        )

        gevent.spawn_later(
            0.2, self.environment.runner.quit
        )
        raise StopUser()

    def sweep_until_complete(self, problems):
        """Every list, short then over, again and again. Returns the ids ever seen as over."""
        over_seen = set()
        ended = None
        with open(os.path.join(RESULTS, 'recon-timeline.csv'), 'w', newline='', encoding='utf-8') as f:
            log = csv.writer(f)
            log.writerow(('time', 'state', 'short', 'over'))
            while True:
                complete = get_var('load', 'complete') == 'complete'
                state = watcher.state
                total = {'short': 0, 'over': 0}
                for list_id in watcher.lists:
                    for status in total:
                        body = checked(self.client, f'recon/list {status}', '/recon/list',
                                       {'key': list_id, 'status': status, 'limit': 1000})
                        if body:
                            total[status] += body['total']
                            if status == 'over':
                                over_seen.update(g['value'] for g in body['groups'])
                log.writerow((time.strftime('%H:%M:%S'), state, total['short'], total['over']))
                f.flush()
                if complete:                # so the last sweep started after the load ended
                    return over_seen
                if state in ('finish', 'failed'):
                    ended = ended or time.monotonic()
                    if time.monotonic() - ended > FINISH_MAX_S:
                        problems.append('b_load.py never reported that it was complete')
                        return over_seen

    def final(self):
        totals = dict.fromkeys(('expected', 'confirmed', 'matched', 'outstanding', 'unexpected',
                                'mismatched', 'stillQueued'), 0)
        for list_id in watcher.lists:
            counts = control('/recon/get', {'key': list_id})
            for k in totals:
                if k == 'stillQueued':
                    continue

                value = counts[k]

                if type(value) is not int or value < 0:
                    raise ValueError(
                        f'Invalid reconciliation count: {k}={value!r}'
                    )

                totals[k] += value
            if counts['outstanding']:
                # Was it never taken off the queue (too little load), or lost (a defect)?
                left = control('/webhook/pop', {'key': list_id})
                if not left['exhausted']:
                    totals['stillQueued'] += 1 + left['remaining']
        return totals


def judge(t, over):
    problems = []

    if t['expected'] <= 0:
        problems.append(
            'nothing was expected: the names state did no work'
        )

    if t['expected'] != t['confirmed']:
        problems.append(
            f"reconciliation count mismatch: "
            f"expected={t['expected']}, "
            f"confirmed={t['confirmed']}"
        )

    if t['expected'] != t['matched']:
        problems.append(
            f"reconciliation match count mismatch: "
            f"expected={t['expected']}, "
            f"matched={t['matched']}"
        )

    if t['outstanding']:
        why = (
            f"at least {t['stillQueued']} are still queued: "
            "the webhook state did not keep up"
            if t['stillQueued']
            else "none are still queued: they were taken "
                 "or lost without being confirmed"
        )
        problems.append(
            f"{t['outstanding']} of {t['expected']} "
            f"user ids were never confirmed ({why})"
        )

    if t['unexpected'] or over:
        problems.append(
            f"{max(t['unexpected'], len(over))} user ids "
            "were confirmed more often than expected: "
            + ', '.join(sorted(over)[:10])
        )

    if t['mismatched']:
        problems.append(f"{t['mismatched']} mismatched")

    if t['stillQueued']:
        problems.append(
            f"{t['stillQueued']} records still queued"
        )

    return problems


@events.test_start.add_listener
def _start(environment, **_):
    gevent.spawn(watcher.run)


@events.quitting.add_listener
def _never_silent(environment, **_):
    if (
        environment.process_exit_code is None
        or environment.stats.total.num_failures > 0
    ):
        environment.process_exit_code = 1

