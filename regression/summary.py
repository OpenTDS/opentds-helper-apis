# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Test Data Services Pty. Ltd.
"""Markdown summary of a regression run, for $GITHUB_STEP_SUMMARY.

    python regression/summary.py [regression-junit.xml] [regression-gate.json]
"""
import collections
import json
import os
import sys
import xml.etree.ElementTree as ET

junit = sys.argv[1] if len(sys.argv) > 1 else 'regression-junit.xml'
gate = sys.argv[2] if len(sys.argv) > 2 else 'regression-gate.json'

print('## Live regression')
if os.path.exists(junit):
    rows = collections.OrderedDict()
    failures = []
    for tc in ET.parse(junit).getroot().iter('testcase'):
        group = tc.get('classname', '').replace('regression.', '')
        r = rows.setdefault(group, collections.Counter())
        if tc.find('failure') is not None or tc.find('error') is not None:
            r['failed'] += 1
            failures.append(f"{group}::{tc.get('name')}")
        elif tc.find('skipped') is not None:
            r['skipped'] += 1
        else:
            r['passed'] += 1
        r['seconds'] += float(tc.get('time') or 0)
    print('| file | passed | failed | skipped | seconds |\n|---|---:|---:|---:|---:|')
    tot = collections.Counter()
    for g, r in rows.items():
        tot.update(r)
        print(f"| {g} | {r['passed']} | {r['failed']} | {r['skipped']} | {r['seconds']:.0f} |")
    print(f"| **total** | **{tot['passed']}** | **{tot['failed']}** | **{tot['skipped']}** | {tot['seconds']:.0f} |")
    if failures:
        print('\n### Failed\n')
        for f in failures[:100]:
            print(f'- `{f}`')
else:
    print('No JUnit report was written.')

print('\n### Recon gate\n')
if os.path.exists(gate):
    g = json.load(open(gate, encoding='utf-8'))
    p, r = g['pytest'], g.get('recon') or {}
    print(f"Key `{g['key']}`: {p['tests']} tests expected; pytest {p['passed']} passed, {p['failed']} failed, "
          f"{p['error']} errors, {p['skipped']} skipped, {p['notReported']} not reported.")
    if r:
        print(f"recon: {r['groups']['matched']} matched, {r['groups']['mismatched']} mismatched, "
              f"{r['outstanding']} outstanding, {r['unexpected']} unexpected, reconciled **{r['reconciled']}**.")
    print('\n**recon agrees with pytest.**' if g['agrees'] else '\n**GATE FAILED:** ' + '; '.join(g['problems']))
else:
    print('The gate did not run.')
