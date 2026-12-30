# Federate an application with `idp`

These steps connect an application to an identity provider made by this API, so that a made-up user can
sign in to it. Use a test application: whoever has the provider's `ref` can sign in to it.
For Salesforce, use a Developer Edition org or a sandbox, not production.

## 1. Make the provider, a client and a user

```powershell
$api = 'https://api.example.com/v1'          # your deployment
$idp = Invoke-RestMethod "$api/idp/create"
$ref = $idp.ref                              # secret, and shown only now: keep it
$client = Invoke-RestMethod "$api/idp/clients/save?ref=$ref&client=my-app"

$claims = @{ email = 'ann@example.com'; email_verified = $true; name = 'Ann Test'
             given_name = 'Ann'; family_name = 'Test'; preferred_username = 'ann@example.com' } | ConvertTo-Json
$user = Invoke-RestMethod "$api/idp/users/save?ref=$ref&user=ann" -Method Post -Body $claims -ContentType 'application/json'

$idp | Format-List issuer, authorizeUrl, tokenUrl, userinfoUrl
$client | Format-List client, secret
$user | Format-List user, password
```

## 2a. Salesforce

1. **Setup → Auth. Providers → New**, and choose the provider type **OpenID Connect**.
2. Fill in:

   | Field | Value |
   |---|---|
   | Name / URL Suffix | anything, e.g. `Test_IdP` |
   | Consumer Key | `client` |
   | Consumer Secret | `secret` |
   | Authorize Endpoint URL | `authorizeUrl` |
   | Token Endpoint URL | `tokenUrl` |
   | User Info Endpoint URL | `userinfoUrl` |
   | Token Issuer | `issuer` |
   | Default Scopes | `openid email profile` |
   | Send access token in header | on |
   | Send client credentials in header | on or off: both work |

3. **Registration Handler**: this is Salesforce's own code that finds or makes the Salesforce user for the
   person who signed in. Salesforce can create a template for you; it must be completed for your org.
   **Execute Registration As**: a user who may manage users.
4. Save. Salesforce then shows a **Callback URL**. Register it exactly:

   ```powershell
   $callback = [uri]::EscapeDataString('<the Callback URL>')
   Invoke-RestMethod "$api/idp/clients/save?ref=$ref&client=my-app&redirect=$callback"
   ```

5. Open the **Test-Only Initialization URL** that Salesforce shows, and sign in as `ann`. Salesforce
   shows the user data it received. That proves the federation before the registration handler is involved.
6. To put the button on the login page: **Setup → My Domain → Authentication Configuration → Edit**, and
   tick the provider.

## 2b. Microsoft Power Pages (Dynamics 365 portals)

This is for the people who use a portal. The staff applications (Dynamics 365 Sales, Customer Service and
so on) sign in through Microsoft Entra ID, which does not take an OpenID Connect provider for its own staff.

1. In Power Pages, open the site, then its **Identity providers** page, and add a provider: **Other**, with the
   protocol **OpenID Connect**, and a name. (**External login** must be on.)
2. Power Pages shows a **Reply URL**. Register it exactly:

   ```powershell
   $reply = [uri]::EscapeDataString('<the Reply URL>')
   Invoke-RestMethod "$api/idp/clients/save?ref=$ref&client=my-app&redirect=$reply"
   ```

3. Fill in:

   | Setting | Value |
   |---|---|
   | Authority | `issuer` |
   | Metadata address | `openidConfigurationUrl` |
   | Client ID | `client` |
   | Client secret | `secret` |
   | Scope | `openid email profile` |
   | Response type | `code id_token` (the default), or `code` |
   | Response mode | `form_post` (the default); with `code`, Microsoft's instructions say `query` |

   In the additional settings, leave **Nonce** on. If you validate the issuer, the valid issuer is `issuer`;
   the valid audience is `client`.
4. To fill in the contact, map the claims under **Registration claims mapping**, e.g.
   `firstname=given_name,lastname=family_name,emailaddress1=email`. Any claim you give the user can be
   mapped, and so can `acr`.
5. Save, and wait a few minutes or restart the site. Open its sign-in page and choose the provider.
6. For sign-out: turn on **External logout**, and add the **Post logout redirect URL** as `logout=` in
   `idp/clients/save`.

Power Pages does not send `acr_values`, so it cannot ask for a level. Choose the sign-in method on the
sign-in page, or give it to the user (section 3).

## 2c. Amazon Cognito

1. In the user pool: **Social and external providers → Add an identity provider → OpenID Connect**.
2. Client ID `client`, client secret `secret`, scopes `openid email profile`, and the `issuer` as the
   issuer URL. Cognito reads the rest from the discovery document.
3. Map `email` to email, and whatever else the pool requires.
4. Register the pool's callback, `https://<your pool domain>/oauth2/idpresponse`, with
   `idp/clients/save?…&redirect=` as above.
5. Turn the provider on for the app client, and open the managed login page.

## 2d. Any other application

Give it the `issuer`, or the separate addresses if it does not read discovery documents, then register
its callback address. ID tokens are signed with RS256.

## 3. Vary how the user signed in

Save the methods to test, then choose one from the list on the sign-in page, or give it to a user:

```powershell
$save = "$api/idp/methods/save?ref=$ref"
Invoke-RestMethod "$save&method=password&amr=pwd&acr=urn:example:loa:1"
Invoke-RestMethod "$save&method=mfa&amr=pwd%20otp%20mfa&acr=urn:example:loa:2"
Invoke-RestMethod "$save&method=stale&amr=pwd&age=7200"                 # signed in two hours ago
Invoke-RestMethod "$save&method=refused&error=access_denied"            # the provider says no

Invoke-RestMethod "$api/idp/users/save?ref=$ref&user=ann&method=mfa"    # ann always signs in this way
```

The provider only says that MFA took place. The user is asked for nothing but the password.

## When it does not work

| What you see | Why |
|---|---|
| "The redirect_uri is not one this client is registered with" | The page shows the address the application sent. Register exactly that |
| "response_mode must be one of", or "response_type must be one of" | The application is set to something unusual: the page says what is possible |
| The application says the token request failed | The secret: `idp/clients/save?…&newsecret=true` makes a new one |
| The sign-in works, then the application refuses the user | Its user mapping. Check the claims, and in Salesforce the registration handler |

## Afterwards

Remove the provider from the application, then `idp/delete?ref=…`.
