# idp — integration notes

Source: `src/idp.js` (the service) and `src/idp_page.js` (its pages). New in 1.7.0. It takes the place of
an earlier stand-alone identity provider by the same author: same endpoints and grants, rebuilt to share
this API's domain, function package and conventions.

## Lambda function

### IdpFunction — `idp.handler`

* Runtime nodejs24.x, **MemorySize 1024**, **Timeout 29**. The memory is for making RSA keys
  (`idp/create`) and for checking passwords (scrypt).
* Invoked by API Gateway: `/idp` and `/idp/{proxy+}` (ANY), AWS_PROXY.
* Environment: `IDP_TABLE`, `JWT_MAX_LIFE_SECONDS` (from `JwtMaxLifeSeconds`), `BASE_URL`, build stamp.
* IAM: `AWSLambdaBasicExecutionRole` + DynamoDB `GetItem`, `PutItem`, `Query`, `DeleteItem`,
  `BatchWriteItem` on the table.

### IdpTable

`id` (S, hash) + `part` (S, range), TTL on `ttl`.

| id | part | What |
|---|---|---|
| provider id | `provider` | life, kid, public key, private key |
| provider id | `user#<name>` | sub, claims, scrypt hash of the password |
| provider id | `sub#<sub>` | which user has it; also keeps it unique |
| provider id | `client#<client_id>` | addresses, SHA-256 of the secret |
| provider id | `method#<name>` | what it says: amr, acr, age, or an error |
| `code:<hash>` | provider id | a code, for 60 seconds |
| `refresh:<hash>` | provider id | a refresh token, for 24 hours |
| `revoked:<jti>` | provider id | a revoked access token, until it would have expired |

Codes and tokens have hash keys of their own, so that load on one provider is spread over partitions.
DynamoDB removes expired items late, so every read checks `ttl` too.

## Decisions

* **`idp`, not part of `jwt`.** `jwt` signs what a script asks for. This decides what to sign, by
  signing a user in. A script that only needs a token should use `jwt`.
* **One provider per caller, in the path.** The API is open to anyone, so testers must not share users
  or keys. `ref` and `id` work as in `jwt`: 160 random bits, not stored, and `id` made from it one way.
* **The signing key is not encrypted under `ref`,** as a `jwt` key is, because the application calls
  `token` and has no `ref`. So whoever can read the table can sign. That is why keys are only made here
  and a real one cannot be brought in.
* **Only a successful sign-in redirects by itself.** Anyone can register an address, so an automatic
  redirect on error would let people use this domain to disguise links (RFC 9700, 4.11.2). Errors, and
  `prompt=none`, show a page with a link. Logout redirects only with a current ID token.
* **Credentials in an address are refused,** for the same reason and because addresses are logged.
* **The pages say they are for testing,** show where the sign-in returns to, take no name or logo from
  the provider, and cannot be put in a frame. Passwords typed into them are not stored or logged.
* **No sign-in session,** so no cookie: every test starts the same way.
* **A sign-in method states, it does not check.** It exists to see what an application does with `amr`,
  `acr`, `auth_time` or a refusal. Asking for a real second factor would test this service instead, and
  would make a load test depend on codes.
* **The order is: chosen, the user's own, asked for, none.** The user's own comes before `acr_values`, so
  that a user who cannot step up can be made; a user without one gets what the application asks for.
  `acr_values` is a wish in OpenID Connect, so one that nothing meets is not an error. The `claims`
  request parameter is not read.
* **The method is copied into the code and the refresh token,** so a later change to it, or to the user,
  does not rewrite how somebody signed in.
* **A method's refusal is sent to the application by itself,** the exception to the rule above: it comes
  only after a right password, just as a successful sign-in does.
* **`form_post` is a page that submits itself** with the one script the service has, allowed by its hash.
  Errors and Cancel are buttons on the page. `code id_token` with `form_post` is what Microsoft's portals
  use unless told otherwise.
* **No lockout.** A load test looks like an attack. Users are made up.
* **Every claim is always sent,** whatever the scopes, so that a missing claim is never a mystery.
* **Codes and refresh tokens are taken with a conditional delete:** of two parallel requests, one wins.
* **New users and clients are written only if absent,** so callers that make the same one at once get
  one user with one `sub`, and only one of them is given the client's secret.
* **`WWW-Authenticate` arrives as `x-amzn-remapped-www-authenticate`:** API Gateway renames it.

## Tests

`tests/node/idp.test.js` drives it as a browser and an application would, and checks the tokens with
`jose`. `health/check` signs a user in and verifies the ID token. `regression/test_idp.py` runs against
a deployment, and the load test has an `idp` state.
