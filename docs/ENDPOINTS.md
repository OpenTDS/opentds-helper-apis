# Test Helper API v1 — endpoint map

Base: `https://api.<domain>/v1`. All endpoints answer GET; `(+POST)` marks
those that also take a request body. Parameter names in the "Old" column are
the pre-v1 names, for anyone porting a script.

## lists — keyed test-data queues, run variables, counters, cleanup register

| v1 | Params | Old |
|---|---|---|
| `lists/push` | `key`*, any other params become record fields | `/data/new` |
| `lists/pop` | `key`* | `/data/pop` |
| `lists/cyclepop` | `key`* | — (new: pop that starts again at record 1) |
| `lists/random` | `key`* | `/data/get` |
| `lists/list` | `key`*, `start`, `limit` | `/data/list` (variables moved to `vars/list`) |
| `lists/reset` | `key`* | `/data/reset` |
| `lists/clear` | `key`* (records only; vars, counters and cleanup register are kept) | `/data/clear` |
| `lists/codes` | — | `/data/random` |
| `lists/vars/set` | `key`*, `name`*, `value`* | `/data/savevariable` |
| `lists/vars/get` | `key`*, `name`*, `equals`, `wait` | `/data/getvariable` |
| `lists/vars/list` | `key`* | new (was inside `/data/list`) |
| `lists/counters/add` | `key`*, `name` (default `default`), `increment` (default 1) | `/data/updatecount` |
| `lists/counters/get` | `key`*, `name` | `/data/getcount` |
| `lists/cleanup/push` | `key`*, `value`*, `note` | `/data/savecleanup` |
| `lists/cleanup/pop` | `key`* | `/data/getcleanup` |
| `lists/cleanup/list` | `key`*, `status` (all/pending/removed) | `/data/listcleanup` |
| `lists/upload` | `format` (csv/json, preselects the page) | `/data/uploadcsv`, `/data/uploadjson` |
| `lists/upload/url` | `key`*, `format`*, `size` | `/data/uploadurl` |
| `lists/import` (+POST) | `key`*, `format`* (csv/json), `ref` (GET form), `wait` (0–25, default 25), `delimiter` | `/data/importcsv`, `/data/importjson` |
| `lists/import/status` | `key`*, `ref` | `/data/importstatus` |

## names — regional personas

| v1 | Params | Old |
|---|---|---|
| `names/get` | `region` \| `notregion`, `seed` | `/name/get` |
| `names/regions` | — | `/name/regions` |

## lock — short-lived mutual exclusion

| v1 | Params | Old |
|---|---|---|
| `lock/acquire` | `key`*, `wait` (0–20) | `/lock/lock` |
| `lock/release` | `ref`* | `/lock/release?lockid=` |

## mail — inbound catcher, outbound send, attachment store

| v1 | Params | Old |
|---|---|---|
| `mail/pop` | `address`*, `wait` (0–20), `grace` | `/email/pop?email=` |
| `mail/reset` | `address`* | `/email/reset` |
| `mail/clear` | `address`* | `/email/clear` |
| `mail/send` (+POST; JSON body can carry several attachments) | `from`*, `to`*, `subject`*, `body`* (GET; POST body is the message), `attachmentkb`, `filename`, `key` (saved attachment), `ref` (received or made attachment), `prepend64`, `overwrite64`, `append64`; a generated attachment named `*.pdf` is a real PDF: + `pages`, `password`/`password64`, `seed`, `paper` | `/email/send` (`fromaddress`, `toaddress`, `message`, `attachmentsize`, `name`/`attachmentname`, `injectstart`/`injectmiddle`/`injectend`) |
| `mail/attachments/save` (+POST) | `key`*, `filename`, `ref` (promote a received attachment; POST body = raw bytes as application/octet-stream, or base64 text) | `/email/saveattachment` |
| `mail/attachments/get` | `key` \| `ref`, `url`, `download`, `view`, `password`/`password64` | `/email/getattachment`, `/email/getreceivedattachment` |
| `mail/attachments/delete` | `key`* | `/email/deleteattachment` |
| `mail/attachments/find` | `key` \| `ref`, one of `text`/`text64`, `regex`/`regex64`, `left`(+`right`)/`left64`/`right64`; `password`/`password64`, `in` (`text`\|`metadata`\|`all`), `exact`, `context`, `ignorecase`, `dotall`, `limit` | `/email/findinattachment` (`search`, `leftboundary`/`lb`, `contextchars`, `maxresults`) |
| `mail/attachments/compare` | `key` \| `ref`, `otherkey` \| `otherref`, `password`/`password64`, `otherpassword`/`otherpassword64` | — (new) |
| `mail/attachments/make` | `pages` (1–500), `kb` (exact size, ≤ 6000; ≤ 2048 with a password), `prepend64` (top of page 1), `overwrite64` (middle page), `append64` (end of last page), `key` (save; else a 7-day `ref`), `filename`, `title`/`author`/`subject` (+`64`), `meta64` (JSON of custom properties), `password`/`password64` (AES-256), `seed`, `paper` (`a4` \| `letter`), `url`, `view`, `download` | — (new) |
| `mail/attachments/text` | `key` \| `ref`, `password`/`password64`, `page`, `format` (`json`\|`text`) | — (new) |
| `mail/attachments/upload` | — | `/email/upload` |
| `mail/attachments/upload/url` | `key`*, `filename`, `size` | `/email/uploadurl` |

## sms — text messages (real capture handsets, real sends, simulated sends)

| v1 | Params | Old |
|---|---|---|
| `sms/receive` (POST, **`X-Device-Key` header required**) | `number`*; JSON body `{sender, time, body}` | `POST /sms/save?service=` |
| `sms/get` | `number`*, `wait` (0–20), `since`, `real` | `/sms/latest?service=` |
| `sms/list` | `seconds` (default 300), `number`, `real` | `/sms/recent` |
| `sms/send` | `number`* (registered handsets only), `code`, `body` | `/sms/send?service=&message=` |
| `sms/mocksend` | `number`* (not a registered handset), `code`, `body`, `from` | new |

## webhook — capture inbound webhooks

| v1 | Params | Old |
|---|---|---|
| `webhook/receive` (any method) | `key`*, `status` (HTTP status to answer with, default 200) | `POST /webhook/webhook` |
| `webhook/list` | `key`*, `since`, `wait` (0–20), `limit` (1–500, default 50; newest first) | `/webhook/list` |
| `webhook/pop` | `key`*, `wait` (0–20), `settle` (0–10, default 2) — next event, oldest first, once per key | (new) |
| `webhook/reset` | `key`*, `since` — rewind `pop`, keep the events | (new) |
| `webhook/clear` | `key`* | `/webhook/clear` |

## totp — RFC 6238 codes

| v1 | Params | Old |
|---|---|---|
| `totp/set` | `key`*, `user`*, `secret`*, `digits`, `period`, `algorithm` | `/totp/savesecret` |
| `totp/get` | `key`* + `user`*, or `secret` (stateless); `digits`, `period`, `algorithm` with `secret`; `time` (codes for that moment, UTC epoch seconds) | `/totp/getcode` |

## passkey — a software authenticator for passkey (WebAuthn) sign-up and sign-in

New in v1 (no pre-v1 equivalent). The script plays the browser: it passes the options the
application under test returned from its "begin" step, and posts the `credential` it gets back to
the "finish" step. Only relying parties on the deployment's allow-list (`PasskeyRpIds`, each with
its subdomains, plus `localhost`) are signed for: any other is a 403. A passkey is kept 30 days
after its last use; at most 100 per key.

| v1 | Params |
|---|---|
| `passkey/register` (+POST; body = the creation options JSON) | `key`*, `options64` (GET), `rpid`, `origin`, `challenge`, `user`, `userid`, `alg` (`es256` \| `eddsa` \| `rs256`), `uv`, `synced` (default true: BE/BS flags, counter 0), `discoverable`, `corrupt` (`challenge` \| `rpid` \| `type` \| `flags`), `format` (`json` \| `credential`) |
| `passkey/sign` (+POST; body = the request options JSON) | `key`*, `options64` (GET), `rpid`, `origin`, `challenge`, `user`, `credentialid`, `uv`, `counter`, `corrupt` (`signature` \| `challenge` \| `rpid` \| `type` \| `flags`), `format` |
| `passkey/list` | `key`*, `user`, `rpid` |
| `passkey/get` | `key`*, `credentialid`* — with the private key (PKCS#8) and a CDP `WebAuthn.Credential` |
| `passkey/set` | `key`*, `user`*, `credentialid`*, `rpid`*, `privatekey64`*, `userid`, `counter`, `synced`, `discoverable` |
| `passkey/delete` | `key`*, `credentialid`* |
| `passkey/clear` | `key`* |

## jwt — signed JSON Web Tokens

New in 1.6.0. Signs claims with a private key you save or have made, and publishes the public key so
an application accepts the token. `ref` (secret, shown once) signs; `id` (public) is in the issuer and
JWKS addresses. Keys are kept until deleted; tokens last at most `JwtMaxLifeSeconds`.

| v1 | Params |
|---|---|
| `jwt/keys/save` (+POST; body = PEM or JWK) | `privatekey64`* (GET), `kid`, `alg`, `password` |
| `jwt/keys/create` | `alg` (`RS256` default, `RS384`, `RS512`, `PS256`, `PS384`, `PS512`, `ES256`, `ES384`, `ES512`, `EdDSA`), `bits` (`2048` \| `3072` \| `4096`), `kid` |
| `jwt/keys/get` | `id` or `ref` |
| `jwt/keys/delete` | `ref`* |
| `jwt/keys/upload` | — (a page for people) |
| `jwt/sign` (+POST; body = the claims JSON) | `ref`*, `claims64`* (GET), `life` (default 3600), `delay`, `alg`, `typ`, `header64`, `corrupt` (`signature` \| `key` \| `payload` \| `kid` \| `none`), `format` (`json` \| `token`) |
| `jwt/verify` (+POST; body = the token) | `token`* (GET), `id` or `ref`, `iss`, `aud`, `leeway` |
| `jwt/{id}/jwks.json` | — (fetched by the application) |
| `jwt/{id}/.well-known/openid-configuration` | — (fetched by the application) |

## idp — an OpenID Connect identity provider

New in 1.7.0. A provider with users, clients and a sign-in page, to federate an application with. `ref`
(secret, shown once) changes it; `id` (public) is in the issuer. Kept until deleted.

| v1 | Params |
|---|---|
| `idp/create` | `life` (default 3600) |
| `idp/get` | `id` or `ref` |
| `idp/delete` | `ref`* |
| `idp/users/save` (+POST; body = the claims JSON) | `ref`*, `user`*, `password`, `sub`, `method`, `claims64` (GET) |
| `idp/users/list` | `ref`*, `limit` |
| `idp/users/delete` | `ref`*, `user`* |
| `idp/clients/save` | `ref`*, `client`, `redirect`, `logout`, `public`, `newsecret` |
| `idp/clients/list` | `ref`*, `limit` |
| `idp/clients/delete` | `ref`*, `client`* |
| `idp/methods/save` | `ref`*, `method`*, `amr`, `acr`, `age`, `error` |
| `idp/methods/list` | `ref`*, `limit` |
| `idp/methods/delete` | `ref`*, `method`* |
| `idp/{id}/.well-known/openid-configuration`, `idp/{id}/jwks.json` | — (fetched by the application) |
| `idp/{id}/authorize` | OpenID Connect parameters; POST with `username`, `password` and optionally `method` signs in |
| `idp/{id}/token`, `introspect`, `revoke` (POST) | OAuth form parameters |
| `idp/{id}/userinfo` | — (`Authorization: Bearer`) |
| `idp/{id}/logout` | `post_logout_redirect_uri`, `id_token_hint`, `client_id`, `state` |

## qr — QR codes

| v1 | Params | Old |
|---|---|---|
| `qr/get` | `text` \| `text64`, `format` (json default, svg, html), `ecc`, `scale`, `border`, `version` | `/qr/get`, `/qr/svg`, `/qr/show` |

## perf — performance results and statistics

| v1 | Params | Old |
|---|---|---|
| `perf/add` | `key`*, `value`*, `ok`, `time`, `raw` | `/perf/add` (`ts`) |
| `perf/stats` | `key`*, `p`, `since`, `until` | `/perf/stats` (`from`, `to`) |
| `perf/series` | `key`*, `interval`, `p`, `since`, `until` | `/perf/series` |
| `perf/assert` | `key`*, `<stat><op>=<n>` checks, `strict`, `since`, `until` | `/perf/assert` |
| `perf/keys` | `prefix` | `/perf/keys` |
| `perf/clear` | `key`* | `/perf/clear` |
| `perf/export` | `key`*, `format` (csv/json), `limit`, `since`, `until` | `/perf/export` |

## recon — reconcile what a test submitted with what was processed

New in v1 (no pre-v1 equivalent). Every `expect` and `confirm` is one record; records are
matched **by count** per match key — the whole value, or its last N characters with
`suffix=N` (so full values can meet masked ones). Each key (group) is `matched`,
`mismatched` (1 vs 1, a field differs), `reconciledByCount` (equal counts above 1), `short`
or `over`. Any parameter not listed on `expect`/`confirm` is a field; the ones
`info` names are kept and shown but never compared. A key is kept 30 days
from its first write.

Speed is of the essence: `slower` and `fields` read every record under the key, up to 250,000.
If more are expected, the test script should store very slow records itself, from the `latencyMs`
that `recon/confirm` returns (`lists/push` to a `…-slow` key).

| v1 | Params |
|---|---|
| `recon/expect` (+POST; body = JSON, CSV with a `value` column, or one value per line, up to 5,000) | `key`*, `value`* \| `value64` (GET), `suffix` and `ignorecase` (the first write fixes them), `info` (names kept but not compared), `perfkey`, `format` (POST), any other name = a field |
| `recon/confirm` (+POST) | as `recon/expect` |
| `recon/get` | `key`*, `value` \| `value64` (one group), `wait` (0–20), `strict` (412 unless reconciled), `grace`, `sla`, `fields` |
| `recon/list` | `key`*, `status` (`matched` \| `mismatched` \| `reconciledByCount` \| `short` \| `over` \| `unreconciled` \| `all`), `slower` (ms: only groups that took longer, slowest first), `start`, `limit` (≤ 1000), `format` (json/csv), `fields` |
| `recon/cyclepop` | `key`* |
| `recon/clear` | `key`* |

## voice — speaking to a voice interface, and hearing what it says back

New in v1 (no pre-v1 equivalent). `ref` = a generated utterance (`v...`, kept 30 days after its
last use) or a listening (`h...`: audio given to `voice/listen` and the words heard in it, kept
30 days); `key` = saved audio (kept until deleted) — the same two words as mail attachments.

| v1 | Params |
|---|---|
| `voice/say` (+POST; JSON body adds `segments`, `pronounce`) | `text` \| `text64` (may carry `[tags]`), `emotion`, `voice` (name \| `random`), `language`, `engine` (`neural` default \| `standard` \| `generative`), `format` (`mp3` default \| `ogg` \| `wav` \| `pcm` \| `mulaw` \| `alaw`), `hz`, `seed`, `strict`, `url`, `view`, `download`, `play` (a page that plays it, no player); or `ref` \| `key` in place of text to say a stored utterance again |
| `voice/get` | `ref` (`v...` or `h...`) \| `key`, `url`, `view`, `download`, `play` |
| `voice/save` (+POST) | `key`*, `ref` (pin a generated utterance, or keep heard audio; POST body = a recording, raw bytes as application/octet-stream or base64 text), `filename` |
| `voice/delete` | `key`* |
| `voice/voices` | `language`, `engine` |
| `voice/tags` | — |
| `voice/listen` (+POST) | The audio: POST body (raw bytes as application/octet-stream, base64 text, or JSON `audio` \| `chunks`), or `ref` \| `key`. `format` (`pcm` \| `mulaw` \| `alaw`, headerless audio only), `hz` (required with `pcm`), `language` (`en-AU` default \| a code \| `auto`), `wait` (0–20, default 20). WAV, MP3 and raw samples only |
| `voice/find` (+POST) | The audio as for `voice/listen`; one of `text` \| `text64`, `regex` \| `regex64`, `left` (+ `right`) \| `left64`, `right64`; `fuzzy` (`true` \| 0.5–1), `exact`, `ignorecase`, `context` (words, default 5), `limit` (default 20), `wait` |
| `voice/compare` (+POST) | The audio as for `voice/listen`; `text` \| `text64` \| `otherref` \| `otherkey` (none: round trip of an utterance), `min` (adds `pass`), `wait` |

## health — which build is deployed, end-to-end self-test

New in v1 (no pre-v1 equivalent). Every response also carries the build as the `X-Build` header.

| v1 | Params |
|---|---|
| `health/get` | — (build, region, services, last check, `traceUrl` / `traceDataUrl` / `traceConsoleUrl`; calls nothing) |
| `health/check` | `fresh` (run now unless the last check is under 30 s old; otherwise cached for 60 s), `strict` (503 unless `status` is `ok`); returns `traceUrl` (this request) and `checkTraceUrl` (the run behind the result), both public `trace/get` pages |

## trace — where a request's time went (X-Ray, cleaned for the public)

New in v1 (no pre-v1 equivalent).

| v1 | Params |
|---|---|
| `trace/get` | `ref`* (X-Ray trace id), `format` (`json` default \| `html`), `wait` (0–20) |

## discovery

| URL | What |
|---|---|
| `/v1` | Service index (JSON) |
| `/v1/<service>` | Actions for one service (JSON) |
| `/v1/openapi.json`, `/.well-known/openapi.json` | OpenAPI 3.2.1 |
| `/v1/openapi-3.0.json` | The same in OpenAPI 3.0.3 |
| `/v1/llms.txt`, `/llms.txt`, `/.well-known/llms.txt` | LLM guide (Markdown) |
| `/.well-known/api-catalog` | RFC 9727 API catalog |

## Removed from v1

The API-key authorizer.
