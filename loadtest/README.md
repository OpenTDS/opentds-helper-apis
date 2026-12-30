# Load test

Three [Locust](https://locust.io) scripts that load a **deployed** Test Helper API for about
twelve minutes and reconcile the result through the API's own `recon` service. No AWS
credentials are needed.

```powershell
python -m pip install -r loadtest/requirements.txt
python loadtest/run.py --base-url https://api.example.com/v1 --users 20
```

Or in GitHub: **Actions -> Load test -> Run workflow**. It also runs after every real deploy,
at the same time as the regression suite, and production is not deployed unless both pass on
staging. The repository variable `LOADTEST_USERS` sets the number of users there (default 20).

| Script | Users | What it does |
|---|---:|---|
| `a_cycle.py` | 1 | creates 20 lists, two signing keys and an identity provider, then moves the state on every 90 s |
| `b_load.py` | `--users` | the main load: does the work of the current state |
| `c_recon.py` | 1 | lists the short and over records of all 20 lists, without pause, until `b_load.py` is complete; then checks the final counts |

`run.py` starts all three and gives one result. They can also be started one by one, on
different machines, with the same `LOADTEST_NAMESPACE` and `OPENTDS_BASE_URL`:
`locust -f loadtest/b_load.py --headless -u 20 -r 20`.

## Namespace

GitHub sets `GITHUB_RUN_ID` and `GITHUB_RUN_ATTEMPT` on every runner. The namespace is
`lt-gh<run id>-<attempt>`, so a re-run gets a new one. Outside GitHub, `run.py` makes one from
the time; `LOADTEST_NAMESPACE` overrides both. A namespace can be used once.

| Key | Holds |
|---|---|
| `<ns>` | variables `state` and `load` |
| `<ns>_lists` | the ids of the 20 lists |
| `<ns>_<rand10>` | one list; the same id names its webhook queue, recon set and lock |
| `<ns>_totp` | TOTP secrets, by user id |
| `<ns>_device_<random>` | one passkey |
| `<ns>_jwt` | the run's two `jwt` signing keys (RS256 and ES256), until the end of the run |
| `<ns>_idp` | the run's identity provider and its two clients (one with a secret, one with PKCE), until the end of the run |
| `<ns>_names_get` | (`perf` key) the time of every `names/get` in the main load |

## States

| State | Each iteration |
|---|---|
| `names` | a random female or male name -> its time, as the user saw it, to `perf/add` -> `lists/push` to a random list -> the person as one JSON event to `webhook/receive` -> `recon/expect` on the user id |
| `totp` | a random user from a random list -> `totp/set` with a new secret |
| `passkey` | a random user from a random list -> `passkey/register` on a new device |
| `webhook` | `webhook/pop` from a random queue -> `recon/confirm` on the user id |
| `lock` | `lock/acquire` (wait 20 s) -> the full list -> `lock/release` |
| `qr` | a QR code with random text, format and error correction |
| `jwt` | a random user from a random list -> `jwt/sign` for that user with one of the two keys -> the key's `jwks.json` -> `jwt/verify`, which must find the token valid |
| `idp` | a random user from a random list -> `idp/users/save` -> the sign-in page -> signs in with one of two sign-in methods, and takes the code from the redirect -> `token` (with the client's secret, or PKCE) -> `userinfo` -> `token` again with the refresh token. The ID tokens must have the method's `amr` |
| `finish` | everything stops |

Each user starts one iteration a second (`PACE` in `b_load.py`), so 20 users are about 80
requests a second in `names`. `webhook` runs faster than `names`, because it has the same 90 s
to empty the queues that `names` filled. `idp` runs slower, because it makes seven requests an
iteration: the same 80 a second or so.

## Pass or fail

The run fails if:

* more than 1% of the main load's requests fail (`LOADTEST_MAX_ERROR_PERCENT`), or a state did no work;
* any user id is still short when the load is complete, or is **ever** seen as over;
* any of the three scripts stops early.

Also if `perf/stats` does not count exactly as many `names/get` times as were sent with `perf/add`.

The summary has the main load's requests by state, then every `recon` call in a table of its own
(the main load's `expect` and `confirm`, and the watcher's `recon/list` calls), then the `names/get`
times read back from `perf/stats`.

Response times are reported, not judged. Results are in `loadtest-results/`: `summary.md`, a
Locust HTML report per script, and `recon-timeline.csv` (short and over through the run).

## Before a bigger run

* **Lambda concurrency.** New AWS accounts often start with a limit of 10. Check it with
  `aws lambda get-account-settings --query AccountLimit.ConcurrentExecutions`. Throttled
  requests count as failures here; they are not retried.
* **Where it runs.** GitHub's runners are mostly in the United States, so the times include
  the distance to your region. Compare runs from the same place only.
* **Data left behind.** Only the `jwt` signing keys and the identity provider are deleted at the end. Webhook events, recon sets and passkeys
  expire; lists, variables and TOTP secrets do not.
* Not covered: `mail`, `sms`, `voice`, `health` and `trace` (on purpose). `perf` is used only for `perf/add`. `jwt/keys/create` is called only
  twice, in setup: making RSA keys under load would measure the search for primes. `idp/create`, once, for the same
  reason. The load test reads ID tokens but does not check their signatures, which would be work for the
  load generator; `userinfo` checks the access token's, and the regression suite checks both.
