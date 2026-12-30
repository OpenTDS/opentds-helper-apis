# Test Helper API v1 — conventions

These rules apply to every v1 endpoint. They exist so that a person or an LLM
who has learned one service can guess the shape of any other.

## 1. URLs

```
https://api.<domain>/v1/<service>/<action>
https://api.<domain>/v1/<service>/<resource>/<action>
```

* Everything is lower case. Path segments are single words — no hyphens,
  underscores or camelCase.
* Services: `lists`, `names`, `lock`, `mail`, `sms`, `webhook`, `totp`, `passkey`, `jwt`, `idp`, `qr`, `perf`,
  `recon`, `voice`, `health`, `trace`.
* `GET /v1` returns an index of services; `GET /v1/<service>` returns that
  service's actions. An unknown action is a 404 whose body lists the valid ones.
* The version lives in the path. A future v2 is a separate API with its own
  storage, mapped at `/v2`; v1 URLs never change meaning.

## 2. Methods

* **Every endpoint answers GET.** An LLM can call the whole API with nothing
  but URLs.
* Endpoints that take a request body (`lists/import`, `mail/send`,
  `mail/attachments/save`, `passkey/register`, `passkey/sign`, `jwt/keys/save`, `jwt/sign`, `jwt/verify`, `idp/users/save`, `recon/expect`, `recon/confirm`, `voice/say`,
  `voice/save`, `voice/listen`, `voice/find`, `voice/compare`) also accept POST; the query-string parameters
  are the same. (`voice/say` also takes them as fields of a JSON body, where it
  adds `segments` and `pronounce`; the listening endpoints take the audio as the
  body, or as `audio` / `chunks` in a JSON body beside the parameters. The passkey
  endpoints take the application's WebAuthn options JSON as the body, or base64 in
  `options64` on a GET.)
* `webhook/receive` accepts any method, because it is the target a system
  under test calls.
* `idp/{id}/token`, `introspect` and `revoke` accept only POST, and `idp/{id}/authorize` signs in
  only on a POST: OAuth fixes their form, and credentials must not be in an address.
* Other endpoints ignore the method, so a POST with query parameters behaves
  the same as the GET. `OPTIONS` returns 204 with CORS headers.
* No authentication for callers. CORS is open (`Access-Control-Allow-Origin: *`). The one
  exception is `sms/receive`, which only capture handsets call: it requires the
  `X-Device-Key` header, so stored real texts are known to come from configured devices.
  `passkey` is open too, but signs only for the relying parties (domains) the deployment
  lists (`PasskeyRpIds`, plus `localhost`); any other is a 403. `jwt` signs only for a caller who
  holds the key's secret `ref`, and for at most `JwtMaxLifeSeconds`. An `idp` provider is changed
  only by whoever holds its secret `ref`; what applications call follows OAuth.

## 3. Query parameters

* Names are lower case, single words, and **matched case-insensitively**
  (`Key=` works the same as `key=`) on every service.
* One name per concept — no aliases.
* A parameter whose value is base64 ends in `64` (`text64`, `regex64`,
  `left64`, `prepend64`). Standard or URL-safe alphabet, padding optional.
  Use these for values containing `+ & % #`, which do not survive a query
  string.
* Booleans accept `true/false`, `1/0`, `yes/no`, `on/off`.
* Out-of-range numbers are clamped, not rejected, where a sensible clamp exists
  (`wait`, `scale`, `limit`, `context`). Malformed values are a 400. (`jwt/sign` refuses an
  out-of-range `life`: a token that lasts for less than was asked fails later, elsewhere.)

### Shared parameter vocabulary

| Parameter | Meaning everywhere it appears |
|---|---|
| `key` | Caller-chosen namespace or item key. 1–128 characters: letters, digits and `. _ - : @ + =`, starting with a letter, digit or `+`. Case-sensitive. (`+` must be sent as `%2B` — a bare `+` in a query string arrives as a space.) |
| `address` | An email address (the mail catcher's namespace). Case-insensitive. |
| `name` | A named item within a key (a variable, a counter). |
| `user` | A user within a key (`totp`, `passkey`), or of an identity provider (`idp`). |
| `ref` | A handle the API issued and you pass back: an import, a temporary attachment (received, or made without a `key`), a lock, a generated utterance (`v...`), a listening (`h...`), a trace (`1-...`), a key's signing reference (`j...`: secret), an identity provider's (`i...`: secret). Where two kinds of ref share an endpoint the first letter says which. |
| `value` | The value being stored (`recon`: the value being reconciled, matched on both sides). |
| `text` / `text64` | Literal text (QR payload, search term, words to speak, words expected to be heard). |
| `wait` | Seconds to hold the request open for something to happen, 0–20 (import: 0–25). 0 = return immediately. Opt-in (default 0) wherever there is a useful answer without waiting; the default is 20 on `voice/listen`, `voice/find` and `voice/compare`, which have nothing to say until the audio is transcribed. Out of time is a 200 with `pending: true`, never an error. |
| `since` / `until` | Time window, UTC epoch seconds. |
| `limit` | Maximum items to return. |
| `start` | First index to return (1-based). |
| `format` | Output or input format (`json`, `csv`, `svg`, `html`; for `voice`, the audio: `mp3`, `wav`, `pcm`, ...). |
| `seed` | Makes a random result repeatable. |
| `url` / `view` / `download` | On an action that returns a file (`mail/attachments/get`, `mail/attachments/make`, `voice/say`, `voice/get`): a presigned URL instead of inline base64, or a 302 to the file itself (shown / saved by a browser). `voice` adds `play`: an HTML page that plays the audio from script, with no player. |

## 4. Action vocabulary

The same verb means the same thing in every service.

| Action | Meaning |
|---|---|
| `push` | Append an item to the end of a queue. |
| `pop` | Take the next item and advance the pointer (consuming). |
| `cyclepop` | Hand out the next item and move it to the back, so items come round again instead of running out (`lists/cyclepop`; `recon/cyclepop`: the short group handed out least recently). Not consuming. |
| `random` | Return a random item without consuming it. |
| `get` | Read one thing. No side effects. |
| `set` | Create or overwrite a named value. |
| `add` | Add to an accumulator (counter increment, performance data point). |
| `expect` / `confirm` | Record the two sides of a reconciliation: a record a test submitted / a record it saw processed (`recon`; matched by count per key). |
| `list` | Read many things, with totals. |
| `reset` | Rewind a pointer. Data is kept. |
| `clear` | Delete every item of that collection under the namespace (`lists/clear` records, `mail/clear` messages, `webhook/clear` events, `perf/clear` results, `recon/clear` groups). |
| `delete` | Delete one item. |
| `acquire` / `release` | Take / give back a lock. |
| `send` / `receive` | Outbound / inbound message. |
| `register` / `sign` | Act as an authenticator: create a passkey / sign in with one (`passkey`). Each answers a challenge the application under test issued. |
| `create` / `verify` | Make a key pair and keep it / say whether a token is good (`jwt`). `idp/create` makes an identity provider. `jwt/sign` signs claims and returns the token. |
| `save` | Store a file, a private key (`jwt/keys/save`), or a user, client or sign-in method (`idp`). |
| `make` | Generate a file and store it (`mail/attachments/make`: a PDF). The same parameters and `seed` make the same bytes. |
| `say` | Turn text into spoken audio. The same request always returns the same stored audio. |
| `listen` | Turn audio into the words spoken in it. The same audio is transcribed once. |
| `find` | Search inside stored content: a file's text, or the words heard in audio. Same three modes everywhere: `text`, `regex`, `left` (+ `right`). |
| `compare` | How alike two stored things are (`same`, plus a measure). |
| `import` / `status` | Bulk load, and its progress. |
| `check` | Run a self-test and report it (`health/check`). |
| `upload` | Browser page for humans (HTML). `upload/url` returns a presigned S3 POST. |

Read-only nouns (`codes`, `regions`, `stats`, `series`, `keys`, `export`,
`voices`, `tags`) return the thing named.

## 5. Responses

* JSON (`application/json; charset=utf-8`) unless the action is explicitly a
  page (`text/html`), an image (`image/svg+xml`) or an export (`text/csv`).
* **Field names are camelCase.** User data you stored (list record fields,
  webhook bodies) is returned exactly as stored.
* Every response echoes the namespace it acted on (`key` or `address`).
* Times are UTC epoch **seconds**, in fields ending `Time` (`savedTime`,
  `createdTime`, `receivedTime`). Other units are in the name: `waitedMs`,
  `ageSeconds`, `timestampMs`, `bytes`, `sizeKb`.
* An empty queue is **not** an error: `pop` returns 200 with
  `exhausted: true` and a null item, so load-test tools do not count it as a
  failed request.
* A named thing that does not exist (`vars/get`, `totp/get`,
  `mail/attachments/get`, `recon/get` with `value=`, `passkey/get`) is a 404.
* An ambiguity the service will not guess at is a 409 that lists the choices:
  `passkey/sign` when several passkeys fit (`candidates`). `passkey/register`
  is a 409 when the options exclude a passkey the key holds, as an
  authenticator would refuse, or when the key holds 100 passkeys.
* A password-protected PDF, or an encrypted private key (`jwt/keys/save`), without the right `password` is a 422
  (`passwordRequired` / `passwordIncorrect`).
* Contention is not an error: `lock/acquire` returns 200 with
  `locked: false`.
* A request that asked to be refused rather than degraded is a 4xx:
  `perf/assert` with `strict=true` is a 412 when a check fails, and so is
  `recon/get` with `strict=true` when the key is not reconciled; `voice/say`
  with `strict=true` is a 422 when a tag would not be heard. Without `strict`
  all are 200 and the body says what happened (`pass`, `reconciled`,
  `tags[].rendered`).
  The one 5xx is `health/check` with `strict=true`: 503 unless `status` is
  `ok`, because that is what uptime monitors and load balancers expect.
* Over a deployment's spend limit is a 429 with a named flag
  (`voice/say`, `voice/listen`: `budgetExhausted`); what is already stored
  still works.
* Work that is still going on is not an error: 200 with `pending: true` and
  the answer fields `null` (`voice/listen`, `voice/find`, `voice/compare`).
  Work that ended badly is a 422 with `state: "failed"` (an import with no
  records, audio the transcriber could not use).
* A search that finds nothing is a 200 (`count: 0`; `voice/find` adds
  `found: false`), with a `hint`.
* Errors always have the shape

  ```json
  { "error": "human-readable message", "status": 400 }
  ```

  with extra fields when they help (`hint`, `allowed`, `received`). The OAuth endpoints of
  `idp` use the form of RFC 6749 instead (`error` is a code, with `error_description`). The only other
  exception is an error raised by API Gateway itself before the request reaches
  a service (throttling 429, 504 timeout): `{"error": "...", "gatewayError": "THROTTLED"}`.
* An unexpected fault is a 500 carrying only `errorType`, the AWS error `code`
  when there is one, and `requestId`; the exception itself goes to the log
  (search CloudWatch for `INTERNAL_ERROR requestId=<id>`). Every error message
  has AWS ARNs and account ids replaced with `<aws-resource>` / `<account>`;
  fields that echo the caller's input (`received`) are left as sent.
* `Cache-Control: no-store` on everything except discovery documents and the public addresses
  of a `jwt` key or `idp` provider (JWKS and OpenID Connect discovery document: 5 minutes).
* Every response carries `X-Build: <build>` — the deployment that produced it
  (`yyyymmdd.hhmm` UTC deploy time, or `dev`). All functions of a deployment
  share one build; `health/get` returns it with the contract `version`
  (`src/version.json`), `commit` and `deployedTime`.
* `traceId` is an AWS X-Ray trace id; `traceUrl` is its public page
  (`trace/get?ref=<traceId>&format=html`, no sign-in), `traceDataUrl` the same
  as JSON and `traceConsoleUrl` the AWS console view. A trace appears a few
  seconds after the response it belongs to; until then `trace/get` answers 200
  with `pending: true`.

## 6. Limits

* API Gateway gives up at 29 s, so `wait` is capped at 20 s (25 s for
  `lists/import`).
* A synchronous request body is capped at about 4 MB raw (6 MB Lambda payload,
  base64 overhead). Larger files go straight to S3 via an `upload/url`
  presigned POST.
* One `voice/say` utterance is at most 3000 characters (the speech engine's
  limit for one call).
* Anything billed by its length is only passed on when this service has
  measured the length itself: characters for `voice/say`; for `voice/listen`,
  seconds counted from uncompressed samples or MP3 frames. A format that only
  declares its duration (Ogg, FLAC, WebM, M4A, AMR) is refused, because an
  open endpoint cannot take a stranger's word for what a request will cost.
