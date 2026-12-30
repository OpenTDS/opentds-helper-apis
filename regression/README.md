# Live regression suite

`tests/` checks the code offline, with AWS mocked. **This folder checks a deployment**:
the real API Gateway, Lambda, DynamoDB, S3, SES and the rest, over HTTPS, exactly as
a test script would call them. Run it after every deploy.

```powershell
pip install -r regression/requirements.txt
python -m pytest regression --base-url https://api.example.com/v1 -n 4
```

(`OPENTDS_BASE_URL` works instead of `--base-url`.) It needs no AWS credentials.

## What it checks

| File | Tests | What |
|---|---:|---|
| `test_deployment.py` | 9 | the deployed version matches this checkout; discovery documents; the service index |
| `test_spec_rules.py` | 616 | the rules every endpoint promises (llms.txt section 1), generated from the OpenAPI document for each covered service: documented responses, missing and malformed parameters, case-insensitive names, POST = GET, OPTIONS, key validation, unknown actions |
| `test_lists.py` | 153 | `lists` in depth: pop order and exhaustion, cyclepop passes, random, paging, reset and clear, variables and long polls, counters and their limits, the cleanup register, CSV/JSON import rules, the S3 upload, and parallel callers |
| `test_jwt.py` | 51 | `jwt`: every algorithm checked with PyJWT from the published JWKS, saved keys (PEM, encrypted, JWK), RSA key lengths, life and its cap, each negative test, verify, deletion, and parallel callers |
| `test_idp.py` | 157 | `idp`: whole federated sign-ins checked with PyJWT, the sign-in page and what it refuses, redirect addresses, PKCE, one-time codes, every grant, response type and mode, sign-in methods (`amr`, `acr`, `auth_time`, refusals), refresh, userinfo, introspection, revocation, logout, users, clients, deletion, expiry, and parallel callers |

Every response is also validated against the OpenAPI document as it arrives
(`rglib/client.py`), so a contract break fails the test that caused it.

Covered so far: `lists`, `jwt` and `idp` (what applications call, such as `idp/{id}/token`, is
in `test_idp.py` only: it follows OAuth, not the rules of section 1). The other services follow the same pattern: add the
service to `GENERATED` in `test_spec_rules.py` (with real values, as `Jwt` does there, where
the documented examples cannot be used as they are) and write its `test_<service>.py`.

## The recon gate

Every run reconciles its own tests through the deployment's `recon` service
(`rglib/gate.py`):

1. after collection, every test is **expected** under the key `regress-<run id>`,
   with `outcome=passed` and its node id kept as `info`;
2. as each test finishes it is **confirmed** with the outcome it really had, the
   build that served it and its duration;
3. at the end, `recon/get` must agree with pytest: matched groups = tests passed,
   mismatched = failed, errored or skipped, outstanding = tests that never reported.

The run fails if pytest fails **or** recon disagrees with it (or cannot be
reached). recon is a second witness, not the judge: pytest's own result still
decides. The result is printed at the end and written to `regression-gate.json`;
`recon/list?key=regress-<run id>&status=unreconciled` lists the failures too.
Turn it off with `--gate off`.

## Options and markers

| | |
|---|---|
| `-n 4` | parallel workers (pytest-xdist). Keep workers well below your account's **Lambda concurrency limit**: new accounts often start at 10, and a long poll holds a function for up to 20 s. Throttled requests are retried and counted, but a run that needs many retries is measuring capacity, not correctness |
| `-m "not slow"` | skip the tests that wait on purpose (long polls, the 20 s clamp) |
| `-m "not concurrency"` | skip the parallel-caller tests |
| `--run-id` | names every key the run writes (default: a timestamp and random suffix) |
| `--gate off` | no recon reconciliation |

Keys are `rg.<run id>.<worker>.<n>`, so runs never share data. Queue records are
cleared after each test; variables, counters and cleanup registers have no delete
action, so a few bytes per test stay behind under the run's own keys.

## Known failures

Tests marked `xfail(strict=True)` record a place where the deployment and the
documentation disagree. Each says which, and which to fix. `strict` means the
test turns red once the behaviour changes, so the mark gets removed.

There are none at present.

## In GitHub Actions

`.github/workflows/regression.yml` runs the suite by hand, nightly, and after
every real deploy (`deploy.yml` calls it). Set the repository variable
`REGRESSION_BASE_URL` (or `DOMAIN`). The job summary shows the results per file
and the recon gate; `regression-junit.xml` and `regression-gate.json` are kept as
artifacts.
