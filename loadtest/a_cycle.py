# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Test Data Services Pty. Ltd.
"""Script A - create the base data, then drive the test through its states. One user.

    setup    20 new lists, <namespace>_<rand10 from lists/codes>, each created by pushing its
             first person; their ids go in <namespace>_lists. Two jwt signing keys, made for
             this run and deleted at its end by b_load.py, go in <namespace>_jwt. So do an
             identity provider and its two clients, in <namespace>_idp
    then     names, totp, passkey, webhook, lock, qr, jwt, idp: 90 s each, then finish

Any failure sets the state to 'failed', which stops the other scripts.
"""
import time

import gevent
from locust import HttpUser, events, task
from locust.exception import StopUser

import person
from ltlib import BASE, IDP_CLIENTS, IDP_METHODS, JWT_ALGS, JWT_KEYS, LISTS, NS, REGISTRY, SEQUENCE, STATE_SECONDS, checked, \
    control, set_var


class Cycle(HttpUser):
    host = BASE
    fixed_count = 1

    def must(self, path, params, check=None):
        """A setup call: tried again on failure, since one throttled call must not end the run."""
        for i in range(5):
            if i:
                gevent.sleep(0.5 * 2 ** i)
            body = checked(self.client, 'setup ' + path[1:], path, params, check)
            if body is not None:
                return body
        raise RuntimeError(f'{path} failed 5 times')

    @task
    def cycle(self):
        env = self.environment
        owned = False
        try:
            if control('/lists/vars/get', {'key': NS, 'name': 'state', 'wait': 0})['exists']:
                raise RuntimeError(f'namespace {NS} has already been used: every run needs a new one')
            owned = True
            set_var('state', 'setup')
            set_var('load', 'running')
            self.create_lists()
            self.create_keys()
            self.create_idp()
            due = time.monotonic()
            for state in SEQUENCE:
                gevent.sleep(max(0, due - time.monotonic()))
                set_var('state', state)
                print(f'{time.strftime("%H:%M:%S")} state = {state}', flush=True)
                due += STATE_SECONDS            # from the plan, not from now: no drift
            env.process_exit_code = 0
        except Exception as e:      # noqa: BLE001 - reported, and passed on to the other scripts
            env.process_exit_code = 1
            print(f'ERROR: {e}', flush=True)
            if owned:               # never touch the state of someone else's run
                set_var('state', 'failed')
        gevent.spawn_later(0.2, env.runner.quit)
        raise StopUser()

    def create_lists(self):
        names = set()
        while len(names) < LISTS:
            names.add(self.must('/lists/codes', {})['rand10'])
        for name in sorted(names):
            list_id = f'{NS}_{name}'
            # The first record is a real person, so every record in a list is a usable user.
            self.must('/lists/push', {'key': list_id, **person.make(self.must(
                '/names/get', {'region': 'ANY'}))})
            self.must('/lists/push', {'key': REGISTRY, 'id': list_id})
        self.must('/lists/list', {'key': REGISTRY},
                  lambda b: None if b['count'] == LISTS else f"{b['count']} lists registered, not {LISTS}")
        print(f'{LISTS} lists created under {NS}', flush=True)

    def create_keys(self):
        for alg in JWT_ALGS:
            key = self.must('/jwt/keys/create', {'alg': alg})
            self.must('/lists/push', {'key': JWT_KEYS, 'ref': key['ref'], 'id': key['id'], 'alg': alg})

    def create_idp(self):
        """One provider with the two kinds of client there are: one with a secret, one with PKCE."""
        idp = self.must('/idp/create', {})
        common = {'ref': idp['ref'], 'id': idp['id'], 'issuer': idp['issuer']}
        for name, amr in IDP_METHODS.items():
            self.must('/idp/methods/save', {'ref': idp['ref'], 'method': name, 'amr': ' '.join(amr)})
        for name, params in (('web', {}), ('spa', {'public': 'true'})):
            redirect = f'https://{name}.example.com/callback'
            made = self.must('/idp/clients/save', {'ref': idp['ref'], 'client': name, 'redirect': redirect, **params})
            if made['secret'] is None and not params:       # tried again after an answer that was lost
                made = self.must('/idp/clients/save', {'ref': idp['ref'], 'client': name, 'newsecret': 'true'})
            self.must('/lists/push', {'key': IDP_CLIENTS, **common, 'client': name, 'redirect': redirect,
                                      **({'secret': made['secret']} if made['secret'] else {})})


@events.quitting.add_listener
def _never_silent(environment, **_):
    if environment.process_exit_code is None:       # stopped before the sequence ended
        environment.process_exit_code = 1
