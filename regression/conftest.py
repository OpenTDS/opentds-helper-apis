# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Test Data Services Pty. Ltd.
"""Live regression suite: runs against a DEPLOYED Test Helper API.

    pytest regression --base-url https://api.example.com/v1
    pytest regression -n 8                        # parallel (pytest-xdist)
    pytest regression -m "not slow"               # skip the tests that wait on purpose

The base URL can also come from OPENTDS_BASE_URL. See regression/README.md.
"""
import datetime
import itertools
import os
import random
import string
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from rglib import client, gate, spec as specmod   # noqa: E402

_SPEC = None


def get_spec():
    global _SPEC
    if _SPEC is None:
        _SPEC = specmod.load()
    return _SPEC


def pytest_addoption(parser):
    g = parser.getgroup('opentds', 'OpenTDS live regression')
    g.addoption('--base-url', default=os.environ.get('OPENTDS_BASE_URL'),
                help='the deployment under test, e.g. https://api.example.com/v1 (or OPENTDS_BASE_URL)')
    g.addoption('--run-id', default=os.environ.get('OPENTDS_RUN_ID'),
                help='names every key this run writes (default: a timestamp and random suffix)')
    g.addoption('--gate', default=os.environ.get('OPENTDS_GATE', 'on'), choices=('on', 'off'),
                help='reconcile every test through recon (default on)')
    g.addoption('--gate-report', default=os.environ.get('OPENTDS_GATE_REPORT', 'regression-gate.json'),
                help='where to write the gate result as JSON')


def _run_id(config):
    rid = config.getoption('--run-id')
    if not rid:
        # xdist: workers must share the controller's run id, which reaches them through workerinput.
        wi = getattr(config, 'workerinput', None)
        rid = wi.get('opentds_run_id') if wi else None
    if not rid:
        stamp = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%d%H%M')
        rid = stamp + '-' + ''.join(random.choices(string.ascii_lowercase + string.digits, k=5))
    return rid


def pytest_configure(config):
    config.addinivalue_line('markers', 'slow: waits on purpose (long polls, wait=N); deselect with -m "not slow"')
    config.addinivalue_line('markers', 'concurrency: many requests in parallel against one key')
    base = config.getoption('--base-url')
    if not base:
        return
    config.opentds_run_id = _run_id(config)
    config.opentds_api = client.Api(base, get_spec())
    worker = hasattr(config, 'workerinput')
    if config.getoption('--gate') == 'on' and not worker:
        g = gate.Gate(config.opentds_api, 'regress-' + config.opentds_run_id, config.getoption('--gate-report'))
        config.pluginmanager.register(gate.GatePlugin(g), 'opentds-gate')


@pytest.hookimpl(optionalhook=True)
def pytest_configure_node(node):
    """xdist controller -> worker: hand on the run id."""
    node.workerinput['opentds_run_id'] = node.config.opentds_run_id


def pytest_collection_modifyitems(config, items):
    if not config.getoption('--base-url'):
        skip = pytest.mark.skip(reason='no deployment: pass --base-url or set OPENTDS_BASE_URL')
        for item in items:
            item.add_marker(skip)


def pytest_report_header(config):
    if getattr(config, 'opentds_api', None):
        return [f'deployment: {config.opentds_api.base}', f'run id: {config.opentds_run_id}',
                f'suite written for API version {specmod.version()}']


def pytest_terminal_summary(terminalreporter, config):
    api = getattr(config, 'opentds_api', None)
    if api and api.stats.requests and not getattr(config.option, 'numprocesses', None):
        terminalreporter.write_line(
            f'{api.stats.requests} requests, {api.stats.retries} gateway retries, '
            f"builds seen: {', '.join(sorted(api.stats.builds)) or '-'}")


# ---------------------------------------------------------------- fixtures
@pytest.fixture(scope='session')
def api(pytestconfig):
    return pytestconfig.opentds_api


@pytest.fixture(scope='session')
def spec():
    return get_spec()


@pytest.fixture(scope='session')
def run_id(pytestconfig):
    return pytestconfig.opentds_run_id


_seq = itertools.count(1)


@pytest.fixture
def newkey(api, run_id, request):
    """newkey() -> a fresh key no other test (or run) uses. Records under it are cleared afterwards.

    Variables, counters and the cleanup register have no delete action, so those
    stay behind; they are a few bytes each and named by the run id.
    """
    made = []
    worker = os.environ.get('PYTEST_XDIST_WORKER', 'w')

    def make(suffix=''):
        k = f'rg.{run_id}.{worker}.{next(_seq):05d}{suffix}'
        made.append(k)
        return k
    yield make
    for k in made:
        try:
            api.call('GET', 'lists/clear', {'key': k}, contract=False)
        except Exception:      # noqa: BLE001 - tidying up must never fail a test
            pass


@pytest.fixture
def key(newkey):
    return newkey()
