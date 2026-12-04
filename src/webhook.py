"""webhook - capture inbound webhooks so a test can assert on them.

  /v1/webhook/receive?key=K[&status=N]   any method; stores the whole request
  /v1/webhook/list?key=K[&since][&wait][&limit]   newest first
  /v1/webhook/pop?key=K[&wait][&settle]           next event, oldest first
  /v1/webhook/reset?key=K[&since]                 rewind pop, keep the events
  /v1/webhook/clear?key=K

Storage: one item per captured request, partition key = the namespace key,
sort key = seq ("<15-digit epoch ms>-<7 random digits>", so a Query in
reverse is newest first). Items expire after RETENTION_DAYS via TTL.

pop's read pointer lives in the same partition at seq CURSOR_SEQ ('!' sorts
before every digit, so event queries bounded below by '0' never see it).
Its PopAfter attribute is the seq of the last event handed out; absent means
"from the first event".
"""
import json
import os
import secrets
import time

import boto3
from boto3.dynamodb.conditions import Key

from common import ApiError, respond, run

TABLE = os.environ.get('WEBHOOK_TABLE', 'webhook')
RETENTION_DAYS = int(os.environ.get('WEBHOOK_RETENTION_DAYS', '30') or 30)
MAX_BODY_BYTES = 300 * 1024        # DynamoDB items stop at 400 KB
WAIT_MAX_S = 20
LIST_DEFAULT = 50
LIST_MAX = 500
CURSOR_SEQ = '!cursor'
EVENT_FLOOR = '0'                  # every event seq starts with a digit
# seq comes from the receiving Lambda's clock BEFORE its put_item lands, so
# a slow write can appear with a seq older than an event pop has already
# handed out - and would then be skipped. pop only hands out an event once
# it is this old; anything newer is "pending" (waited for, never consumed).
SETTLE_DEFAULT_S = 2
SETTLE_MAX_S = 10
# remaining is a COUNT query over the unread events; stop counting here so a
# big backlog does not make every pop read the whole partition.
REMAINING_CAP = 100
# Parameters that steer the catcher itself rather than being part of the
# captured request.
CONTROL_PARAMS = ('key', 'status')

_table = None


def table():
    global _table
    if _table is None:
        _table = boto3.resource('dynamodb').Table(TABLE)
    return _table


def _seq(now_ms):
    return f'{now_ms:015d}-{secrets.randbelow(10_000_000):07d}'


def receive(req):
    key = req.key()
    status = req.integer('status', default=200, lo=200, hi=599)
    now_ms = int(time.time() * 1000)

    body_bytes = req.body_bytes() if req.body is not None else b''
    item = {
        'key': key,
        'seq': _seq(now_ms),
        'receivedTime': now_ms // 1000,
        'receivedTimeMs': now_ms,
        'method': req.method,
        # Raw names: captured data is returned exactly as sent.
        'query': {k: v for k, v in (req.event.get('queryStringParameters') or {}).items()
                  if str(k).lower() not in CONTROL_PARAMS},
        'headers': dict(req.headers),
        'sourceIp': req.source_ip or '',
        'contentType': req.headers.get('content-type', ''),
        'bytes': len(body_bytes),
        'ttl': now_ms // 1000 + RETENTION_DAYS * 86400,
    }
    # Budget in BYTES (DynamoDB counts UTF-8 bytes), less what the headers
    # and query string already use.
    budget = MAX_BODY_BYTES - len(json.dumps(item['headers'])) - len(json.dumps(item['query']))
    budget = max(4096, budget)
    try:
        text = body_bytes.decode('utf-8')
        if len(body_bytes) > budget:
            item['body'] = body_bytes[:budget].decode('utf-8', 'ignore')
            item['bodyTruncated'] = True
        else:
            item['body'] = text
            # Parsed JSON is stored as a string and re-parsed on read, so
            # numbers keep their exact form and DynamoDB's float rules
            # never apply.
            if text.strip()[:1] in ('{', '['):
                try:
                    json.loads(text)
                    item['isJson'] = True
                except ValueError:
                    pass
    except UnicodeDecodeError:
        import base64
        enc = base64.b64encode(body_bytes[:budget * 3 // 4]).decode('ascii')
        item['bodyBase64'] = enc
        if len(body_bytes) > budget * 3 // 4:
            item['bodyTruncated'] = True

    table().put_item(Item=item)
    if status in (204, 304):
        from common import raw
        return raw(status, '', 'text/plain')
    return respond(status, {'received': True, 'key': key, 'seq': item['seq'],
                            'receivedTime': item['receivedTime'], 'status': status})


def _present(it):
    out = {k: v for k, v in it.items() if k not in ('ttl', 'isJson')}
    if it.get('isJson'):
        try:
            out['json'] = json.loads(it.get('body', ''))
        except ValueError:
            pass
    return out


def _query(key, since_ms, limit):
    cond = Key('key').eq(key) & Key('seq').gte(
        f'{since_ms:015d}' if since_ms is not None else EVENT_FLOOR)
    items, lek = [], None
    while True:
        kw = {'KeyConditionExpression': cond, 'ScanIndexForward': False,
              'Limit': limit + 1 - len(items)}
        if lek:
            kw['ExclusiveStartKey'] = lek
        page = table().query(**kw)
        items.extend(page.get('Items', []))
        lek = page.get('LastEvaluatedKey')
        if not lek or len(items) > limit:
            break
    return items[:limit], len(items) > limit


def _since_ms(req):
    since = req.number('since')
    if since is None:
        return None
    # Accept seconds or milliseconds, like every other window parameter.
    return max(0, int(since if since > 1e11 else since * 1000))


def list_events(req):
    key = req.key()
    limit = req.integer('limit', default=LIST_DEFAULT, lo=1, hi=LIST_MAX)
    wait = req.integer('wait', default=0, lo=0, hi=WAIT_MAX_S)
    since_ms = _since_ms(req)

    started = time.monotonic()
    deadline = started + wait
    delay = 0.25
    while True:
        items, more = _query(key, since_ms, limit)
        left = deadline - time.monotonic()
        if items or left <= 0:
            break
        time.sleep(min(delay, left))
        delay = min(1.0, delay * 1.5)

    return respond(200, {
        'key': key,
        'count': len(items),
        'more': more,
        'waitedMs': int((time.monotonic() - started) * 1000),
        'events': [_present(i) for i in items],
    })


# ------------------------------------------------------------------ pop/reset
def _cursor(key):
    return table().get_item(Key={'key': key, 'seq': CURSOR_SEQ},
                            ConsistentRead=True).get('Item')


def _after_cond(key, after):
    return Key('key').eq(key) & (Key('seq').gt(after) if after else Key('seq').gte(EVENT_FLOOR))


def _oldest_unread(key, after):
    page = table().query(KeyConditionExpression=_after_cond(key, after),
                         ScanIndexForward=True, Limit=1, ConsistentRead=True)
    items = page.get('Items', [])
    return items[0] if items else None


def _count_after(key, after):
    """(unread events after `after`, capped) - stops at REMAINING_CAP."""
    n, lek = 0, None
    while True:
        kw = {'KeyConditionExpression': _after_cond(key, after), 'Select': 'COUNT',
              'Limit': REMAINING_CAP + 1 - n}
        if lek:
            kw['ExclusiveStartKey'] = lek
        page = table().query(**kw)
        n += page.get('Count', 0)
        lek = page.get('LastEvaluatedKey')
        if not lek or n > REMAINING_CAP:
            break
    return min(n, REMAINING_CAP), n > REMAINING_CAP


def _take(key, prev, seq, now_s):
    """Move the pointer from prev to seq, unless another caller got there first."""
    vals = {':s': seq, ':t': now_s + RETENTION_DAYS * 86400}
    if prev:
        cond = 'PopAfter = :p'
        vals[':p'] = prev
    else:
        cond = 'attribute_not_exists(PopAfter)'
    try:
        table().update_item(Key={'key': key, 'seq': CURSOR_SEQ},
                            UpdateExpression='SET PopAfter = :s, #ttl = :t',
                            ConditionExpression=cond,
                            ExpressionAttributeNames={'#ttl': 'ttl'},
                            ExpressionAttributeValues=vals)
        return True
    except table().meta.client.exceptions.ConditionalCheckFailedException:
        return False


def _empty(key, waited, comment, pending=False):
    out = {'key': key, 'exhausted': True, 'body': None, 'remaining': 0,
           'waitedMs': waited, 'comment': comment}
    if pending:
        out['pending'] = True
    return respond(200, out)


def pop(req):
    """Hand out the next event, oldest first, exactly once per key."""
    key = req.key()
    wait = req.integer('wait', default=0, lo=0, hi=WAIT_MAX_S)
    settle_ms = req.integer('settle', default=SETTLE_DEFAULT_S, lo=0, hi=SETTLE_MAX_S) * 1000
    started = time.monotonic()
    deadline = started + wait
    delay = 0.25
    pending = False
    cur = None

    # The bound only stops a pathological loop; every `continue` below
    # follows a pointer that someone moved.
    for _ in range(10000):
        cur = _cursor(key)
        after = (cur or {}).get('PopAfter')
        it = _oldest_unread(key, after)
        pending = False
        sleep_for = delay
        if it:
            now_ms = int(time.time() * 1000)
            young = settle_ms - (now_ms - int(it.get('receivedTimeMs', 0)))
            if young <= 0:
                if _take(key, after, it['seq'], now_ms // 1000):
                    remaining, capped = _count_after(key, it['seq'])
                    out = {'key': key, 'exhausted': False,
                           'remaining': remaining, 'remainingCapped': capped,
                           'waitedMs': int((time.monotonic() - started) * 1000),
                           'ageSeconds': max(0, now_ms // 1000 - int(it.get('receivedTime', 0)))}
                    out.update(_present(it))
                    return respond(200, out)
                continue          # someone else took it - try the next
            # Too new to hand out safely; it will be ready in `young` ms.
            pending = True
            sleep_for = young / 1000.0
        left = deadline - time.monotonic()
        if left <= 0:
            break
        time.sleep(max(0.05, min(sleep_for, left)))
        delay = min(1.0, delay * 1.5)

    waited = int((time.monotonic() - started) * 1000)
    if pending:
        return _empty(key, waited, f'an event arrived less than {settle_ms // 1000} s ago and is '
                                   'not handed out yet; call again (use wait) - it has NOT '
                                   'been consumed', pending=True)
    if cur is None:
        return _empty(key, waited, 'no events for this key')
    return _empty(key, waited, 'no more events')


def reset(req):
    """Rewind pop to the first event (or to the first received at/after since)."""
    key = req.key()
    since_ms = _since_ms(req)
    now_s = int(time.time())
    kw = {'Key': {'key': key, 'seq': CURSOR_SEQ},
          'ExpressionAttributeNames': {'#ttl': 'ttl'}}
    if since_ms is None:
        kw['UpdateExpression'] = 'SET #ttl = :t REMOVE PopAfter'
        kw['ExpressionAttributeValues'] = {':t': now_s + RETENTION_DAYS * 86400}
        after = None
        comment = 'pointer reset to the first event'
    else:
        # Just below every seq at since_ms, so pop's "seq > After" starts there.
        after = f'{since_ms - 1:015d}-9999999' if since_ms > 0 else None
        if after:
            kw['UpdateExpression'] = 'SET PopAfter = :a, #ttl = :t'
            kw['ExpressionAttributeValues'] = {':a': after,
                                               ':t': now_s + RETENTION_DAYS * 86400}
        else:
            kw['UpdateExpression'] = 'SET #ttl = :t REMOVE PopAfter'
            kw['ExpressionAttributeValues'] = {':t': now_s + RETENTION_DAYS * 86400}
        comment = 'pointer set to the first event received at or after since'
    table().update_item(**kw)
    remaining, capped = _count_after(key, after)
    out = {'key': key, 'reset': True, 'remaining': remaining, 'remainingCapped': capped,
           'comment': comment}
    if since_ms is not None:
        out['sinceMs'] = since_ms
    return respond(200, out)


def clear(req):
    key = req.key()
    deleted, lek = 0, None
    with table().batch_writer() as bw:
        while True:
            kw = {'KeyConditionExpression': Key('key').eq(key),
                  'ProjectionExpression': '#k, seq',
                  'ExpressionAttributeNames': {'#k': 'key'}}
            if lek:
                kw['ExclusiveStartKey'] = lek
            page = table().query(**kw)
            for it in page.get('Items', []):
                bw.delete_item(Key={'key': it['key'], 'seq': it['seq']})
                if it['seq'] != CURSOR_SEQ:      # the pop pointer goes too
                    deleted += 1
            lek = page.get('LastEvaluatedKey')
            if not lek:
                break
    return respond(200, {'key': key, 'deleted': deleted})


ROUTES = {'receive': receive, 'list': list_events, 'pop': pop, 'reset': reset,
          'clear': clear}


def handler(event, context):
    return run(event, 'webhook', ROUTES,
               index={'description': 'Capture inbound webhooks and read them back: all at once '
                                  '(list, newest first) or one at a time (pop, oldest first).'})
