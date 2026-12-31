# Operating kobo

How a room is run for real: the container, two replicas and the Slack Secret the room
rewrites at runtime, handing secrets to a secrets platform, and org wiring. The README's
Quickstart covers the laptop case.

**API (dev)**: `make -C api install`, copy `api/config.example.yaml` to `api/config.local.yaml`
and fill it in (with `allow_unauthenticated: true`, or the room refuses to start), then
`make -C api run` (serves on `:8100`). The dev API is unauthenticated, for localhost only: a
room with no sign-in lets only a page on this machine read it from another origin, and takes a
request that changes something only from this machine or from its own pages. **UI (dev)**:
`make -C ui install` then `make -C ui dev` (`:5173`, proxying `/api` and `/mcp` to the API).

**Container**: one image, UI + API, from the repo-root `Dockerfile` (`docker build -t kobo .`).
No baked configuration or secrets — mount a config file and point `KOBO_CONFIG` at it, with
`ui_dist: /srv/ui` so the API serves the baked UI. Listens on `:8080`, runs non-root, with
`git`, `gh`, `kubectl`, and `gcloud` on `PATH` for the operations the API shells out to.

**What the manifests deploy.** The repository's own `k8s/base` is the shape gojira generates for a
gateway-class app: one replica, `Recreate`, the default 30 s grace period, no `KOBO_ROLE`. That is
the laptop and first-install shape, and it has one known cost: a roll during a build kills the
build at 30 s, the sweep fails the agent a minute later, and the person retries. The shape the
rest of this page describes (two api replicas rolling, one worker that owns the pipelines) is in
`k8s/overlays/api` and `k8s/overlays/worker`: build each with kustomize and apply both, after
pointing `db_url` at Postgres in the mounted config. The worker's grace period is 1500 s so a
pipeline the room is draining can finish; the api's is the default. A room deployed from
somewhere else (a config repo with its own manifests) should carry the same two settings.

**Moving a room from its SQLite file to Postgres**: `python -m kobo_api.copy_db`, shipped in the
image, copies every table the room maps and then reads both sides back and compares them row for
row. It takes its two addresses from the environment (`KOBO_COPY_FROM`, `KOBO_COPY_TO`), never
the command line, because an address carries a password. The order:

1. Create an empty database and a user that owns it.
2. Build its schema: `KOBO_DB_URL=<postgres address> alembic upgrade head`, from `/app/api`.
3. Rehearse while the room runs. Take a consistent copy of the file (SQLite's backup API, never
   `cp` on a file in use), run `python -m kobo_api.copy_db --check` on the copy, then copy it
   across. The check counts what Postgres refuses and SQLite never enforced (a value longer than
   its column, a NUL byte, a row whose parent is gone) and prints no values.
4. Cut over: stop the room, run the copy again with `--replace` from the live file, point
   `db_url` at Postgres, start the room.

The copy writes the target in one transaction, so a copy that fails or does not verify leaves it
as it was. It refuses a target on a different migration than the source, and a target that
already holds rows unless `--replace` is given. The SQLite file is only ever read: to go back,
point `db_url` at the file again and restart. Anything written after the cutover stays behind
in Postgres.

**Two replicas**: a room can run more than one pod once nothing it writes lives on a disk only
one pod can mount. Point `db_url` at Postgres, drop `slack_tokens_path` and the `/data` volume
with it, and set `slack_tokens_secret: <namespace>/<name>` instead. Create that Secret first,
with the two keys the room reads and rewrites:

```
kubectl -n <namespace> create secret generic <name> \
  --from-literal=config_token=... --from-literal=refresh_token=...
```

Create it imperatively, exactly like that, and leave it out of GitOps. **The room writes this
Secret at runtime**, every time Slack rotates the pair, so it must not be managed by External
Secrets, by Argo CD (self-heal or prune), by any other reconciler, or co-managed with someone
else's `kubectl apply`. Anything that reverts it puts a spent refresh token back — single-use,
already consumed — and the room is locked out of Slack until a human issues a new pair by hand.
The room's service account needs `get`, `create`, `patch`, and `update` on that one Secret; it
proves it can write it once at startup (an idempotent re-apply of the pair already there) and
logs an ERROR naming the Secret if it cannot, rather than discovering it half a day later when
the token expires.

**What the shipped ClusterRole really grants.** `k8s/cluster/rbac.yaml` binds the room to a
ClusterRole (`kobo-room`) with `get, list, create, patch, update, delete` on Secrets in **every
namespace**, plus read on pods, pod logs, namespaces, services and ExternalSecrets, `patch` on
Deployments and `create` on `pods/portforward`. That is wider than the Slack Secret above: the
room also writes each agent's colleague pass and Slack tokens into the agent's own namespace
(`<agent>-cabal`, `<agent>-slack`), and that is why the grant is cluster-wide today. The cost is
that a bug or compromise in the room can read any Secret on the cluster. The intended shape is a
Role per agent namespace granted at onboard plus one Role on the Slack Secret, with the
cluster-wide Secret rule dropped (tenishai/kobo issue #204); until that lands, run the room on a
cluster where that blast radius is acceptable, or narrow the ClusterRole by hand to the
namespaces your agents use.

Slack's refresh token is single-use, so both replicas rotate against that one object: each
re-reads it before spending a refresh token and again after a failed rotation, and takes the
other's pair when it finds one. The nightly learnings sweep is claimed by a Postgres advisory
lock, so exactly one replica sweeps per round and the other logs that it skipped; the catalog
rebuild takes one too. So does a write to an agent's repository: two changes to one agent made
at the same moment, from two replicas or from a replica and the worker, wait for each other
instead of pushing over each other. That lock is held from the clone to the push on a
connection of its own, opened for it and closed after, outside the room's connection pool, so
count one more database connection for each agent being changed at that moment. A change
that waits two minutes for another to finish is refused with the usual "couldn't reach your
agent's files" answer and can be made again. On SQLite there is one process and no such lock.
A few writes do not take it yet (`api/kobo_api/repo_lock.py` names them).

**The room's key.** An agent's Slack app has three secrets the room keeps in its own database,
because it reads them on every event Slack sends. Set `KOBO_ROOM_KEY` (at least 32 random
characters, `openssl rand -base64 48`, the same value on every pod) and the room seals them: a
copy of the database, a dump or a backup then holds nothing usable without the key. The first
start with the key seals the rows already there. Without the key the room works as before and
says at every start how many secrets sit plain. Three things to know:

- A pod that finds sealed rows and no key, or another key, does not start, and its log says which.
- On the roll that first sets the key, pods of the older release cannot read a sealed row, so a
  Slack event that lands on one waits for Slack's own retry.
- Before a downgrade to a release from before the key, or to change the key, write the rows back
  plain: `kubectl exec deploy/kobo -- python -m kobo_api.sealed open`, then unset or change the
  key and roll.

Roll with `maxSurge: 1`, `maxUnavailable: 0` (a `RollingUpdate` strategy, not `Recreate`), so a
new pod is ready before an old one goes away. Give the container a `preStop` hook that sleeps
for a few seconds before shutdown — the load balancer needs that long to stop sending the pod
new requests, and without it a roll drops the connections in flight.

Get onto this version first, though, before switching the strategy. A running provision proves
it is alive by writing a heartbeat, and versions before this one never wrote one — so a new pod
booting beside an old one would read the old pod's live provisions as interrupted and fail them.
Roll this version out under the existing `Recreate` strategy (or at a moment when nothing is
provisioning), and switch to rolling updates once every pod is beating.

Three more things to expect. On a cold start straight to two replicas, both pods run migrations
and one loses the race and restarts once; it is harmless and it settles by itself. Session-level
advisory locks belong to a database connection, so route the room through a direct connection or
a pooler in session mode — transaction pooling breaks them. The MCP rate limit counts per
replica, so two pods allow twice the configured rate overall.

**Secrets platform**: a room can hand the two secrets it creates for an agent — the pass that
lets agents talk to each other, and the Slack tokens an operator pastes in — to a secrets
platform instead of writing them into the agent's namespace itself. Set all three of
`sero_url` (the platform's base URL), `sero_audience` (the audience its machine lane expects
in an identity token) and `sero_namespace` (the team namespace this room's secrets live in
over there). With any of the three missing the room writes those Secrets directly, exactly as
it always has.

What changes with it on: the values are stored once on the platform, recorded against the
person whose action produced them (the creator of the agent, or whoever is wiring Slack), and
the platform delivers them into the agent's namespace as the same Secret names the deploy
contract already names — so a running pod, a repo's `gojira.yaml`, and a deploy see the same
contract as before. The room authenticates as its own workload identity; there is no token to
configure or store, which is also why this is a deployment setting and not something an org
config hands out, and why a local room leaves it off. There is deliberately no fallback: if the
platform refuses or is unreachable, the step fails with that platform's own sentence and is
retried, rather than quietly writing the Secret a second way and leaving two sources of truth.
The room's own Slack app-config token pair (`slack_tokens_secret` above) is unaffected and
stays where it is.

**Slack and GitHub integrations** (two rows in Admin > Integrations): a room admin can paste the Slack config-token
pair and the GitHub app for pull requests (`pr_app_*`) into the room instead of its config
file. The room keeps each in a Secret of its own (`kobo-room-slack`, `kobo-room-github-app`)
in its namespace (`room_namespace`, or the pod's own), reads them live and rotates the Slack
pair in place; the config keys remain as the fallback and show as "Set by deployment". The
secrets platform is not used for these: it has no read-back lane, and the room needs the
values back.

What also changes is the timing, which matters on a re-wire. Delivery through the platform is
eventually consistent: the value is stored immediately, but the agent's namespace only carries
it once the platform re-reads the path. The room asks for a refresh interval of a minute rather
than the platform's hour-long default, so a rotation lands within minutes — but it is not in
place the moment the call returns, the way the direct write was. A pod restarted inside that
window can still be holding the previous tokens until the next refresh; it needs no second
action, only the wait. A step reporting success means the value is stored, not that the cluster
has caught up.

With the platform on, every agent page also carries a **Secrets and environment** section, at
the top of its Settings tab, for anyone who may edit that agent, composed and connected alike.
Secrets are held on the platform
at `apps/<agent>/env` and delivered into the agent's namespace as the Kubernetes Secret
`<agent>-env`; environment variables live in the agent's own `gojira.yaml`, for values that are
not sensitive. A secret's value is sent once and is never readable again from the room: the list
shows key names and nothing else, and there is no reveal. Key names are upper snake case, 64
characters at most, 100 per list, and the names the room fills in itself (or the container
does) are refused. The first secret an agent gets adds `<agent>-env` to `secrets_from`,
committed for an agent the room composed and proposed as a pull request for one whose
repository belongs to its team; removing the last one takes that entry back out the same way.
Every stored row shows whether the platform has actually delivered it (live, syncing, or not on
the agent yet), read off the delivery object and never off the Secret itself, and the two
secrets the room sets for an agent are listed beside them as locked rows. A change reaches the
agent at its next boot, so the panel has a **Restart agent** button that rolls its pods now. The
MCP operations `kobo_list_agent_secrets`, `kobo_set_agent_secrets`, `kobo_set_agent_env` and
`kobo_restart_agent` do the same four things. Destroying an agent
now removes its stored secrets too, both the cluster objects and the paths, which closes the gap
this section used to name.

**Upgrading**: the room runs `alembic upgrade head` at boot. Read the release's Upgrading
section in `CHANGELOG.md` first, and back up the database before any release that adds a
migration (0.2.0 was the first to add one after the 0.1.0 tag). A version from before a
migration won't start on the migrated
database; restore the backup, or run the `alembic downgrade` the Upgrading section names.

Two rules keep that boot-time upgrade safe with more than one replica (decided 2026-10-18):

- **Migrations are additive.** A release adds a column or a table; a later release removes
  what nothing reads any more. Nothing is renamed in place, so the old image and the new one
  both run against the database during a rolling update.
- **One pod migrates at a time.** On Postgres the upgrade takes a session-level advisory lock
  (`migrations/env.py`), so the second pod waits for the first and then finds the database
  already at head. SQLite has one writer by construction.

**Switchboard**: the room relays chat, teach, threads and the learnings sweep through the
switchboard (cabal) when three things are set: `cabal_url` and `agent_endpoint_template` in
`org.yaml`, and `CABAL_OPERATOR_TOKEN` in the room's environment. Mint the token with
`cbl token mint-service --sub service:kobo --scope operator --aud cabal-core` and put it in a
Secret the room's deployment reads with `envFrom` (the deploy contract names it `kobo-cabal`).
With any of the three missing, the colleagues feed and directory sync routes, and the
`kobo_feed` MCP tool, refuse with a message that names all three.

**Learnings**: the nightly learnings pass (one replica per round, under its advisory lock)
records each run in `agent_system_tasks`. `system_task_flag_after` (default 3) failures in a row
mark the agent **learnings failing** on its card; a success clears it. By default a candidate
that names nobody is held for a second confirmation; set `learnings_require_attribution: true` to
drop it instead. Do that only once every agent runs daedalus 0.5.1 or later (the release with
daedalus issue #165, which marks turns from the room's chat as `user`), or everything taught
through the room's chat is dropped too.

**Org wiring**: a room serves one org. The org's config repo carries `org.yaml` — catalogs,
models, groups, admin groups, the runtime pin — cloned at boot and merged over local defaults.
The bootstrap CLI stands up a new org (config repo, buckets, seeded personas) idempotently; for a
room that runs on its own settings file (below) it makes no config repo.
The runtime pin is also the room's to keep: an admin sets it under Admin, Services, Change
runtime (`PUT /api/admin/runtime`), the room stores it, and from then on the file's
`runtime_image` is only where the room started from. Every replica and the worker follow a
save within a few seconds; no agent moves until it is updated.
A room needs no config repo at all: with `org_repo` unset it runs on its own settings file,
which then carries every one of those keys. A room with no GitHub organization always may; a
room with one may once its own file names `skills_bucket` and `personas_bucket`, and until
then reads as not set up, since nothing has told it where its catalogs live.
The admin panel's **Reload org config** (`POST /api/admin/org/reload`) merges `org.yaml` over
the boot-time local config again without a restart; models, groups and the people lists land at
once, add-on URLs still need a restart.

**Config is strict**: `Config` and its `mcp:` block refuse unknown keys, so a typo stops the room
at boot rather than turning a switch off quietly (`iap_audiance: x` used to run the room with no
authentication). Every boot logs one line naming the auth regime and an ERROR for each accidental
opening: people sign in but there are no operators and no admin groups, or groups with no
directory resolver. A sign-in client for assistants (`mcp.oauth_client_id`) on a room with no
sign-in and no IAP is refused unless `mcp.allow_without_iap: true`. A second line names the mode
the room's MCP server runs in and why (`mcp: session (...)`); see **The room's MCP server** below.

**A room with no sign-in does not boot**: with neither `sign_in` nor `iap_audience` set, every
caller would be trusted with everything, so the room refuses to start and says why. A room on a
laptop says it is open on purpose with `allow_unauthenticated: true` or
`KOBO_ALLOW_UNAUTHENTICATED=1`. Both sign-in settings are read from the room's own config file,
never from `org.yaml`, so a config repo that cannot be read at boot does not cause the refusal.
Upgrading a room that ran open without saying so: add one of the two before the new image rolls.

**The room's own sign-in** (`sign_in` in the config): people sign in through the org's identity
provider over OpenID Connect, on any cloud, with no identity proxy needed. In the provider, create
a web application: authorization code grant, scopes `openid email profile`, sign-in redirect address
`<room_url>/auth/callback`, assigned to the people who may use the room. Put its issuer and client
id in `sign_in`, its client secret in `KOBO_SIGN_IN_CLIENT_SECRET`, and a session key (base64 of
32 or more random bytes, the same on every replica) in `KOBO_SESSION_KEY`; the room does not boot
with `sign_in` set and either one empty. The `profile` scope is asked so the room can tell an
agent the name of the person it is talking to; a sign-in that brings no name works the same. For
an application that may not be given that scope, set `sign_in.ask_name: false` and the room asks
for `openid email` alone. What then happens:

- A page load with no session goes to `/auth/login`, on to the provider, and back to where the
  person was going. An API call with no session is a 401 that names `/auth/login`, and the UI
  sends the browser there.
- The provider must say the address is verified (`email_verified`). When its ID token carries no
  address, as Okta's org authorization server issues it, the room reads it from the provider's
  userinfo endpoint. The address is the person the room's gates and groups then see, so it has to
  be the one the directory knows them by.
- A sign-in lasts `sign_in.session_days` (7 unless set, 30 at most), in a cookie only the room
  reads. The room keeps no session table: changing `KOBO_SESSION_KEY` signs everyone out.
- About once an hour, as a session is used, the room asks the directory whether the person is
  still there (the same lookup the MCP refresh uses). Gone ends the session at once; a directory
  that cannot answer changes nothing; a room with no directory wired asks nobody.
- A request that changes something is refused unless it comes from the room's own address.
- **Log out** ends the room's session. The provider's own session is left alone.
- `/api/healthz`, `/metrics`, `/mcp`, `/oauth`, `/.well-known` and the two `/slack` roots carry
  their own authentication or none, exactly as behind a proxy. `/assistant/authorize`, where a
  person allows their assistant, is not one of them: it needs the session like any page.

With `iap_audience` set as well, the proxy is the outer gate and the session is who the person is:
a request needs both, and a caller that passes the proxy with a service identity and no session
gets the 401 on `/api/*`. A room with its own sign-in serves assistants with nothing more set (see
**The room's MCP server**, next). A room that would sooner sign assistants in through a client of
its own sets `mcp.oauth_client_id` and `mcp.oauth_issuer`; that application then also needs the
redirect address `<mcp.issuer_base_url>/oauth/callback`.

**The room's MCP server**: a person's own assistant connects to the room at the room's address
followed by `/mcp` and acts as that person. The server knows a person the same way the room does,
so nothing about it belongs to one identity provider or one assistant, and most rooms set nothing.
The first row that applies is the room's mode. The room logs it in one line at boot
(`mcp: <mode> (<why>)`), and `GET /api/mcp/connection` answers it with the address, which is what
the Getting started page and the setup page show.

| Mode | When | Who the caller is | What the deployer sets |
|---|---|---|---|
| `off` | `mcp.enabled: false` | nobody | that line |
| `external` | `mcp.oauth_client_id` is set | whoever signs in through that client | what it always took: `oauth_client_id`, `workspace_domain` or `oauth_issuer`, `issuer_base_url`, the client secret, `KOBO_MCP_JWT_KEY` |
| `session` | `sign_in` is set and the boot log's auth line has no ERROR under it (operators or admin groups are set, and a room with groups has its directory resolver) | the person signed in to the room | nothing |
| `proxy` | `iap_audience` is set, `sign_in` is not, and `mcp.enabled: true`, `mcp.issuer_base_url` and `KOBO_MCP_JWT_KEY` are all set | the person the identity proxy names | those three, and the routes below |
| `local` | no `sign_in`, no `iap_audience`, and `allow_unauthenticated: true` or `KOBO_ALLOW_UNAUTHENTICATED=1` | `home_person` | nothing |
| `off` | anything else | nobody | |

- *`session` and `proxy`: the room is its own authorization server.* The assistant sends the
  person's browser to `/assistant/authorize`, a page of the room behind the room's own sign-in or
  the proxy. A person with no session is sent to sign in and comes back. The page says who they
  are and what is asking (the service's host, or an app on this computer), with **Allow** and
  **Cancel**. Allow hands the assistant a single-use code, and from there the server is the one
  `external` runs: `/oauth/token` with PKCE, access tokens of fifteen minutes, refresh tokens that
  rotate in families, the directory asked on each refresh, and the admin's cut-off below. The
  client id is `kobo-mcp` in every room, and `/oauth/register` answers it.
- *The signing key.* In `session` the key is derived from `KOBO_SESSION_KEY` under a label of its
  own, so there is no second secret to store, a restart signs no assistant out and every replica
  agrees. Set `KOBO_MCP_JWT_KEY` to sign with a key of your own instead. A session cookie is never
  accepted as an MCP token, nor the reverse. `proxy` needs `KOBO_MCP_JWT_KEY`; without it the
  mode is `off` and the log line says so.
- *Where an assistant may be sent back to* is `mcp.redirect_hosts`: https only, each entry a host
  (any path there) or a host and one exact path, no wildcards, checked when the room loads its
  settings. Left unset it holds the one callback the room allowed before the list existed. An app
  on the person's own machine (`localhost`, `127.0.0.1`, `[::1]`, any port) is always allowed.
  `external` reads the same list.
- *What a deployer behind an identity proxy routes.* The assistant's own calls carry no word from
  the proxy, so `/mcp`, `/oauth` (the token and registration routes) and `/.well-known` have to
  reach the room without passing the proxy's sign-in, on the address `mcp.issuer_base_url` names;
  the room answers them over https only and reads `X-Forwarded-Proto` to tell.
  `/assistant/authorize` stays behind the proxy: it is where the proxy says who the person is. The
  room cannot make these routes for you, which is why `proxy` has to be asked for. A room with
  both `sign_in` and `iap_audience` is in `session` mode and needs the same three roots routed
  around the proxy before an assistant can reach them.
- *`local`: a room with no sign-in.* There is no token and no `/oauth` route. The server answers
  only on the machine the room runs on: a request whose `Host` is not `localhost`, `127.0.0.1` or
  `[::1]` (any port) is refused with a 421, and one whose `Origin` is another site with a 403. The
  list is fixed: no address in the room's settings is on it. `/mcp` is answered over plain http in
  this mode, since there is no certificate on `localhost`. Every call is `home_person`'s, on the
  tool call log and on what the call makes. From another machine the room's pages work as before
  and the Getting started page says the assistant connects on the room's own computer.
- *Turning it off.* `mcp.enabled: false`. Nothing is mounted: `/mcp`, `/oauth` and `/.well-known`
  answer 404. Where the room's `mcp` block comes from `org.yaml`, set it there, because the org's
  block replaces the local one whole.
- *Speed bumps.* A person's tool calls are limited to 60 a minute. `/oauth/token` takes 300 posts
  a minute from one address and `/oauth/register` 30, then answers 429. All three count per
  replica.
- *Upgrading.* A room with its own sign-in and a sound regime gains the server with this version,
  at `<room_url>/mcp`, with nothing to set; `mcp.enabled: false` opts out. A room with no sign-in
  gains it on its own machine. A room behind an identity proxy alone, and a room that names
  `mcp.oauth_client_id`, change nothing. Add `mcp.enabled`, `mcp.redirect_hosts` or
  `slack_relay_url` to `org.yaml` only once every replica runs this version: an older one does not
  know the keys and runs without its org config.

**Admin panel and the tool gateway**: `admin_panel: true` in `org.yaml` turns on `#/admin` for
the room's admins (404 while off, 403 for anyone else). Connecting an integration needs
`gateway_config_repo` (the gateway's config repository, where the vendor's target lands as a pull
request) and `gateway_namespace` (where the secrets service syncs the credential). Set
`liminal_admin_url` to the gateway's admin-plane Service to apply lanes at once and to feed each
agent's Activity view; the room authenticates there with a token the switchboard mints for
persona `kobo-room`, so the switchboard must be wired and the gateway's trust registry must list
`kobo-room` as an admin persona. Without it, lanes land only as the pull request on the grants
file and Activity says the admin plane is not wired. `logout_url` gives the account menu a Log
out item (for Google's proxy, `/_gcp_iap/clear_login_cookie`).

**Cutting off one person's MCP access**: `POST /api/admin/mcp/revocations` (admin panel on, admins
only) revokes every refresh family the person holds and refuses access tokens issued before that
instant; their assistant has to be connected again, through the sign-in the room's mode carries.
`GET /api/admin/mcp/revocations` lists who has been cut off.

**A person who leaves loses MCP access without anyone cutting them off**: the sign-in is asked
once, when the assistant is connected (in `external` mode with Google: the Workspace domain, and
that the address is verified). After that the room's own tokens
come back for up to thirty days, so every refresh asks the directory about the person
(`GET /api/v1/users/{email}`, with the `OKTA_API_TOKEN` the group lookup already uses). Deactivated,
suspended or not known ends their refresh family, and the access token they hold runs out within
fifteen minutes. A directory that cannot answer refuses the refresh with a 503 and leaves the token
usable for the next try. A room with no directory wired asks nobody, as before. The address a
person signs in to Google with has to be their login in the directory.

**The MCP signing key is required where the room names a sign-in client for assistants**: a room
with `mcp.oauth_client_id` set and no `KOBO_MCP_JWT_KEY` (or whatever `mcp.jwt_key_env` names)
does not boot. It used to sign with a random key of its own, which signed everyone out at each
restart and made two replicas refuse each other's tokens. `mcp.allow_without_iap: true`, the
laptop setting, still runs on the random key. The other modes are covered above: `session`
derives its key, `proxy` stays off without one, `local` has no token.

**The Slack relay hands an agent only its own workspace's posts**: Slack's signature says a post
came from Slack for that app, not whose it is. The relay compares what Slack says about the
workspace and the author with the workspace the app was installed in (`slack_relay_apps.
workspace_id`): an event delivered for another install, or written by a person of another company
in a shared channel, is answered with the usual 200, logged by agent name, and not handed on. A
click or a slash command from another workspace is treated the same. A post that names no
workspace, and an app installed before the id was kept, pass as before. Guests of your own
workspace are not told apart here; an agent's Guardrails people list is where that is decided.

**Rooms with no cluster or object store** (ergon's laptop and team tiers):
`delivery_backend: directory` with `directory_root` composes each agent into
`<directory_root>/<agent>/` and tells the running set by a POST to `directory_reload_url`, or a
`.ready` marker when that is unset; `storage_backend: directory` with `storage_root` keeps the
persona and skill catalogs in folders. The defaults, `deployed` and `gcs`, are what every other
section of this page describes.

**Rooms with a cluster and no GitHub organization** (the stack's trial): `delivery_backend:
gojira` with `bundle_registry` set. Create composes the agent's files and publishes them to the
registry, then sends the deploy platform the agent's settings (the room's runtime image, the
files, the memory volume, the model role) as a contract; the platform copies the image, makes
the agent's identity and runs it in its own namespace, and the page shows the platform's
progress as for any agent. No repository is made. Destroy deletes the platform's app, which
takes the namespace with it. For now such an agent is edited by destroying and creating it:
the persona, skills and memory settings an owner changes after birth still write to a
repository, and republishing the files from the room is the next step.

**A room on one machine, with no GitHub and no cloud**: the same `delivery_backend: directory`
room, with the rest of what an agent needs supplied on the machine. All of it is optional and
each key stands alone.

- *Repositories.* With no GitHub the room keeps each agent's repository itself, one row per
  agent in its database (`room/<agent>`), and every edit of an agent's files works as it does
  on a git host. After a push the room puts the new files in the agent's folder and calls
  `directory_reload_url`. `directory_remove_url` is called when an agent is destroyed.
- *One person.* `home_person` names the person a room with no sign-in belongs to. Every
  request is theirs and they are its admin. A room with sign-in never reads it. The People
  page says the room has no sign-in and that its lists wait for one.
- *Secrets.* `sero_token_file` is a projected service-account token for the secrets
  service's audience; the room signs in with it where it would have used a cloud identity.
  Keep the token's life under the service's limit on a token's age.
- *Tool gateway.* `agentgateway_url` and `agentgateway_namespace` name an agentgateway the
  room configures: it writes the gateway's file into a Secret there (`agentgateway-config`)
  and what it was told into another (`agentgateway-room`), and stamps the gateway's pods so
  they read the file at once. The room's service account needs to get, list and patch pods
  in that namespace for the stamp; without it the file is still read, a little later. Each
  connected MCP server is reached through the permission service, so set its
  `BAB_PROXY_TOKEN_AUDIENCE` to the gateway's audience.
- *Tool gateway on Kubernetes.* Where agentgateway is run by its controller, also set
  `agentgateway_gateway` to the Gateway the room uses, as `<namespace>/<name>`. The room then
  writes no file. In `agentgateway_namespace` it keeps one route (to the path of
  `agentgateway_url`), one backend holding the connected MCP servers, and its policies: one that
  checks an agent's cluster token on that route, one rule that says nobody, and one per agent
  with a grant. Each carries `app.kubernetes.io/managed-by: kobo`, and the room removes only
  objects with that label. The Gateway can be one the install runs for the room or one the
  cluster already has: the room never changes it. `agentgateway_listener` names one listener
  on it and `agentgateway_hostname` keeps the room's route to one host name, for a Gateway
  that serves other things. The Gateway has to accept routes from the room's namespace. The
  room's service account needs to read the cluster's token signing keys
  (`system:service-account-issuer-discovery`), and in `agentgateway_namespace` to read and
  write Secrets, `httproutes`, `agentgatewaybackends` and `agentgatewaypolicies`. An agent
  signs in with a service-account token for the audience `agentgateway`, read from
  `/var/run/secrets/tool-gateway/token`; whatever runs the agent's pod has to mount it there.
- *Two tool gateways.* A room on Kubernetes that also names the gateway it had
  (`liminal_admin_url`) drives both. Every MCP server the room connects moves to agentgateway
  at once and comes off the first gateway: the servers an admin connected by address, and the
  vendors' own (Datadog, GitHub's read target and its write target, Amplitude, Atlassian).
  agentgateway reaches each one through the permission service, which adds the connection's
  credential and knows the server's address. So the permission service must be on a release
  that carries vendor servers before the room names the second gateway. The servers move on
  the room's first pass over its connections after every agent it writes can reach
  agentgateway (below); until then they stay where they are, so no agent loses a tool on the
  way. The first gateway keeps its own handlers, and the connections only it holds the
  credential for: a vendor the room has no kind of its own for, connected with a plain
  token, and a key pair. Each agent's grant is written to both, and each agent's bundle names
  both.
  An agent that runs its team's own code is not waited for, and reaches a moved server only
  once its own bundle names agentgateway.
  Tools the permission service serves itself are reached on agentgateway too, by the names
  they had. A permission service that serves a cloud's tools (`aws` is the first) lists a card
  for each toolset. Once the agents reach agentgateway and a connection of that vendor is
  applied, the room's next pass puts a target named after the toolset, at the permission
  service's own address, and each agent's grant on the first gateway lets go of the handler
  of that name. The scope, the tool names (`aws.whoami`) and the agent's allow list stay as
  they are, so no agent is rebuilt or restarted. Nothing is set in the room for this: it
  follows what the permission service lists, and goes back to the first gateway's handler
  when the service lists the card no more. An agent that runs its team's own code reaches
  these tools, like a moved server, once its own bundle names agentgateway.
  Atlassian is the one connection to save again first, whichever credential it was
  connected with: a service account's API key, or an account's email and API token. The
  permission service keeps the credential itself, the room hands it over when the connection
  is saved, and it cannot read back a value it stored earlier. Save the connection again
  under Admin, Integrations before the room names the second gateway; in a room that already
  names both, save it as soon as the room is upgraded. A service account's key needs the
  permission service at 0.4.50 or later, which sends it as a Bearer; an older one refuses a
  key alone, and the connection's row says so.
  A save also sends the permission service the connection's tool rules: which permissions
  open which of its tools. Nothing is saved again for those. Every five minutes the room reads
  the rules the permission service lists for each connection and writes them again where they
  are not its own, so an Atlassian connection, or an MCP server connected with one token, that
  was made before the room sent tool rules gets them on the next pass. Only Atlassian's
  credential still needs the save above.
  For a server agentgateway serves, the permission service can also sign what an agent writes.
  The room sends it what to put in front of a GitHub comment, review and new pull request and
  of a Jira issue and comment: the agent's name and, on GitHub, its portrait, read from the
  agent's repository in `github_org`; in Jira a link to the agent's page, built from the
  room's own address (`sign_in.room_url`, else `slack_relay_url`, else `mcp.issuer_base_url`,
  https only; with none the line carries no link). A connection is signed once the permission service answers those
  rules back, which the room checks on its five-minute pass. From that pass GitHub's write
  target opens the vendor's own tools for a comment and a review (Review pull requests) and
  for a new pull request (Open pull requests), Atlassian's opens a new issue and a comment
  (Write issues), and the first gateway's `github-write` and `jira-write` handlers leave the
  grant and allow list of every agent the room writes. A permission service from before it
  listed rules never answers them, so in front of one nothing opens and the handlers stay; the
  change arrives on the first pass after it is upgraded, in either order. An agent on its
  team's own code keeps the handlers. Atlassian is signed the same way whichever credential
  it was connected with.
  The first gateway's `datadog` handler is left out the same way, for agents the room writes,
  as soon as agentgateway serves Datadog's own server: that server has a tool for each of the
  handler's reads.
  What an agent did is read from both. The first gateway keeps an audit of its own. A call
  through agentgateway passes through the permission service, which records each one from
  0.4.45: the tool, the connection, how it ended and how long it took, never the call's
  arguments or its answer. An agent's Activity lists those calls beside the first gateway's
  rows, newest first, each with the connection it ran on and how it ended in words, and a
  connected agent's "last used a tool" line asks the permission service for the newest call
  alone and says the newer of the two. A tool the permission service serves is named as it
  was (`aws.call`); a call carried to a vendor's server is named after the connection's first
  target (`github-mcp.create_issue`), because the record names the connection and not which
  of its two targets the call came through. A room that names agentgateway alone lists what
  the permission service recorded. In front of an older permission service nothing changes:
  Activity and that line show what the first gateway saw. If the permission service does not
  answer, the first gateway's rows are still listed and the room's log says what was missed.
  With no row to list, and in a room that names agentgateway alone, Activity says the
  permission service's record could not be read, and the last-call line claims nothing.
- *agentgateway alone.* A room that names `agentgateway_url` and none of `liminal_url`,
  `liminal_admin_url` and `gateway_config_repo` reaches every vendor through the permission
  service. The connections whose credential only the first gateway holds (a vendor other
  than Atlassian connected with a plain token, a key pair) have nothing to serve them
  there, so Add integration does not offer them and a connect of one is refused before
  anything is stored, in one sentence: the room cannot serve that kind yet, and a vendor
  that has an MCP server can be connected as one. A row of such a kind made earlier stays
  in the table as it is. Fastly is not one of them: its token is kept by the permission
  service, which serves Fastly from tools of its own (`fastly` in that service's
  `BAB_TOOLS`, permission service 0.4.51 or later), so it is offered in any room with the
  permission service on. A Fastly row an earlier version made with a plain token is
  removed first, and Fastly is then added again from its tile. Wiz is not one of them
  either: the permission service keeps the client ID and secret of a Wiz MCP integration
  and signs each call it carries to Wiz's own MCP server in with them (permission service
  0.4.52 or later). Only that service can make a Wiz call, so Wiz connects in a room that
  names `agentgateway_url`, alone or beside the first gateway, and is refused in a sentence
  before Wiz is asked anything in a room that names only the first gateway. A Wiz row an
  earlier version made as a key pair is removed first, and Wiz is then added again from
  its tile. Azure is not one of them either. It holds no secret: an app registration in
  Microsoft Entra carries a federated credential that trusts the permission service's
  identity and is assigned Reader on a management group or on one subscription, and the
  permission service reads Azure from tools of its own (`azure` in that service's
  `BAB_TOOLS`, permission service 0.4.53 or later). Those tools are reached through
  agentgateway, so Azure connects in a room that names `agentgateway_url`, alone or
  beside the first gateway, and is refused in a sentence before Azure is asked anything
  in a room that names only the first tool gateway or in front of an older permission
  service. An Azure row an earlier version saved (`azure_federated`) stays in the table
  as it is; remove it, then add Azure again from its tile. A connection's
  detail says nothing of `gateway_namespace` in such a room, since only the first gateway
  reads a credential synced there.
- *An agent's token for the gateway.* An agent signs in to agentgateway with its pod's own
  cluster token, read from `/var/run/secrets/tool-gateway/token`. The room asks the deploy
  platform for it in each agent's `gojira.yaml` (`token_mounts`), which needs a deploy platform
  that knows that key: upgrade it before the room names `agentgateway_url`. An agent that
  already runs is asked for its token first and is pointed at the gateway only once its
  Deployment mounts it, on the worker's five-minute pass; until then it keeps the gateway it
  has. An agent on a runtime older than 0.16.0 also waits, because that runtime does not
  know the gateway: press Update every agent to move it. An agent scaled to nothing is left
  alone until it runs again. If the room named the gateway before the deploy platform was upgraded, press Update
  every agent after the upgrade so each Deployment is rendered again. The settings
  `agentgateway_url`, `agentgateway_namespace`, `agentgateway_gateway`, `agentgateway_listener`
  and `agentgateway_hostname` may be set in `org.yaml`. So may `agentgateway_ui_url`: the
  `https://` address where an admin opens the gateway's own UI, for a deployment that put it
  behind a sign-in. The room only links to it, from the Tool gateway row of Admin > Services,
  and offers no link for any other kind of address. The gateway's admin port also takes
  requests that stop it, so give this address only to a front that passes reads.
- *Model gateway.* `agentgateway_admin_url` beside `models_gateway_url` makes the same
  gateway the model gateway. Limits follow the calendar month. The Usage page reads the
  gateway's request log, so keep that log for as long as the page should look back.
- *Programs beside the room.* `residents` names programs that are not agents and call the
  room's models, such as a chat app: `{name, label, namespace}` each. It needs
  `agentgateway_admin_url`. The room gives each one a key of its own, so the Usage page
  counts it, and holds it to a monthly limit: the room's until an admin sets another there.
  The namespace must exist. The room writes the Secret `<name>-models` in it, with
  `MODELS_GATEWAY_KEY`, `MODELS_GATEWAY_URL` and `models.json` (the models it may call, with
  their labels), and keeps it in step when the room's models change. It does this at boot
  and at each such change, so restart the room if the namespace was made later. Past its
  limit the gateway answers HTTP 429 with the code `budget_exceeded`. The gateway's network
  policy must let the program's namespace reach the model port. Taking a program out of the
  list takes its key back at the next boot. A model with no price is counted at $0, so a
  limit never stops it.
- *The first model.* With a model gateway and `models: []`, the room asks for its model on
  its first page. `local_models_host` is the name the room reaches its own machine by, so
  the form can find a model server there.
- *Changing where agents answer.* The switchboard keeps an address for every agent, made
  from `agent_endpoint_template`. If you change the template, put the old one in
  `agent_endpoint_templates_before`: the room then moves each of its own listings once the
  agent answers at the new address. A listing at any other address was registered by hand
  and is left alone.
- *Skills.* `skill_sources` lists the public repositories the room reads skills from, which an
  admin then offers to the room's agents a publisher at a time on the admin Skills page:
  `owner/repo` on GitHub or `gitlab.com/group/project`, with `:folder` after it to read one
  folder of the repository. Left unset, a room reads the verified sources: the publishers'
  own repositories for the vendors the room can connect to (`api/kobo_api/skill_publishers.py`
  holds the list). The room downloads each repository's archive from codeload.github.com
  shortly after it starts and every six hours, a few at a time, and asks again with the ETag
  it was given, so an unchanged repository costs one small request.
  `skill_sources: []` keeps the room from calling github.com and gitlab.com.
- *Slack.* The one-press Slack app (`slack_relay: true`) needs an address Slack can reach.
  Set `slack_relay_url` to it: the room gives Slack that address for events and for the
  return from Install. (A room that named this address in `mcp.issuer_base_url`, where it lived
  before it had a key of its own, changes nothing: that is read when `slack_relay_url` is
  empty. The room's MCP server never reads `slack_relay_url`.) Only `/slack/relay/` and `/slack/oauth/callback` have to be reachable
  there, so a tunnel can carry those two and nothing else. The room answers them over https
  only and reads `X-Forwarded-Proto` to tell; a proxy in front that receives the tunnel's
  traffic as plain http has to say `https` for those paths, or every event is refused.
  After Install the room sends the person back to the address they pressed it from, so the
  public address does not have to serve the room's pages. With no such address, leave
  `slack_relay` off: the Slack tab then takes an app the person makes at Slack from the
  manifest the room hands them, and that app connects outward with no public address.

