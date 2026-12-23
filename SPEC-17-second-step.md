# SPEC-17 — A second step at sign-in (MFA)

Status: **agreed in outline with the owner 2026-12-23; built for 5.3.** What the build
settled is marked *(build)*.
Release: **5.3**, before managed accounts (SPEC-16 §4.1).

## 1. Why

Run·dere knows where people will be and when their homes are empty. A password alone is
too little to protect that on a public address. An identity provider can ask for a second
step, but Run·dere's own passwords have none, so wherever they work they are the weaker way
in. An admin must be able to close that without an identity provider.

## 2. Decision

- **D-287 — An admin can require a second step from everyone, and nothing goes around it.**
  When it is required, no sign-in completes on a password alone: not on the web, in the
  apps, through a connected assistant, or after a password reset. The second step is a code
  from an authenticator app, with recovery codes for a lost phone. A sign-in through an
  identity provider counts only when a second step there is known (§5). Anyone can turn it
  on for themselves where it isn't required. Amends D-111 and D-194.

**Not offered:** codes by email or text message. A password reset already goes to the
mailbox, so an emailed code would make one mailbox enough to get in. **Later:** passkeys.
They resist phishing, but belong to one address, and a home server often has two.

## 3. Requiring it

- **Users › Sign-in security › "Require a second step"**, for admins. Or
  `TX_MFA_REQUIRED=true`, which the page shows and can't turn off.
- **An upgraded server** starts with it off, so nobody is locked out by an update. Admins
  see a notice until they turn it on or dismiss it. **A new server's** setup page has it
  ticked.
- The admin must have their own second step working before turning it on for others.
- **Turning it on** ends every session, app sign-in and connected-app grant that was made
  without a second step. The page says how many people that is.
- **Personal API tokens** act without a person there, so they can't ask for a code. The page
  counts those made without a second step. They are revoked too, unless the admin
  unticks that. Making one always needs a session that passed the second step.
  *(build)* The ones kept are marked at that moment, so a token made later never is, and
  can be revoked from the same page. A person who sets up their own second step ends their
  own older tokens with their other sessions, except those kept here.
- *(build)* **What was ended stays ended**, even if the requirement is lifted later.
- *(build)* **`TX_MFA_REQUIRED`** does the same at the first start with it on, API tokens
  included, and is logged. The server refuses to start with it on and no encryption key.
- *(build)* On a **new server** the requirement starts once the first admin's own second
  step works, so stopping halfway locks nobody out.
- **No exception by address or network.** The host name and a forwarded address come from
  the request, so a rule based on them could be talked around.
- **Turning it off** needs a fresh confirmation with a code. Each change is logged, and
  every admin is told.
- It needs the server's encryption key (D-151), as the codes' secret is stored encrypted.
  Without a key the page says what to set.

## 4. Setting it up and using it

- **Setting up:** scan a QR code or type the key, enter one code, then save ten recovery
  codes, shown once. The QR code is drawn by the server; no outside service sees it.
- **When it becomes required**, a person sets it up at their next sign-in, before anything
  else opens. Whoever knows only the password mustn't get there first, so this also takes a
  one-time link sent to the account's email. If the server can't send email, or the account
  has no address, an admin hands the person the link; the link doesn't replace the
  password. A new account sets it up as part of being created.
- *(build)* **The link** works once, for an hour by email and 24 hours handed over. Its
  secret follows a `#`, which browsers don't send, so it reaches no log. At most three are
  emailed in 15 minutes. The email says that someone has the password. Someone turning it
  on by choice opens an emailed link too, where email reaches them. An admin is only ever
  shown a link for someone no email reaches.
- *(build)* Setting up can mean installing an app, so its signed cookie lasts 30 minutes,
  not five. It opens nothing but these pages. Whoever is half signed in can only set up a
  first second step, never replace one.
- **Signing in:** the password, then a page for the code. Between the two there is no
  session, only a five-minute signed cookie good for nothing else.
- **A code works once.** Wrong codes are limited per account and per address, together with
  wrong passwords. The answer never says which of the two was wrong to someone who hasn't
  passed the password.
- **Confirming it's you** (SPEC-13 §3.2), and changing the password, the email or the second
  step, ask for a code too.
- **A password reset** never removes the second step or signs anyone in.
- **The person is emailed** when it is set up, removed, or a recovery code is used.

### 4.1 Lost phone

- A **recovery code** signs in once. New ones can be made at any time.
- An **admin** can clear someone's second step. It ends their sessions, is logged and is
  emailed to the person, who sets it up again with an emailed link. It gives the admin no
  way in: they still can't set or see that person's password (D-211).
- A **household manager** can do the same for an account they manage (D-286), never another.
- The **last admin** uses the command line on the server:
  `python -m app.cli mfa-clear <username>`. `mfa-link <username>` prints a setup link.

## 5. Identity providers

- **SSO accounts:** the provider asks for the second step. Run·dere accepts the sign-in when
  the provider's token says one was used (`amr`). Many don't say, so an admin can state
  "This provider requires a second step" (`TX_OIDC_MFA_TRUSTED=true`). Otherwise Run·dere
  asks for its own as well. It never assumes.
  *(build)* The values are those of RFC 8176 §2. `mfa` counts, and so does `pwd` together
  with `otp`, `hwk` or `sc`. Nothing else does: not one method alone, not `sms` or `mca`,
  not a value the RFC doesn't list, and not `amr` as text instead of a list.
- **A trusted proxy header:** the same, with `TX_AUTH_PROXY_MFA_TRUSTED`.
- **An address that requires SSO** refuses the apps' password sign-in too, from 5.3.
  `TX_OIDC_FORCE_API_LOGIN` becomes **on** by default; it was off only until the apps could
  sign in through the browser (D-194), which both now do. Apps already signed in stay so.
- **An account that has moved to SSO** can no longer sign in with the Run·dere password it
  had before. An admin can turn passwords back on for that account, in case the provider is
  lost. This applies whether or not a second step is required, and the upgrade never
  removes the only way in: an account keeps its password until its next SSO sign-in.
  *(build)* A password an admin turned back on stays on through later SSO sign-ins. The
  operator can do it with `python -m app.cli set-password`. A reset link sent before the
  account moved stops working.
- *(build)* **Confirming it's you with SSO** (SPEC-13 §3.2) counts when the provider's token
  shows a second step, or takes the person's own code after the round trip.

## 6. Every way in

| Way in | When a second step is required |
|---|---|
| Web password | Password, then code |
| `/api/v1/auth/login` | Refused with `mfa_required`: use the browser sign-in. `/api/v1/auth/methods` says `password: false` |
| App or connected assistant (`/oauth/authorize`) | Through the web sign-in, so the same |
| App refresh token, connected-app grant | Works only if it began with a second step |
| Setup, registration, a household or managed account's link | Sets it up before anything opens |
| Password reset | Changes the password, then signs in as usual |
| SSO, proxy header | §5 |
| Personal API token | Made only from a session that passed. Older ones revoked, §3 |
| Capture key and signed capture | Not a sign-in: adds to an inbox and reads nothing back. The build proves this |
| Linked trips (SPEC-14) | A credential between servers for one trip. Accepting an invitation needs a session that passed |
| Demo server | Off: it holds nothing real and changes nothing (D-198) |

`/api/v1/auth/methods` adds `mfa_required`, so apps can say why. An account with its own
second step on follows the same table when the server doesn't require one.

## 7. Data

`user_mfa`: `user_id` (unique), `secret_enc`, `confirmed_at`, `last_step` (so a code works
once), and *(build)* `pending_enc` (a key being set up; the old one works until it is proven)
and `link_hash`, `link_expires_at` (the setup link). *(build)* `users.password_kept` and
`personal_api_tokens.mfa_waived` record an admin's choices in §5 and §3. `mfa_recovery_codes`: `user_id`, `code_hash`, `used_at`. Web sessions, refresh
tokens, grants and personal tokens record whether a second step was passed. Never exported
(SPEC-13 §2), never logged, removed with the account. One small new dependency draws the
QR code.

## 8. Tests the build must have

- One test walks every route that issues a session or a token, and fails when a new one
  isn't in §6's table.
- With it required: a correct password alone opens nothing, on any row of §6. A session
  made before it was required no longer works.
- A code can't be used twice, even in two requests at once. Neither can a recovery code.
- Someone with only the password can't set up the second step. The five-minute cookie opens
  no page, API or MCP call.
- An admin who clears someone's second step can't then sign in as them.
- An SSO sign-in with no `amr`, and no statement from the admin, is asked for a code.
- On an address that requires SSO, the apps' password sign-in is refused. An account that
  has moved to SSO can't use its old password on any address.
- Upgrading from 5.2.1 with it off changes nobody's sign-in, except as §5 says.
