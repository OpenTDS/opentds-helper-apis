# Changelog

All notable changes to this project are recorded here. Versions follow
[Semantic Versioning](https://semver.org/): the API path carries the major
version (`/v1`), so a breaking API change would be a new `/v2`, never a change
to `/v1`.

## Unreleased

### Changed

- The load test times each `names/get` in the main load and records it with `perf/add` under
  `<namespace>_names_get`. The summary reads it back with `perf/stats`, and the run fails if
  `perf` counts a different number of values than were sent.
- The load-test summary has a table of every `recon` call: the main load's `recon/expect` and
  `recon/confirm`, and the watcher's `recon/list` calls, which were measured but not shown.
- The regression suite covers every service the suite can reach without mail or a phone.
  `test_spec_rules.py` now generates the rules for `names`, `lock`, `webhook`, `totp`,
  `passkey`, `qr`, `perf`, `recon` and `health` as well, with real values where the documented
  examples cannot be sent together (1,504 tests). New in-depth files: `test_names_lock_qr.py`,
  `test_webhook_totp_perf.py`, `test_recon.py` and `test_passkey_health.py` (141 tests).

## 1.7.0 - not yet released

### Added

- `idp`: an OpenID Connect identity provider to federate an application with. `idp/create`
  makes one with its own issuer and key; `idp/users/save` and `idp/clients/save` add users
  and applications. It has a sign-in page, the authorization code (with PKCE), implicit,
  password, client credentials and refresh token grants, userinfo, introspection,
  revocation and logout. A provider can be changed only with its secret reference. New
  table and function; `JwtMaxLifeSeconds` also limits its tokens. Covered by
  `regression/test_idp.py` and by an `idp` state in the load test, which now takes about
  twelve minutes.
- `idp/methods/save`: named sign-in methods, which set `amr`, `acr` and `auth_time` or refuse
  the sign-in, chosen at a sign-in, for a user, or by the application's `acr_values`.
- `idp` answers with `response_mode=form_post` and the response types that combine `code` with
  tokens, which Microsoft Power Pages uses by default.
- `docs/federation.md`: Salesforce, Microsoft Power Pages (Dynamics 365 portals) and Amazon
  Cognito, step by step.
- The landing page's live examples go through a whole `idp` sign-in, with the page as the
  application and buttons for the calls that need a POST, and link to each service. **New person**
  makes up another user to add.

### Changed

- CORS responses name `Authorization` in `Access-Control-Allow-Headers`: the Fetch standard
  says that `*` does not include it.
- The README and the deployment guide say that the GitHub Actions route is tested, and the
  guide explains approving, re-running and queued releases.

## 1.6.0 - 2026-12-30

### Added

- `jwt`: signs JSON Web Tokens. `jwt/keys/save` keeps a private key (PEM or JWK) and
  `jwt/keys/create` makes one; `jwt/sign` turns claims into a token; each key has a JWKS
  and an OpenID Connect discovery document; `corrupt=`, negative `life` and `delay` make
  tokens an application must refuse; `jwt/verify` says why a token is not good. Keys are
  kept until deleted, encrypted under a signing reference that is not stored. New stack
  parameter `JwtMaxLifeSeconds` (default 86400). Covered by `regression/test_jwt.py`
  and by a `jwt` state in the load test.
- `scripts/publish.ps1`: publishes a tested commit of a private development repository
  to its public repository as one commit, after a scan for private names and keys.
- A third GitHub environment, `test`, for `setup-github-deploy.ps1` and "Deploy to AWS",
  and the environment variables `VOICE_REGION` and `SMS_REGION`.
- `loadtest/`: a ten-minute Locust load test of a deployed API. One script creates
  the data and moves the run through its states, one generates the load, and one
  watches `recon` throughout; the run fails if anything ends short or is ever
  over. See `loadtest/README.md`.
- `.github/workflows/loadtest.yml` runs it by hand and after every real deploy, at the
  same time as the regression suite. It needs no AWS credentials. A release reaches
  production only if both pass on staging, and `deploy.yml` refuses a real production
  deploy that does not come from `release.yml`.
- `regression/`: a live regression suite that checks a deployed API over HTTPS
  (733 tests; `lists` and `jwt` covered in depth, the other services to follow). Every
  response is validated against the OpenAPI document, and every test is
  reconciled through the deployment's own `recon` service: the run fails if
  recon and pytest disagree. See `regression/README.md`.
- `.github/workflows/regression.yml` runs it by hand, nightly, and after every
  real deploy from `deploy.yml`. It needs no AWS credentials.
- `pytest.ini`: `python -m pytest` still runs only the offline suite (`tests/`).
- `.github/workflows/release.yml`: the release pipeline. Offline tests, deploy
  to staging, the live regression on staging, then (after approval on the
  `production` environment) deploy to production and its regression. Staging
  and production are GitHub environments with their own AWS accounts and roles.
- `deploy.yml` takes the environment as an input and can be called by
  `release.yml`; `setup-github-deploy.ps1 -Environment staging|production` sets
  up one environment (its own role stack and environment-scoped variables).

### Changed

- `deploy.ps1` always exits with 0 when it succeeds. A check-only run in GitHub Actions
  was marked as failed when the stack did not exist yet.
- `setup-github-deploy.ps1` looks up a private repository's ids correctly from Windows
  PowerShell 5.1. Before, the role trusted only GitHub's older form of the subject claim.
- `test-deployment.ps1 -NoSmsReceive`: for a deployment without SMS device keys, where
  `sms/receive` answers 403 (disabled) and not 401. `deploy.yml` uses it when the
  environment has no `SMS_DEVICE_KEYS`.
- A GitHub deploy now stops unless the environment either has the secret
  `SMS_DEVICE_KEYS` or the variable `SMS_RECEIVE=off`: an empty key list
  switches `sms/receive` off, so that must be a decision, not an accident.
- The GitHub deploy role also trusts GitHub's **immutable** OIDC subject
  (`repo:<owner>@<id>/<repo>@<id>:environment:<name>`), which newer repositories
  use; `setup-github-deploy.ps1` looks the ids up. When AWS refuses the token,
  `deploy.yml` now prints the token's `sub` and `aud` to compare with the role.

### Fixed

- `lists/list` refuses a fractional `start` (`start=1.5` is a 400, as documented)
  instead of truncating it. Found by the live regression suite.

## 1.5.2 - 2026-12-25

1.5.0 and 1.5.1 were not published separately; this entry covers everything since
1.4.0.

### Added

- `recon`: `info=` names parameters (a correlation id, a host, a trace id) that are
  kept with each record and shown in `recon/list` and `recon/get`, but never
  compared, so each side can send its own.
- `recon/list?slower=<ms>` lists the submissions that took longer than a threshold
  (up to 250,000 records per key). The docs explain how to handle larger runs from
  the test script, using the `latencyMs` that `recon/confirm` returns.
- The API's home page and documents now link to this repository.

### Changed

- `robots.txt` lets AI assistants acting for a person (`Claude-User`,
  `ChatGPT-User` and others, listed in `USER_AGENTS` in `src/discovery.py`) call
  the whole API. Every other crawler is still kept out of `/v1/` apart from the
  documents.
- The `recon` function now has 1769 MB of memory (one full vCPU), because reading
  a large key is CPU-bound.

## 1.4.0 - 2026-12-10

### New service

- `passkey`: a software WebAuthn authenticator, so scripts can register passkeys
  and sign in with them (ES256, EdDSA, RS256). It covers negative tests (tampered
  signature, wrong site, cloned key, no user verification) and returns keys a
  browser's virtual authenticator can load. It only acts for the relying parties
  named in the new `-PasskeyRpIds` deploy parameter (`passkey_rp_ids` in
  Terraform), plus localhost; `-PasskeyRetentionDays` sets how long keys are kept.

### Added

- `webhook/pop` takes captured events one at a time, oldest first, and
  `webhook/reset` rewinds it without deleting anything.
- `devweb/opentds_load`: a single-script DevWeb load test that exercises every
  main path of a deployment (no email sending).
- README: how to let `mail/send` deliver into the inbox of the application under
  test, including while SES is in the sandbox.

### Changed

- Error messages no longer include AWS ARNs or account ids.
- The `recon` and `webhook` functions now have 1024 MB of memory.

## 1.3.0 - 2026-11-23

The API contract version reported by the deployment (`src/version.json`). 1.1 and
1.2 were never published separately; everything since 1.0.0 is listed here.

### New services

- `recon`: reconciles what a test submitted against what the system under test
  processed. `recon/expect` and `recon/confirm` record the two sides, `recon/get`
  gives the counts (matched, outstanding, unexpected, mismatched), and `recon/list`
  and `recon/cyclepop` hand out the records still to check.
- `health`: `health/get` reports the deployed version, build, commit and region;
  `health/check` sends a request with a known answer to every service and reports
  the result.
- `trace`: `trace/get` returns the AWS X-Ray trace of a request, cleaned and limited
  to this deployment, as JSON or an HTML page.

### Added

- `voice/listen`, `voice/find` and `voice/compare`: transcribe audio and check what
  was said, with a daily listening budget (`VoiceDailyListenSeconds`).
- `mail/attachments/make` generates a real PDF of a given page count or exact size,
  with known text on known pages and optional password protection. `mail/send`
  can attach a generated PDF in the same way (`filename=....pdf` with `pages` or
  `attachmentkb`).
- Every response carries an `X-Build` header naming the build that served it.
- X-Ray tracing, on by default (`Tracing` parameter / `tracing` variable).

### Not yet covered

- `scripts/test-deployment.ps1` does not yet test `recon`, `health` or `trace`; run
  `/v1/health/check` after a deploy to exercise them.

## 1.0.0 - 2026-11-19

First public release.

### Services

`lists`, `names`, `lock`, `mail`, `sms`, `webhook`, `totp`, `qr`, `perf` and
`voice`, at `https://api.<your-domain>/v1`, with discovery documents
(`/v1/openapi.json`, `/v1/openapi-3.0.json`, `/v1/llms.txt`, `/.well-known/*`).

### Deployment

- `deploy.ps1` deploys the CloudFormation stack into your own AWS account.
  `-CheckOnly` is a read-only dry run: it checks the tools, credentials, Route 53
  zone, name-server delegation and SES, and reports what a deploy would do.
- `scripts/test-deployment.ps1` checks a deployment end to end (52 tests, about a
  minute, PowerShell only) and prints a pass/fail table.
- `terraform/` builds the same stack with Terraform.
- New, not yet proven against a real account: GitHub Actions deploys with
  short-lived OIDC credentials (`scripts/setup-github-deploy.ps1`,
  `.github/workflows/deploy.yml`).

### Verified

- Deployed from a fresh clone into a new AWS account from Windows Server 2022
  with Windows PowerShell 5.1.
- Offline test suite (pytest + moto, and the Node.js lists suite) on every push.
