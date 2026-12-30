# Self-hosting Run·dere

Run·dere runs as one container plus a Postgres database, behind a reverse proxy
that terminates TLS. Start from
[`deploy/docker-compose.example.yml`](../deploy/docker-compose.example.yml): every
setting it uses is documented inline.

## 1. Before you start

- A host with Docker (Compose or Portainer).
- A reverse proxy with TLS, such as Traefik or Caddy. The example uses Traefik
  labels on an external network called `proxy`.
- A hostname. A public one is needed for the iOS app, AI assistants (MCP) and
  Let's Encrypt. A LAN-only hostname with your own certificate authority also
  works for a home-only setup.

## 2. Secrets

Generate each one, store it somewhere safe, and never commit it:

| Setting | How |
|---|---|
| `TX_JWT_SECRET` | `openssl rand -base64 32` |
| `TX_SECRETS_KEY` | `openssl rand -base64 32`. Back it up **apart from the database**: it encrypts each person's integration tokens (D-151). |
| Database password | Any long random string, used in both `TX_DATABASE_URL` and `POSTGRES_PASSWORD` |

Environment variables show up in Portainer and `docker inspect`. To keep secrets out of
them, point the `*_FILE` form at a Docker secret instead: `TX_JWT_SECRET_FILE`,
`TX_SECRETS_KEY_FILE`, `TX_DATABASE_URL_FILE`, `TX_SMTP_PASSWORD_FILE`,
`TX_INBOX_IMAP_PASSWORD_FILE` and `TX_OIDC_CLIENT_SECRET_FILE`. A file that's set wins over
the plain setting, and an unreadable one stops the server from starting.

## 3. Deploy

1. Copy the example. Replace every `CHANGE_ME` and every example hostname.
2. Point the volumes at **local disk**, never NFS (Postgres corrupts on NFS).
   The app runs as an unprivileged user (uid and gid 10001). On its first start
   it hands its data folders (artifacts, documents, tile cache) to that user.
   The tile cache lives inside the artifacts folder by default
   (`TX_MAP_TILE_CACHE_DIR` is empty), so the one artifacts volume covers it.
   The documents folder is separate and off until you set `TX_DOCUMENTS_DIR`;
   the example stack leaves it unset. Mount a volume for it when you turn file
   capture on.
   Folders on a network share it can't change must already be writable by
   uid 10001. To keep the folders owned by your own account instead, run the
   container as you (`user: "1000:1000"` in the stack, with your uid and gid):
   it then skips the hand-over and still never runs as root, so files an older
   image made as root must be handed over by hand (`sudo chown -R 1000:1000 …`).
   If any data path isn't writable, the server refuses to start and lists them.
3. Deploy the stack. Migrations run at start-up.
   Run it as the image does, with **one server process** (don't add uvicorn's
   `--workers` or put several copies behind a balancer): Discover runs and
   archive builds are tracked by the process running them, and a second
   process would mark them failed.
4. Open the site and create the admin account at `/setup` straight away (see
   "Create the admin first" below).

## 4. Sign-in

- Sign-in is required by default (`TX_AUTH_REQUIRED`, D-203). Keep it on for any
  server others can reach; turning it off is only for a trusted single-user LAN, and
  the server logs a warning while it's off.
- **Create the admin first.** A new server gives the admin account to whoever opens
  `/setup` first. Finish setup before the hostname is reachable by anyone else, for
  example by deploying on the LAN host first or before adding the public route.
- Repeated wrong passwords are refused for 15 minutes, per address and per username
  (`TX_LOGIN_RATE_LIMIT`).
- **Single sign-on (optional):** any OIDC provider. Register
  `https://<your host>/oidc/callback` as the redirect URI. SSO can be forced on
  the public host (`TX_OIDC_FORCE_HOSTS`) while the LAN host stays password-only.
  An account that has signed in with SSO can't use its old Run·dere password any more,
  on any address. Keep a way in for when the provider is down: see
  [configuration](configuration.md#single-sign-on-oidc-eg-authentik).
- **Behind a proxy:** strip identity headers coming from outside (the example's
  `rundere-strip-ident` middleware). Nobody outside may assert who they are.
- **Exposure:** only the reverse proxy should reach the app (`expose:`, not
  `ports:`). That's what makes `TX_FORWARDED_ALLOW_IPS: "*"` safe.
- **`X-Forwarded-For`:** the limits on wrong passwords, invitation codes and link
  credentials count by address, and Run·dere takes the **last** address in this header. So
  the proxy next to it must add the address that connected to it, or replace the header with
  it, as Traefik, Caddy and nginx's `$proxy_add_x_forwarded_for` do. Passing on what the
  client sent lets anyone pretend to be any address. With a second proxy in front (a CDN or
  tunnel), have the inner one replace the header with the visitor's address it got from the
  outer one. Otherwise all visitors count as one address, and one of them can use up the
  limit for everyone.

### A second step at sign-in

Run·dere knows where people will be and when their homes are empty, so require a second
step on any server the internet can reach. It is a code from an authenticator app.

1. Set `TX_SECRETS_KEY` (the codes' keys are stored encrypted) and, if you can, email.
2. Sign in as an admin and set up your own under **Account › Second step at sign-in**. Save
   the ten recovery codes somewhere other than your phone.
3. Under **Users › Sign-in security**, turn on **Require a second step**. A new server's
   setup page offers this, ticked. `TX_MFA_REQUIRED=true` does it from outside the app.

**Do step 2 before you make accounts for other people.** An account made by an admin who has no
second step yet has to be confirmed by hand later, one by one, because somebody with only that
admin's password could have made it.

**Notices to a new address.** Mails about what others can see, such as an invitation to someone
on another server or somebody joining your household, aren't sent for 90 days to an address that
an admin typed, or that was changed by somebody signed in without a second step. The same things
are always listed under Account.

Turning it on signs out everyone who signed in without one, in browsers and apps, and
disconnects connected assistants. API tokens go too, unless you untick that. Each person
sets theirs up at their next sign-in, with a one-time link emailed to them, so that
knowing someone's password isn't enough to get there first. If no email reaches a person,
the Users page has a **Second-step setup link** to give them in person.

**Before you turn it on,** look through the list on that page:

- Setup links go to the addresses shown, and until someone has set theirs up, whoever can
  read their email can do it for them. Address changes from before 5.3 weren't recorded.
- Some accounts may need you: their address was changed, or their second step set up, with
  only a password. Ask the person, then choose **This is them**, or clear the second step and
  hand over a link.
- Every other admin is listed, and the accounts made in the last 30 days. Check that you know each one.
- Links to people on other servers that were made without a second step pause until their owner
  has one and says, under **Account › Who can reach your trips**, that they stay. Everyone is shown
  that page right after setting theirs up.
- Managers of a household that another manager made without a second step can't manage it until that
  person, or a manager who is sure, confirms them there or under **Settings › Household**. The same
  goes for people without a login brought into a household, and for logins a manager approved.
  So do accounts a manager created, opened with a sign-in link or released: nobody can sign in to those
  until that manager says they are right. Someone who joined on such an invitation sees no trips the household
  shares by itself until then. Only what happened in the last 30 days waits.
- Your own second step must show it's you: set it up with the link emailed to you. Without
  email, run `python -m app.cli mfa-confirm <your username>` on the server first.
- Accounts an admin created before having a second step also wait for **This is them**.
- On a server that can't send email, ask everyone whose password an admin chose to change it
  under Account first. Otherwise only the command line can give them a setup link, because
  an admin who knows a password could use the link to sign in as them.

**Upgrading to 5.3 without email (SMTP).** Nothing changes until you require a second step.
After that, someone whose account was made before 5.3 may be unable to set theirs up from the
Users page, because an admin may know their password. They can change it under Account before
you turn it on. Otherwise use the command line on the server (in Docker, put
`docker compose exec <service>` in front):

| Command | What it does |
|---|---|
| `python -m app.cli mfa-link <username>` | Prints a one-time link to set up a second step. Give it to the person; it works with their password |
| `python -m app.cli set-password <username>` | Sets a new first password. They choose their own at the next sign-in |
| `python -m app.cli mfa-confirm <username>` | Says that the account's address and second step are theirs. It prints the address: check it |
| `python -m app.cli mfa-clear <username>` | Removes a lost or doubtful second step, signs them out and prints a new link |
| `python -m app.cli household-manager <username>` | Makes someone a manager of their household when nobody can manage it. Its people who wait are opened too. For accounts that wait, they answer under Account. For someone in no household, add `--with <a member's username>`. Ask the family first |
| `python -m app.cli household-manager --unclaimed` | Lists people without a login, such as a child, whom nobody looks after since an account was deleted |
| `python -m app.cli household-manager <username> --person <number>` | Gives one of them, by the number in that list, to an account |
| `python -m app.cli open-account <username>` | Opens an account a household's manager made, when nobody can sign in and the manager can't help or said it isn't theirs. Removes its password, second step, email and connections and prints a one-time link for its person. Check who that is first |
| `python -m app.cli set-email <username> <email>` | Puts an address back |

**Wrong codes:** after ten, a browser waits, longer each time. After 60 in 30 days (40 from
browsers the person has used before), codes from there are refused until the 30 days end, and
the person and all admins are emailed. Someone has that password, so change it: doing that
with a code ends the pause. Resetting it with an emailed link does too, for new browsers and at most
twice in 30 days. A recovery code always works.

### Accounts that households manage

A household's manager can create accounts for people such as their children, and look after those:
a new sign-in link, off and on, a lost second step, deleting, and viewing the trips the account owns.
They have no say over any other account, and it gives them no admin rights.

- **It is off until you turn it on** under **Users › Household accounts**. Anyone with an account can
  start a household, so turning it on lets everyone here add up to 10 people, also where sign-up is
  closed. An admin who manages a household can always do it.
- **It works only where Run·dere's own passwords do.** On an address in `TX_OIDC_FORCE_HOSTS`, and on
  a server with `TX_AUTH_PROXY_HEADER_TRUST`, no account and no sign-in link can be made, by an admin
  either. Accounts that sign in with your provider get no link: the provider resets those.
- **Someone at your provider with the same username** as an account a manager made can't sign in with SSO
  until its person has connected it under Account, or an admin has pressed **Allow single sign-on** on
  the Users page. Check first whose account it is. They can only connect it themself on an address that
  offers both the password and SSO; if yours don't, that button is the way.
- **"Nobody can sign in to this account"** on the Users page means that only a manager's password made it,
  opened it or released it. The manager is asked under Account. If they can't help, find out whose account it
  is and press **Open again**: you get a one-time link to give to that person. Don't open it yourself.
- **You see that an account is managed,** and not by whom. Releasing it, or making it an admin, ends
  that for good. An account you deactivate can't be turned on by a manager.
- **A lost phone or password** of a managed account is the manager's to help with. A sign-in link
  also sets up a new second step where one is required, so no email is needed.
- **Whether a child may have an account,** and from what age, is for you to decide where you live.

**Creating an account for someone:** they choose their own password at their first sign-in.

**Single sign-on:** if your provider asks everyone for a second step but doesn't say so in
its token, set `TX_OIDC_MFA_TRUSTED=true`. Otherwise Run·dere asks for its own code as well.

**A lost phone:**

- Use a recovery code instead of the app's code, then set up the new phone under Account.
- No recovery codes left: an admin uses **Clear second step** on the Users page. The person
  is signed out, and sets it up again with their password and an emailed link.
- The only admin: on the server, run `python -m app.cli mfa-clear <username>`. It prints a
  setup link where one is needed; you still need your password.
- For someone no email reaches: `python -m app.cli mfa-link <username>` prints a setup link.
- If you're told an admin has to confirm it's you, and you are the only admin:
  `python -m app.cli mfa-confirm <username>`.

## 5. Optional services

Everything works without them (D-146). Each is a setting in the example:

- **Email** (password resets, alerts): `TX_SMTP_*`.
- **Email-forward capture:** a mailbox read over IMAP. See [email-forward.md](email-forward.md).
- **File capture and attachment scanning:** a `clamav-rest` container (`TX_CLAMAV_URL`).
- **AI** (Ollama or any OpenAI-compatible API; off by default, SPEC-12), **geocoding** (Photon), **search** (SearXNG), **road routing** (Valhalla, openrouteservice or OSRM).
- **Sharing trips with other Run·dere servers:** off by default (`TX_LINKS_HOST`, SPEC-14). The other server must be able to reach this one over https. If a proxy asks for a login first, let `/join`, `/link/v1/` and `/.well-known/rundere` through without one, with `/brand/` and `/review/static/` for the page's styles and script. The limits on guessing go by the address your proxy reports: see `X-Forwarded-For` under [Sign-in](#4-sign-in). Run·dere doesn't limit how many requests arrive, so if you want protection from a flood, set a request limit for `/link/` in the proxy (SPEC-14 §5.2).
- **Joining trips on other Run·dere servers:** off by default (`TX_LINKS_JOIN`, SPEC-14), and needs a `TX_SECRETS_KEY`. This server connects out over https, so it needs no open port. To join from a server on your home network, add its host (or host:port) to `TX_INTEGRATION_ALLOWED_HOSTS`. That lets everyone here reach that host, over http too, so list only servers you run.
- **Your own certificate authority:** Run·dere trusts the public ones. If a server it connects to over https (a linked trip's, or one of the services above) has a certificate from your own, mount your CA's certificate (PEM) read-only and set `SSL_CERT_FILE` to its path in the container. The public ones stay trusted.
- **AirTrail / AdventureLog:** optional per-person connections, under Settings → Connections.

## 6. Backups

Back up these, and test a restore:

1. **The database** (`pg_dump`, or the volume while the database is stopped).
2. **The artifacts folder:** the original of every capture (D-15).
3. **The documents folder** (`TX_DOCUMENTS_DIR`), if you turned on file capture:
   uploaded PDFs, .ics and .eml files are stored there, not in the database.
4. **`TX_SECRETS_KEY`,** kept apart from the database backup.

**Leave the export folder out.** Account → Export my data writes each person's
archive to `TX_EXPORT_DIR` (by default `exports/` inside the artifacts folder,
so exclude that subfolder from the artifacts backup). An archive is one
person's whole record in a single zip with no password. Run·dere deletes it
after 7 days; a backup that copied it would keep it for as long as the backup
lives. Nothing is lost by skipping it: a person can build a new one at any
time. The folder is readable by the server's user only; don't serve it from a
web server or share it.

**After a restore, look at who your trips are shared with.** Sharing goes back to what it
was when the backup was made. A share, or a link to another server, that was removed since
then works again. Each trip's owner should check its Sharing tab. If you share trips with
other servers, restore with `TX_LINKS_HOST` off, have people check, and then turn it on:
links can be removed while it is off.

**Running a copy beside the real server?** A restored backup keeps the server's id
(shown at `/.well-known/rundere`), as it should. If you fill a second server, such as a
test server, from the first one's database, give the second its own id so other servers
can tell them apart. Run this in the second server's container after each copy:
`python -m app.cli server-id --new`.

## 7. Upgrades

1. Read the release notes for migrations and new settings.
2. Back up.
3. Bump the image tag and redeploy. Migrations run at start-up.

Pin a version tag rather than `latest`, so that you choose when to upgrade.

**Going back to an older version** takes its image tag **and** the backup from before the
upgrade. An older version can't read a database that a newer one has migrated: it stops at
start-up with "Can't locate revision". So what was added since the backup is lost. Restore the
database, the artifacts folder and the documents folder together.

**Upgrading to 5.0:** AI is now off unless you turn it on. To keep reading
booking emails and running Discover's research with your LLM, set
`TX_AI_ENABLED=true`, `TX_AI_URL` (for Ollama, `http://ollama:11434`) and
`TX_AI_MODEL_CHAT` (for example `qwen3:14b`), and `TX_AI_PROVIDER=openai` if the
server is OpenAI-compatible. A `TX_OLLAMA_URL` you set explicitly in 4.x is still
read in 5.0, with a warning, but only when it is set: the 4.13 example compose
left it commented out and relied on the built-in default, and a built-in default
is not read. If that was your setup, `TX_AI_ENABLED=true` alone leaves AI off
(Settings → AI says "TX_AI_URL is empty"). Set `TX_AI_URL` and `TX_AI_MODEL_CHAT`
to fix it. `TX_OLLAMA_URL` is removed in 5.1.
See [SPEC-12](../SPEC-12-ai-providers.md).

## 8. A demo server

To run a read-only showcase like demo.rundere.app, see [demo-server.md](demo-server.md).

## 9. Deleting an account

**A person** deletes their own account under Account → Delete my account. They
confirm who they are (their password, or signing in again with single sign-on)
and type their username. The account is locked at once and deleted, with its
data, 7 days later; the 7 days are fixed. Until then, signing in on the web
shows the date, a "Cancel deletion" button and the export. The apps, API
tokens, connected apps, capture keys and the forwarding address stop working
at once, and cancelling doesn't bring them back. For each trip they own that
other accounts are on, they choose who it passes to, or that it is deleted;
those people are emailed.

**An admin** deletes another account from Users → Delete account…, by typing
its username. It takes the same path: locked at once, deleted after 7 days,
the person emailed. The person can't cancel an admin's deletion; an admin can.
The admin sees counts of trips, never their names, and shared trips pass to
someone else on them. The last active admin can't be deleted: make someone
else an admin first.

**From a shell**, which is also the way out for an account whose owner can't
sign in:

```bash
python -m app.cli delete-account <username>            # lock now, delete in 7 days
python -m app.cli delete-account <username> --dry-run  # counts per table, changes nothing
python -m app.cli delete-account <username> --now      # skip the 7 days
python -m app.cli delete-account <username> --cancel   # clear a pending deletion
```

**The deletion itself** runs in the daily retention job. It removes the
person's rows, their folders under `TX_DOCUMENTS_DIR` and `TX_EXPORT_DIR`, and
moves their forwarded emails in `Rundere/Captured` to the mailbox's Trash.
Their name stays on other people's trips as a guest with no account, and
expenses they entered on trips that go on stay, with no link to them.

**Out of reach.** Emails about a deletion are sent only when SMTP is set up;
without it the 7 days are the person's only protection against a stolen
password. A deletion doesn't touch your database backups (until they rotate),
server logs (which can hold a username or an id in a request path), mail
already in the mailbox's Trash, or anything in the person's own AirTrail or
AdventureLog. It never touches the single sign-on provider either: someone who
signs in through it afterwards gets a new, empty account, so remove them there
too if they shouldn't come back. A demo server, and a server with sign-in off,
have no account deletion.
