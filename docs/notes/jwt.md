# jwt — integration notes

Source: `src/jwt.js` (the service) and `src/jwt_page.js` (the page at `jwt/keys/upload`). New in 1.6.0.

## Lambda function

### JwtFunction — `jwt.handler`

* Runtime nodejs24.x, **MemorySize 1024**, **Timeout 29**. Signing takes milliseconds; the memory is
  for `keys/create`, because the time to find two primes varies: usually well under a second for
  2048 bits, a few seconds for 4096.
* Invoked by API Gateway: `/jwt` and `/jwt/{proxy+}` (ANY), AWS_PROXY.
* Environment: `JWT_TABLE`, `JWT_MAX_LIFE_SECONDS` (from `JwtMaxLifeSeconds`, default 86400),
  `BASE_URL`, build stamp.
* IAM: `AWSLambdaBasicExecutionRole` + DynamoDB `GetItem`, `PutItem`, `DeleteItem` on the table.

### JwtTable

* `id` (S, hash) + `part` (S, range; always `key` today, so an issuer could hold more keys later).
  kid, alg, origin, the public key (PEM and JWK), `sealed` (the private key), createdTime. No TTL.

## Decisions

* **Node, not Python.** The Node runtime has RSA, PSS, ECDSA, EdDSA and every PEM and JWK form built
  in; the Python one has no cryptography library.
* **The API is open, so the secret is the name.** `ref` is 160 random bits. `id` is made from it with
  SHA-256, so the public addresses do not give it away.
* **`ref` is not stored, and the private key is encrypted under it** (AES-256-GCM, key by
  HKDF-SHA256, the id as additional data). Reading the table is not enough to sign. The price is
  that a lost `ref` cannot be recovered, and its row can only be removed in the table itself.
* **Private keys go in and do not come out**, except from `keys/create`, once.
* **`exp` is capped** at `JwtMaxLifeSeconds` from now, also when the claims bring their own, and
  cannot be left out. So a leaked token stops working, and deleting a key ends what it can do.
  A missing-`exp` negative test is therefore not offered.
* **Out-of-range `life` is a 400**, against the clamping rule in CONVENTIONS.md: the test would
  otherwise fail later, somewhere else, when the token expires early.
* **The public addresses have the id in the path**, because OpenID Connect Discovery fixes the form
  `<issuer>/.well-known/openid-configuration`. The handler routes them under their documented names.
* **`authorization_endpoint` is listed but answers 404.** The specification requires the field and
  some libraries refuse a document without it.
* **Real environment keys** belong in a deployment in the team's own AWS account, not a shared one.
* `ref` is a query parameter, like everything else here. Access logging is off on the API, and
  `trace` never shows query strings; a proxy in between may still log addresses.

## Tests

`tests/node/jwt.test.js` checks every algorithm, key form and corruption with `jose`, an independent
library, from the published JWKS. `health/check` signs a token and verifies it with the Python ES256
code in `passkey_crypto.py`. `regression/test_jwt.py` runs against a deployment.
