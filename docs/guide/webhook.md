## webhook — capture webhooks sent by the system under test

Use `webhook` when the application you are testing calls out to a URL (payment notifications,
status callbacks, integration events) and the test needs to prove the call happened with the
right content. Configure the application's webhook URL as
`{BASE}/webhook/receive?key=<RUNKEY>`; every request it makes is stored under that key.

* No registration: any key works the moment it is used. Use a fresh key per test run.
* Any method (GET, POST, PUT, PATCH, DELETE) is captured, with query parameters, headers, source
  IP and body. JSON bodies come back parsed under `json`.
* `status=` makes the catcher answer with that HTTP status (e.g. `status=503`) so you can test the
  sender's retry logic.

### Actions

```
{BASE}/webhook/receive?key=run-7Q2K9ZX4M1                 # the URL you give the system under test
{BASE}/webhook/receive?key=run-7Q2K9ZX4M1&status=500      # ...that fails, to exercise retries
{BASE}/webhook/list?key=run-7Q2K9ZX4M1                    # newest first
{BASE}/webhook/list?key=run-7Q2K9ZX4M1&since=1759112340&wait=20   # wait for one to arrive
{BASE}/webhook/pop?key=run-7Q2K9ZX4M1&wait=20             # next event, oldest first, once each
{BASE}/webhook/reset?key=run-7Q2K9ZX4M1                   # rewind pop (keeps the events)
{BASE}/webhook/reset?key=run-7Q2K9ZX4M1&since=1759112340  # ...to the first event at/after a time
{BASE}/webhook/clear?key=run-7Q2K9ZX4M1
```

### Fields to branch on

* `list` → `count`, `more`, `events[]` newest first. Each event: `method`, `query`, `headers`
  (lower-case names), `body` (text), `json` (parsed, JSON bodies only), `bodyBase64` (non-text
  bodies), `receivedTime` (epoch s), `receivedTimeMs`, `sourceIp`, `seq`. At most 500 per call
  (`limit` 1-500, default 50), always the newest.
* `pop` → `exhausted` (true = nothing handed out, `body: null`; with `pending: true` an event is
  arriving and was NOT consumed), `remaining` (up to 100, `remainingCapped`), then the event's own
  fields as in `list`.

### Recipe: assert a webhook was sent

```
1. key = {BASE}/lists/codes -> rand10                (unique per run)
2. Register {BASE}/webhook/receive?key=<key> as the webhook URL in the app under test
3. t0 = now (epoch seconds)
4. Trigger the business action in the app
5. GET {BASE}/webhook/list?key=<key>&since=<t0>&wait=20
   - count == 0 -> fail: no webhook within 20 s
   - assert events[0].json.<field> == expected
```

### Recipe: check every webhook, in the order it arrived

```
1. GET {BASE}/webhook/reset?key=<key>&since=<t0>    (t0 = just before triggering)
2. Trigger the business actions
3. Loop: GET {BASE}/webhook/pop?key=<key>&wait=20
   - exhausted false -> assert on this event, pop again
   - exhausted true  -> done if every expected event was seen, else pop again
```

### Pitfalls

* Header names are lower-cased; look up `events[0].headers["authorization"]`, not `Authorization`.
* The catcher stores everything it receives, including secrets in headers. Use test credentials.
* `wait` returns as soon as **any** matching event exists — use `since` so an older event from an
  earlier step does not satisfy the wait.
* `list` with `more: true` left out the OLDER events; `since=1&limit=1000` gives the newest 500.
  Use `pop` to see every event in order.
* `pop` hands an event out only once it is `settle` seconds old (default 2), so one still being
  stored by a concurrent request is never overtaken and skipped. Use `wait`; `settle=0` only for
  a single sender sending one request at a time.
* Events expire after 30 days.
