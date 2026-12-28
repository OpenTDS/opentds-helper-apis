# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Test Data Services Pty. Ltd.
"""A random person built from a names/get response."""
import random
import re
import string

# The operating system's generator: Locust forks its worker processes, and forked
# copies of the ordinary generator would hand out the same "random" user ids.
rnd = random.SystemRandom()
ID_CHARS = string.ascii_uppercase + string.digits


def code(n, chars=ID_CHARS):
    return ''.join(rnd.choice(chars) for _ in range(n))


def make(names):
    """names/get returns a female and a male persona: take either."""
    who = rnd.choice(('female', 'male'))
    first, last = names[who + 'FirstName'], names[who + 'LastName']
    plain = [re.sub('[^a-z0-9]', '', names['ascii'][who + part].lower()) for part in ('FirstName', 'LastName')]
    # example.com is reserved: nobody's address, and the load test sends no mail.
    return {'firstname': first, 'lastname': last, 'email': '.'.join(plain) + '@example.com',
            'userid': code(10)}
