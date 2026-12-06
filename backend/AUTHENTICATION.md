# RealityLens authentication

This backend provides email-verified accounts and short-lived bearer access
tokens. Route handlers validate requests and return the shared `{ "data": ... }`
or `{ "error": ... }` response envelope. Authentication rules live in
`app.services.auth.AuthService`; reusable hashing, OTP, email, and token code is
kept in `app.auth`.

## Workflow and modules

1. `POST /api/v1/auth/register` validates the name, email, and password,
   stores an Argon2id password hash and a keyed OTP digest, then asks the email
   adapter to deliver a six-digit code. New and duplicate addresses receive the
   same `202` response so registration does not disclose whether an address is
   already registered. A duplicate request does not change the existing account.
2. `POST /api/v1/auth/verify-email` checks expiry and attempt limits, activates
   the account, and consumes the OTP.
3. `POST /api/v1/auth/resend-otp` applies the server-side resend cooldown.
4. `POST /api/v1/auth/login` gives the same error for unknown email, wrong
   password, and unverified account; a successful login returns a signed JWT.
5. `GET /api/v1/users/me` validates the bearer JWT and returns the current user.
6. `POST /api/v1/auth/logout` uses stateless logout: the client discards its
   token. The server does not revoke it, so it remains usable until its expiry.

Important modules:

- `app.api.auth` and `app.api.users`: thin HTTP routes.
- `app.services.auth`: registration, verification, resend, and login rules.
- `app.auth.passwords`, `otp`, `tokens`, and `email`: reusable security and
  delivery components.
- `app.auth.dependencies`: request-scoped service and current-user dependencies.
- `app.schemas.auth` and `app.schemas.common`: validated input and response
  shapes; `app.core.errors` supplies consistent error responses.
- `app.db.session` and `app.db.models`: database sessions and persisted user,
  verification, and analysis records. Stage 4 does not change the schema.

## API examples

All request bodies use JSON.

### Register

`POST /api/v1/auth/register`

```json
{
  "name": "Ada Lovelace",
  "email": "ada@example.com",
  "password": "correct-horse-battery-staple"
}
```

Accepted (`202`):

```json
{
  "data": {
    "message": "If registration can proceed, verification instructions will be sent."
  }
}
```

The password must be 12–128 characters. The response never includes the OTP.

### Verify email

`POST /api/v1/auth/verify-email`

```json
{ "email": "ada@example.com", "otp": "123456" }
```

Success (`200`) returns `{ "data": { "user": { "id": "…", "name": "Ada Lovelace", "email": "ada@example.com", "is_verified": true } } }`.

### Resend OTP

`POST /api/v1/auth/resend-otp`

```json
{ "email": "ada@example.com" }
```

Accepted (`202`):

```json
{
  "data": {
    "message": "If verification is needed, a code has been sent when the resend cooldown allows."
  }
}
```

The same response is returned whether the account exists, is already verified,
or is still in its cooldown.

### Login

`POST /api/v1/auth/login`

```json
{ "email": "ada@example.com", "password": "correct-horse-battery-staple" }
```

Success (`200`) returns `access_token`, `token_type` (`bearer`), `expires_in`
(seconds), and the verified `user` object inside `data`. Send the token on
protected requests as `Authorization: Bearer <access_token>`.

### Current user

`GET /api/v1/users/me` requires the bearer token and returns the current verified
user in `data`. Missing, invalid, malformed, and expired tokens return `401`.

### Logout

`POST /api/v1/auth/logout` requires a bearer token and returns a confirmation
message in `data`. Since tokens are stateless, the client must delete its copy;
logout does not invalidate a stolen copy before expiry.

Validation errors return `422`; invalid OTP returns `400`; invalid login returns
`401`. Registration and resend use generic `202` responses even when delivery
fails, so they do not reveal account existence. Delivery failures produce a
sanitized event log; the account remains unverified and can retry by resending
after the cooldown.

## Environment configuration

Copy the repository-root `.env.example` to repository-root `.env`. Set
`REALITYLENS_DATABASE_URL` to the dedicated RealityLens development database
using a PostgreSQL role and password you already control locally. The example
leaves this value blank so the application cannot silently try the placeholder
`postgres:postgres` credentials. Do not change a PostgreSQL password to match
the example. URL-encode reserved characters in a password before putting it in
the URI, and never share the resulting `.env` value. The settings loader reads
this root `.env` regardless of the process working directory.

Also replace the intentionally invalid placeholder
`REALITYLENS_AUTH_SECRET_KEY` with a random secret of at least 32 characters.
`app.core.config.generate_auth_secret()` returns a
redacted `SecretStr` containing 48 bytes of cryptographic randomness; store its
secret value directly in a secret manager or local untracked `.env`, never in
logs or source control. Application startup rejects missing, short, and known
placeholder secrets. `.env` is ignored by the repository. Defaults are a 10-minute OTP expiry,
60-second resend cooldown, five OTP attempts, and 15-minute access token.

Email settings:

| Variable | Purpose |
| --- | --- |
| `REALITYLENS_EMAIL_BACKEND` | `memory` for a no-network adapter, or `smtp` for SMTP. |
| `REALITYLENS_SMTP_HOST` | SMTP server host. |
| `REALITYLENS_SMTP_PORT` | SMTP server port; default `587`. |
| `REALITYLENS_SMTP_USERNAME` / `REALITYLENS_SMTP_PASSWORD` | Optional credentials; configure both or neither. |
| `REALITYLENS_SMTP_SENDER` | Sender address configured with your mail provider. |
| `REALITYLENS_SMTP_USE_STARTTLS` | Must be `true`; insecure SMTP is rejected. |

To configure your own email provider later, supply its SMTP host, port, sender,
and (if required) username and app-specific password as environment variables.
Keep credentials in a local, untracked `.env` or a deployment secret manager.
Do not use a personal account password when the provider offers app passwords.
The SMTP adapter uses STARTTLS and never logs message bodies or credentials.
`REALITYLENS_APP_ENV` defaults to `production`; the in-memory adapter is
rejected there and is available only for explicit `development` or `testing`
configuration.
Automated tests inject the in-memory adapter and do not send email. With the
memory backend, messages exist only in that adapter's process memory; it is
intended for tests, not real account verification.

## Run locally

From the project root, after installing the project and its development extra:

```powershell
python -m pip install -e ".[dev]"
python -m uvicorn app.main:app --app-dir backend --reload
```

The interactive API reference is available at `http://127.0.0.1:8000/docs`.
The application does not create database tables on startup; use the protected
migration process documented in `MIGRATIONS.md` when a schema needs to be
applied.

In a second terminal, run `node frontend/dev-server.cjs` from the repository
root and open `http://127.0.0.1:5173`. The local frontend server proxies its
same-origin `/api/*` requests to the loopback backend, avoiding a permissive
CORS setting. Start `python -m app.worker.runner` from the repository root
after PostgreSQL is configured and the schema is already present. The worker
does not apply migrations.

Run the complete backend test suite from the project root:

```powershell
python -m pytest
```

Tests use isolated in-memory SQLite and a fake email adapter.

## Security limits

Access tokens are stateless and cannot be individually revoked; keep their
15-minute lifetime short and discard them at logout. There is no refresh-token
flow or global/IP login throttling in this stage. OTP verification attempts
and resend cooldown are enforced per account. Production deployment should use
HTTPS, a managed secret store, configured SMTP, and operational monitoring for
repeated authentication failures.
