# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Test Data Services Pty. Ltd.
"""Run the three load-test scripts together and give one verdict.

    python loadtest/run.py --base-url https://api.example.com/v1 [--users 20]

Exit code 0 only if all three scripts pass. Results go in loadtest-results/, and in
$GITHUB_STEP_SUMMARY when GitHub sets it.
"""
import argparse
import csv
import importlib.util
import json
import os
import secrets
import subprocess
import sys
import time
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
STATES = ('names', 'totp', 'passkey', 'webhook', 'lock', 'qr', 'jwt', 'idp')
SCRIPTS = ('a_cycle', 'b_load', 'c_recon')


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--base-url', default=os.environ.get('OPENTDS_BASE_URL'))
    p.add_argument('--users', type=int, default=20, help='users in the main load (default 20)')
    p.add_argument('--state-seconds', type=float, default=90, help='length of each state (default 90)')
    p.add_argument('--namespace', help='default: from GITHUB_RUN_ID, or a timestamp and random suffix')
    p.add_argument('--processes', type=int, help='Locust processes for the main load (not on Windows)')
    p.add_argument('--results', default='loadtest-results')
    a = p.parse_args()
    if not a.base_url:
        p.error('--base-url (or OPENTDS_BASE_URL) is required')
    if importlib.util.find_spec('locust') is None:
        sys.exit(f'Locust is not installed for this Python ({sys.executable}).\n'
                 f'Install it with:\n    python -m pip install -r loadtest/requirements.txt\n'
                 'using the same python command that you run this script with.')

    results = os.path.abspath(a.results)
    os.makedirs(results, exist_ok=True)
    for f in os.listdir(results):       # an earlier run's figures must not appear in this one's summary
        if f.startswith(SCRIPTS + ('recon-', 'summary.md')):
            os.remove(os.path.join(results, f))
    env = dict(os.environ, OPENTDS_BASE_URL=a.base_url, LOADTEST_STATE_SECONDS=str(a.state_seconds),
               LOADTEST_RESULTS=results, PYTHONUNBUFFERED='1')
    if a.namespace:
        env['LOADTEST_NAMESPACE'] = a.namespace
    elif not env.get('LOADTEST_NAMESPACE'):
        run = env.get('GITHUB_RUN_ID')
        env['LOADTEST_NAMESPACE'] = (f"lt-gh{run}-{env.get('GITHUB_RUN_ATTEMPT') or 1}" if run else
                                     f"lt-{time.strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(3)}")
    print(f"{a.base_url}  namespace {env['LOADTEST_NAMESPACE']}  {a.users} users, "
          f"{a.state_seconds:g} s per state", flush=True)

    procs = {}
    failed_at = None
    started = time.monotonic()
    for s in SCRIPTS:
        out = os.path.join(results, s)
        cmd = [sys.executable, '-m', 'locust', '-f', os.path.join(HERE, s + '.py'), '--headless',
               '--only-summary', '--csv', out, '--html', out + '.html', '--stop-timeout', '60',
               '-u', str(a.users if s == 'b_load' else 1), '-r', str(a.users if s == 'b_load' else 1)]
        if s == 'b_load' and a.processes:
            cmd += ['--processes', str(a.processes)]
        log = open(out + '.log', 'w', encoding='utf-8')
        procs[s] = subprocess.Popen(cmd, env=env, stdout=log, stderr=subprocess.STDOUT)
    limit = started + 300 + a.state_seconds * len(STATES) + 420
    try:
        while any(x.poll() is None for x in procs.values()):
            if procs['a_cycle'].poll():         # it told the others to stop: they need no longer
                failed_at = failed_at or time.monotonic()
                limit = min(limit, failed_at + 120)
            if time.monotonic() > limit:
                print('ERROR: the run did not end in time; stopping it.', flush=True)
                break
            time.sleep(1)
    finally:
        for x in procs.values():
            if x.poll() is None:
                x.terminate()
        codes = {s: x.wait() for s, x in procs.items()}
    text = summary(results, env['LOADTEST_NAMESPACE'], a, codes, time.monotonic() - started)
    with open(os.path.join(results, 'summary.md'), 'w', encoding='utf-8') as f:
        f.write(text)
    if os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as f:
            f.write(text)
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(errors='replace')
    print(text)
    return 1 if any(codes.values()) or text.startswith('## Load test: FAILED') else 0


def rows(path):
    if not os.path.exists(path):
        return []
    with open(path, newline='', encoding='utf-8') as f:
        return list(csv.DictReader(f))


def perf_section(base, ns, stats, problems):
    """The time of each names/get, as the users saw it, read back from the API's own perf service."""
    out = ['', '### perf: names/get as the users timed it', '']
    sent = sum(int(r['Request Count']) - int(r['Failure Count']) for r in stats if r['Name'] == 'names perf/add')
    try:
        url = base + '/perf/stats?' + urllib.parse.urlencode({'key': ns + '_names_get', 'p': '50,95,99'})
        with urllib.request.urlopen(url, timeout=40) as r:
            p = json.load(r)
    except Exception as e:      # noqa: BLE001 - reported as a problem, not a crash
        problems.append(f'- perf: perf/stats failed: {e}')
        return out + ['perf/stats gave no result.']
    out += ['| key | count | mean ms | median ms | p95 ms | p99 ms | max ms |',
            '|---|---:|---:|---:|---:|---:|---:|',
            f"| `{p['key']}` | {p['count']} | {fmt(p['mean'])} | {fmt(p.get('p50'))} | {fmt(p.get('p95'))} | "
            f"{fmt(p.get('p99'))} | {fmt(p['max'])} |"]
    if p['count'] != sent:
        problems.append(f"- perf: {sent} values were recorded with perf/add, but perf/stats counts {p['count']}")
    return out


def fmt(v):
    return '-' if v is None else f'{v:.1f}'


def summary(results, ns, a, codes, seconds):
    out = [f"## Load test: {'FAILED' if any(codes.values()) else 'passed'}", '',
           f'{a.base_url}, namespace `{ns}`, {a.users} users, {seconds / 60:.1f} minutes.', '',
           '| request | count | failed | per second | median ms | p95 ms | p99 ms |',
           '|---|---:|---:|---:|---:|---:|---:|']
    stats = [r for r in rows(os.path.join(results, 'b_load_stats.csv')) if r['Name'] != 'Aggregated']
    stats.sort(key=lambda r: STATES.index(r['Name'].split(' ')[0]))     # stable: Locust's order within a state
    for r in stats:
        # Locust's own rate is over the whole run; each request belongs to one state.
        rate = int(r['Request Count']) / a.state_seconds
        out.append(f"| {r['Name']} | {r['Request Count']} | {r['Failure Count']} | {rate:.1f} | "
                   f"{r['50%']} | {r['95%']} | {r['99%']} |")
    # Every recon call, from all three scripts: the main load's expect and confirm, and the
    # watcher's list calls (c_recon.py), which run without pause through the whole test.
    out += ['', '### Recon calls', '',
            '| request | script | count | failed | median ms | p95 ms | p99 ms | max ms |',
            '|---|---|---:|---:|---:|---:|---:|---:|']
    for s in SCRIPTS:
        for r in rows(os.path.join(results, s + '_stats.csv')):
            if r['Name'] != 'Aggregated' and 'recon/' in r['Name']:
                out.append(f"| {r['Name']} | {s} | {r['Request Count']} | {r['Failure Count']} | {r['50%']} | "
                           f"{r['95%']} | {r['99%']} | {float(r['Max Response Time']):.0f} |")
    problems = []
    out += perf_section(a.base_url, ns, stats, problems)
    path = os.path.join(results, 'recon-final.json')
    out += ['', '### Recon', '']
    if os.path.exists(path):
        with open(path, encoding='utf-8') as f:
            r = json.load(f)
        t = r['totals']
        if t:
            out.append(f"{t['expected']} expected, {t['confirmed']} confirmed, {t['outstanding']} short, "
                       f"{t['unexpected']} over.")
    else:
        out.append('The recon watch gave no result.')
    for s in SCRIPTS:
        with open(os.path.join(results, s + '.log'), encoding='utf-8', errors='replace') as f:
            lines = [ln.strip() for ln in f if ln.strip()]
        problems += [f'- {s}: {ln}' for ln in lines if ln.startswith(('ERROR: ', 'LOAD: ', 'RECON: '))
                     and ln not in ('RECON: PASSED', 'RECON: FAILED')]
        if codes[s] and not any(x.startswith(f'- {s}:') for x in problems):
            problems.append(f"- {s}: exit code {codes[s]}, see {s}.log: {lines[-1][:300] if lines else 'it is empty'}")
    failures = rows(os.path.join(results, 'b_load_failures.csv'))
    if problems:
        out += ['', '### Problems', ''] + problems
    if failures:
        out += ['', '### Failed requests', ''] + [
            f"- {f['Occurrences']} x {f['Name']}: {f['Error'][:200]}" for f in failures[:20]]
    if any(x.startswith('- perf:') for x in problems):      # perf lost or invented values: the run fails
        out[0] = '## Load test: FAILED'
    return '\n'.join(out) + '\n'


if __name__ == '__main__':
    sys.exit(main())
