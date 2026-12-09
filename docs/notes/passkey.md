# passkey — integration notes

Source: `src/passkey.py` (the service) and `src/passkey_crypto.py` (keys and signatures). New in
v1; no pre-v1 equivalent. Uses `common.run` / `Req` / `ApiError` / `respond` / `b64decode`.

## What it is

A software authenticator. The caller (a script playing the browser) passes the WebAuthn options
the relying party returned from its "begin" step; the service answers as an authenticator
would, and the caller posts the `credential` to the relying party's "finish" step. Output is the
WebAuthn Level 3 JSON form (`RegistrationResponseJSON` / `AuthenticationResponseJSON`), which
SimpleWebAuthn, py_webauthn and most server libraries take as it is.

## Lambda function

### PasskeyFunction — `passkey.handler`

* Runtime python3.12, **MemorySize 1024**, **Timeout 15**. The memory is for CPU: an `rs256`
  registration makes a 2048-bit RSA key in plain Python (about 0.9 s on a full core). `es256`
  key generation and signing take a few milliseconds, `eddsa` about 10 ms.
* Invoked by API Gateway: `/passkey` and `/passkey/{proxy+}` (ANY), AWS_PROXY.
* Environment: `PASSKEY_TABLE`, `PASSKEY_RP_IDS` (from `PasskeyRpIds`),
  `PASSKEY_RETENTION_DAYS` (from `PasskeyRetentionDays`, default 30), `BASE_URL`, build stamp.
  `PASSKEY_MAX_PER_KEY` (default 100) is read if set but not wired to a stack parameter.
* IAM: `AWSLambdaBasicExecutionRole` + DynamoDB `GetItem`, `PutItem`, `UpdateItem`, `Query`,
  `DeleteItem`, `BatchWriteItem` on the passkey table.

### PasskeyTable

* `key` (S, hash) + `cred` (S, range: the credential id, base64url). One item per passkey: user,
  userId, rpId, alg, `priv` (PKCS#8, base64), signCount, synced, discoverable, createdTime,
  lastUsedTime, `ttl` (lastUsedTime + retention). Reads ignore items past their `ttl`, because
  DynamoDB's TTL deletion can lag.
* Default encryption at rest (AWS owned key). A customer managed KMS key would cost every
  deployer USD 1 a month whether or not the stack is used, and would add little: anyone who can
  call the public endpoint can already read a private key through `passkey/get`.

## Decisions

* **No cryptography package.** The Lambda Python runtime has none (see `mail_crypto.py`).
  `passkey_crypto.py` carries P-256 ECDSA with RFC 6979 deterministic nonces and low-S
  signatures, Ed25519 (RFC 8032), RSASSA-PKCS1-v1_5/SHA-256 with 2048-bit key generation, DER
  (PKCS#8, SubjectPublicKeyInfo), JWK, COSE keys and a CBOR encoder. Only signing (and, for
  health/check, ES256 verification) is done here: the relying party verifies.
  `tests/test_passkey.py` checks the RFC 6979 and RFC 8032 known answers and verifies every
  credential with py_webauthn, an independent relying-party library.
* **Relying-party allow-list.** The endpoint is open, so it signs only for `PASSKEY_RP_IDS`
  (each entry also covers its subdomains, matched on a dot boundary) plus `localhost`; anything
  else is a 403. The rpId hash is inside the signed authenticator data, so the output is useless
  to any other site whatever origin the caller claims. `origin` is therefore free-form (any
  `scheme://host[:port]`), which allows wrong-origin negative tests.
* **Synced by default.** `synced=true` sets the BE and BS flags and reports counter 0, as iCloud
  Keychain and Google Password Manager passkeys do, so concurrent virtual users can share a
  passkey. `synced=false` is device-bound: counter + 1 per sign-in (atomic `ADD`). `counter=`
  overrides the reported value for clone-detection tests; the stored counter only moves forward.
* **Attestation `none`, AAGUID zero.** No device model is claimed.
* **Choosing the passkey** as a browser would: `allowCredentials` if listed, otherwise the key's
  discoverable passkeys for the rpId; `user` / `credentialid` narrow it. None: 404. Several: 409
  with `candidates`. An explicit `credentialid` outside `allowCredentials` is used, with a
  warning (a negative test).
* **Negative tests return 200.** `corrupt=` (and forcing an `alg` the options did not offer)
  produce output the relying party must reject, with a `warnings` entry; the test is whether the
  application refuses it. A corrupted registration is never stored.
* **`format=credential`** returns only the credential, so a load-test tool can save the whole
  body and post it on without parsing JSON.
* **`passkey/get` hands out the private key**, with a Chrome DevTools Protocol
  `WebAuthn.Credential` (`cdp`), so a browser test's virtual authenticator can use a passkey a
  script registered; `passkey/set` imports the other way (PKCS#8 P-256, Ed25519 or RSA).
* **health/check** registers a passkey for localhost, signs in with it, and verifies the ES256
  signature, rpId hash, challenge and counter itself.
