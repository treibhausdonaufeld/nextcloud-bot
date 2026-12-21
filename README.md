# Nextcloud Bot

Various nextcloud automations.

All configured through collectives page in Nextcloud.

Features:

- Calendar appointment reminder
- Mailinglist
- Groups overview and members
- Deck reminder
- Protocol summaries
- Logbook
- Matrix chat rooms per group
- Matrix spaces for general channels and top-level groups
- Read-only external API for current group/member assignments

A single [Ravyn](https://www.ravyn.dev/) application serves the web UI
(Jinja2 + htmx + Pico.css) and runs the background sync/notification worker
in-process. Data is stored in a SQLite file ([Edgy](https://edgy.dymmond.com/)
ORM), with full-text search via SQLite FTS5.

## External API

Other programs can fetch the current group/member assignments over a read-only
OpenAPI 3.1 API. Only the present is exposed — retired groups, past roles and
leave history are not part of the response.

In the browser the API uses the same login as the rest of the deployment.
Scripts send the API token instead (`API_TOKEN`, see [Login](#login-oidc)):
it opens every `/api/v1/` endpoint, the dashboard ones included, and — while
the built-in OIDC login is enabled — every page and JSON endpoint as well.

The machine endpoints are served under `/api/v1/`:

| Endpoint              | Contents                                                                                                                     |
| --------------------- | ---------------------------------------------------------------------------------------------------------------------------- |
| `GET /api/v1/groups`  | Every active group with its `parent_group` and the members currently holding a role (`coordination`, `delegate`, `member`).  |
| `GET /api/v1/members` | Every current member with the groups and roles they currently hold; members without a group are included with an empty list. |

```bash
curl -H "Authorization: Bearer $API_TOKEN" https://nc-bot.example.com/api/v1/groups
```

The interactive documentation is at `/api/docs` (linked as **API** in the
sidebar) and the raw OpenAPI document at `/api/openapi.json`. Both are behind
the same login as the rest of the UI.

TODOs:

- protocol statistics (moderation, protocol) schedules/assignments
- moving pages to Archive after e.g. 12 months?
- notification about parse-errors of bot-config to channel!
- temporal suspension of members ("Karenz"), not sure yet how to implement...

## Login (OIDC)

The app can log users in itself through any OpenID Connect provider
(authentik, Keycloak, …). Once `OIDC__ISSUER_URL` and `OIDC__CLIENT_ID` are
set, every page sends visitors without a session to the provider; somebody
already signed in there comes straight back, so opening a page logs in
automatically. The app then knows who is logged in (name and logout link in
the sidebar, `GET /auth/me` for scripts). Without these variables nothing
changes: the deployment keeps relying on the SSO proxy in front of it.

In authentik, create an **OAuth2/OpenID Provider** (confidential client,
scopes `openid profile email` plus a mapping that adds `groups` if you want to
restrict access) and an application for it, with the redirect URI
`https://<PUBLIC_URL>/auth/callback`. Then:

```bash
PUBLIC_URL=https://log.example.com          # needed to build the redirect URI
OIDC__ISSUER_URL=https://auth.example.com/application/o/nextcloud-bot/
OIDC__CLIENT_ID=...
OIDC__CLIENT_SECRET=...
OIDC__SESSION_SECRET=$(openssl rand -hex 32)  # signs the session cookie
# optional:
OIDC__ALLOWED_GROUPS=Mitglieder,Vorstand     # only these provider groups
OIDC__SESSION_MAX_AGE_HOURS=12
OIDC__USERNAME_CLAIM=preferred_username
API_TOKEN=$(openssl rand -hex 32)            # read access for scripts
```

The flow is the authorization-code flow with PKCE; the ID token is verified
against the provider's signing keys (issuer, audience, expiry, nonce). The
session is a signed, HTTP-only cookie holding the user's claims, so no
server-side session store is needed. `/auth/logout` clears it and ends the
provider session too (register `https://<PUBLIC_URL>/auth/logged-out` as
post-logout redirect URI), otherwise the next page load would log in again.
When the SSO proxy in front of the app is no longer wanted, remove it once the
OIDC login works — `/health`, `/static/` and `/auth/` stay public.

## Run locally

- `uv run uvicorn app.main:app --reload` — web UI + worker on :8000
- `uv run python cli.py sync` — one manual sync/notify iteration
- `uv run python cli.py sync --update-all` — re-parse all pages
- `uv run python cli.py clear-parsed-data`
- `uv run python cli.py sync-matrix` — create/refresh the Matrix rooms of all groups
- `uv run python cli.py import-xlsx decisions.xlsx`

Set `WORKER_ENABLED=false` to run the UI without the background worker.

## Matrix chat rooms

Every active group gets a public Matrix room named after it — "AG Struktur"
becomes `#ag-struktur:example.com` — and everyone the group page lists
(coordination, delegates, members) is invited to it. Writing

```markdown
**Chat-Kanäle:** Fragen an AG Struktur, Termine
```

on the group page creates `#fragen-an-ag-struktur` and `#termine` next to it,
with the same members. Entries may be written as links —
`[AG Struktur](https://chat.example.at/channel/AG-Struktur)` — in which case
only the plain name is used, so the markdown never leaks into the room title;
an entry that is nothing but a link is ignored.

Rooms and invitations are checked whenever the group's wiki page changes; the
bot only ever adds people — anyone who joined, was invited, or left again is
left alone, so nobody is removed or pestered with a second invitation.

The rooms are public, listed in this homeserver's room directory (so every
local user can find them by searching) and created with `m.federate: false`,
which keeps them on this server. Membership is not restricted: every member
may invite other users (`invite` is pinned to power level 0), and anyone on the
server may join a room on their own. Members may also change the room title,
topic and avatar, kick or ban, and redact messages. The room **address**
(`m.room.canonical_alias`), power levels, join rule, encryption and
federation-related state stay with the bot (admin power level 100). Rooms
created before this policy are upgraded on the next sync; explicit per-user
levels in an existing `m.room.power_levels` event are kept, and a room or space
that was left invite-only or restricted is reopened (`m.room.join_rules:
public`) so members can join it from the space tree. Every sync re-checks the
directory listing and restores it if a room was unlisted.

Federation and encryption are fixed when a room is created: Matrix has no
supported way to un-federate or un-encrypt an existing room. New rooms are
created local-only (`m.federate: false`) and unencrypted; if an existing room
violates that, the sync logs a warning but cannot change it.

### Spaces

The optional `chat` block on the bot-config page organises the rooms into
Matrix spaces:

```yaml
chat:
  root_space: Alle
  root_channels:
    - Treibhaus Allgemein
    - Wichtigstes
  root_channels_autojoin: true
  space_per_toplevel_group: true
  extra_spaces:
    Koordinations-Space:
      - Koordinationskreis
      - Vorstand
    Sonstiges-Space:
      - Katzen
      - Musik
```

- `root_space` becomes the top-level space (`#alle`). The bot joins it; when
  the bot creates it, it is the owner/admin. An existing space created by
  somebody else must grant the bot admin first — Matrix doesn't let a normal
  user promote itself, so the sync logs a warning instead.
- `root_channels` are created as regular public rooms if needed and placed
  directly in the root space.
- With `root_channels_autojoin: true`, every member is invited to the root
  space and to each `root_channels` room. "Member" is the same authentik
  group-filtered set as everywhere else (see
  `organisation.authentik_group_membership_required`). Matrix only lets the
  bot _invite_ another user, not join them, so the invite still has to be
  accepted; existing membership events are respected, so someone who left or
  declined is not invited again. It is off by default.
- With `space_per_toplevel_group: true`, every top-level group from the
  organigram gets `<group>-space` (e.g. `AG Haus-space`). "Top-level" here
  means the configured top group (`organisation.top_group_name`, default
  `Koordinationskreis`) plus groups without a parent, excluding the visual
  `Großgruppe` — the same set the organigram draws at the top. The group's
  own room(s) are placed in that space.
- With `group_space_autojoin: true` (the default), the members of each
  top-level group are invited to its `<group>-space`: someone in `AG Haus`
  also joins `AG Haus-space`, since being in a room does not make anyone a
  member of the space holding it. Only the group's own page roles count
  (coordination, delegates, members) and only people passing the authentik
  member filter; existing membership events are respected, so a declined or
  left invite is not sent again. Members of a subgroup are not invited to the
  parent's space. Set it to `false` to create the spaces without invites.
- With `room_per_group: true`, every group also gets a room, and subgroup
  rooms are placed in the nearest ancestor space: `UG Mobilität` goes into
  `AG Haus-space`, and a group below `Koordinationskreis` goes into the
  custom `Koordinations-Space` when that is where its parent is listed.
  Deeper levels walk up until they find an automatic or custom space.
- Every `extra_spaces` entry becomes a space; its children become regular
  rooms and are placed inside it. All extra spaces and automatic group spaces
  are attached to the root space.
- A top-level group listed as a child of an `extra_spaces` entry does not get
  an automatic `-space`; its normal group room is placed in the custom space
  instead (e.g. `Koordinationskreis` in `Koordinations-Space`).

The structure is reconciled with `uv run python cli.py sync-matrix` and once
per worker iteration. Existing links are only written when they actually
changed, so the sync does not flood the rooms with state events. Rooms created
this way are public. Without `root_channels_autojoin` no member is invited to
the root space or these channels; users can join them through their space or
the room directory.

#### Letting the bot publish rooms (Synapse)

Since Synapse 1.126 the default is that **nobody except server admins may
publish a room to the directory**. The rooms are then created and joinable
but never show up in the directory search, and the bot logs
`Could not publish … (403 M_FORBIDDEN)`. Allow it in `homeserver.yaml`:

```yaml
# every local user may publish (the pre-1.126 behaviour)
room_list_publication_rules:
  - action: allow

# ...or only the bot:
room_list_publication_rules:
  - user_id: '@nextcloud-bot:example.com'
    action: allow
  - action: deny
```

Rules are matched in order, first match wins, and anything unmatched is
denied — so a list without a catch-all denies everyone else. Restart Synapse
(this is not hot-reloaded) and run `cli.py sync-matrix`: the sync re-checks
every room's directory entry and publishes the ones that are missing, so
rooms created while publication was denied are fixed without recreating
them. `enable_room_list_search` must stay `true` as well, otherwise the
directory search returns nothing regardless of what is published.

The rooms everyone should be in are the `root_channels` of the `chat` block;
with `root_channels_autojoin: true` the sync invites every member to them and
to the root space, once per worker iteration (not per page change), which is
what picks up newly joined members. "Member" here means the same set the
`/members` page shows: everyone in one of the authentik groups listed in
`organisation.authentik_group_membership_required` on the bot-config page. If
that list is empty, `AUTH__MEMBER_GROUP_NAME` (default `Mitglieder`) is used;
with both empty every enabled user counts as a member. The same filter applies
to the group rooms: a person still named on a group page but no longer in a
required authentik group is not invited.

The feature is off until a homeserver and an access token are configured:

```bash
MATRIX__HOMESERVER_URL=https://matrix.example.com
MATRIX__ADMIN_TOKEN=syt_...            # may create rooms and invite users
MATRIX__SERVER_NAME=example.com        # alias domain, defaults to the URL host
MATRIX__USER_DOMAIN=example.com        # user id domain, defaults to SERVER_NAME
MATRIX__ROOM_PREFIX=                   # optional alias prefix, e.g. "thd-"
```

Invited user ids are built from the authentik username (the same handle used
for chat DMs): `@fabian.helm:example.com`. Run
`uv run python cli.py sync-matrix` once after enabling the feature to create
the rooms of all existing groups at once.

### Notifications into Matrix

Bot notifications are addressed by a logical channel name, and that name maps
onto a room alias with the same slug rule (`ug-it` → `#ug-it:example.com`), so
no per-channel configuration is needed. Apprise targets from the bot-config
page win when the channel has any; otherwise the message goes to the
channel's Matrix room and to the Rocket.Chat webhook.

While a homeserver _and_ a Rocket.Chat webhook are configured, every message
that reaches this stage — i.e. everything except the channels with Apprise
targets above — is sent to **both** systems, so a migration can run with the
old chat still live and nobody misses a reminder while people move over one
by one:

```bash
NOTIFY_DUAL_SEND=false   # back to "Matrix first, Rocket.Chat as fallback"
```

With the dual send switched off (or only one of the two configured),
Rocket.Chat receives only what Matrix could not deliver — a channel with no
room, an API error, or a DM to somebody without a Matrix account. Note that
a message is never sent to Rocket.Chat twice: an undeliverable Matrix
message still produces exactly one webhook post.

Direct messages (`@user` channels, used for protocol feedback) are delivered
as Matrix DMs: the bot reuses the one-to-one room recorded in its `m.direct`
account data — including a DM the recipient opened themselves — and creates
one if there is none. A DM room the recipient has left is replaced rather
than reused. Unlike channel rooms, which the bot never creates from a
notification, a DM room has to be created on demand.

To try a deployment out without messaging the whole association, redirect
every notification — channel messages and DMs alike, whichever backend they
would go out through:

```bash
NOTIFY_CHANNEL_OVERWRITE=@max.mueller   # everything as a DM to one person
NOTIFY_CHANNEL_OVERWRITE=bot-test       # everything into one channel
```

It takes precedence over the bot-config page's `notifier.channel_overwrite`,
so it can be set and removed without editing the wiki. Note that Apprise
targets still win over Matrix, so a global `notifier.default_urls` entry
keeps its precedence for the redirected channel too.

Calendar reminders pick their channel in two steps: the `channel_keywords`
mapping on the bot-config page wins, and when no keyword matches, the event is
announced in the channel of the group named in its title — "AG Struktur
Treffen" goes to `ag-struktur`, matching group names and short names on word
boundaries and preferring the most specific one. Set
`calendar_notifier.group_channel_fallback: false` to keep the old behaviour of
only notifying the mapped channels.

## Migrating from the old CouchDB setup

Nextcloud is the source of truth for pages, groups and protocols — after
deploying, `python cli.py sync --update-all` rebuilds everything. Only
logbook decisions need to be carried over (manually imported ones are not
reproducible from Nextcloud):

1. In the **old** setup, export all decisions (stdlib-only script, can be
   copied into the old container):

   ```bash
   python3 scripts/export_decisions_couchdb.py \
       --url http://admin:password@localhost:5984/ \
       --base-url https://your.nextcloud.example \
       --output decisions_export.json
   ```

2. In the **new** setup, import the file:

   ```bash
   python cli.py import-decisions decisions_export.json
   ```

Both the import and a later `sync --update-all` are duplicate-safe: decisions
are upserted by their `page_id` + title key, and re-parsing a protocol
replaces its page's decisions instead of adding new ones.

## Error reporting (Sentry)

Sentry is optional and configured entirely through environment variables:

- `SENTRY_DSN` — the project DSN; unset or empty disables Sentry
- `SENTRY_SAMPLE_RATE` — share of transactions traced (default `1.0`)
- `SENTRY_LOGS` — forward `ERROR` log records, including tracebacks, as
  events (default `true`)

`init_sentry()` runs as soon as `app.settings` is imported, so the web app and
the background worker report to the same project; a failed worker iteration
(`logger.exception` in `worker_loop`) arrives as an event through the logging
integration. The DSN is read from the real environment only — a `.env` file is
not loaded by the app itself, but `compose.prod.yml` passes `SENTRY_DSN`
through from the host environment.

## Run tests

- `uv run pytest`
- with coverage: `uv run pytest --cov=app --cov-report=html --cov-report=term`

## Update translations

- `make update_po`
- `make compile`

## Upgrade packages

`uv sync -U`

## Dependency updates (Renovate)

`.github/workflows/renovate.yml` runs [Renovate](https://docs.renovatebot.com/)
daily and on demand; `renovate.json` groups **all** updates (Python/uv,
GitHub Actions and Docker images) into one branch and PR, which is kept open
and only grows until it is merged.

Setup: add a repository secret `RENOVATE_TOKEN` (classic PAT with `repo`
scope) so the update PR triggers the normal CI. Without it the workflow falls
back to `GITHUB_TOKEN`, but then GitHub will not run workflows for the PRs it
opens unless "Allow GitHub Actions to create and approve pull requests" is
enabled.
