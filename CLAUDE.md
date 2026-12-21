# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A community/association ("Verein") automation bot around a Nextcloud instance. It syncs Nextcloud Collectives wiki pages, parses them into structured data (groups, protocols, decisions), sends notifications (Rocket.Chat, mail), and serves analytics dashboards. Most UI strings and parsed content are German.

## Commands

Dependency management is via `uv` (Python 3.14, see `.python-version`).

```bash
uv sync --dev                     # install all deps incl. dev group
uv run pytest                     # run tests
uv run pytest tests/test_group_parsing.py                         # single file
uv run pytest tests/test_protocol_decision_parsing.py::TestProtocolDecisionExtraction::test_extract_single_decision  # single test
uv run pytest --cov=app --cov-report=html --cov-report=term       # coverage (source = app/ only)
pre-commit run --all-files        # lint: ruff + ruff-format + mypy (mypy.ini) + prettier + misc hooks
uv sync -U                        # upgrade packages
```

Running locally (no external services needed; the SQLite file defaults to `data/nextcloud_bot.db`, override with `DATABASE_URL`):

```bash
uv run uvicorn app.main:app --reload    # web UI + background worker on :8000
WORKER_ENABLED=false uv run uvicorn app.main:app --reload   # UI only
uv run python cli.py sync               # one manual sync/notify iteration
uv run python cli.py sync --update-all  # re-fetch and re-parse all pages
uv run python cli.py sync --update-pages 1,2
uv run python cli.py clear-parsed-data
uv run python cli.py sync-matrix        # create/refresh all group chat rooms
uv run python cli.py import-xlsx decisions.xlsx
```

Translations (gettext via Babel, German is the only translated locale; extraction covers `*.py` and `app/templates/*.html`, see `babel.cfg`):

```bash
make update_po                    # extract strings into locales/*.po (needs gettext tools)
make compile                      # compile .po -> .mo (required for changes to show up)
```

CI (`.github/workflows/docker-build.yml`) runs pre-commit, pytest, and builds/pushes a Docker image on every push.

## Architecture

One container runs everything. `app/main.py` builds the Ravyn app: routes, Jinja2 templates (`app/templates/`), vendored static assets (`app/static/`: Pico.css, htmx, plotly-basic, vis-network — no CDN), and an `on_startup` hook that initializes the database and spawns the background worker as an asyncio task.

- **Controllers** (`app/controllers/`) are synchronous handlers (Ravyn runs them in a threadpool): dashboard (FTS search), groups (vis-network org chart), timeline (plotly from markdown tables on a Collectives page), protocols, logbook (decision cards + XLSX import), members (role overview + role history), mentions (table + network graph). Graph pages fetch JSON endpoints (`/groups/graph.json`, `/mentions/graph.json`) and load click-detail partials via htmx. Every detail partial (member, role, group, user) is swapped into the shared `#detail` target of `partials/detail_dialog.html`, which pages include to get the modal overlay and its open/close wiring — so a badge in one dialog can link straight into another. `partials/badges.html` holds the two macros the dialogs share: `group_link()` defines the group URL scheme in one place (a real `/groups?limit_group=…` href so new tabs work, with an `hx-get` to `/groups/detail` that swaps the group's dialog in on a plain click), and `role_badge()` builds the two-destination pill — the group half via `group_link()`, the role half the list of everybody holding it. Every group name in a dialog goes through `group_link()`: the badge halves, the holder list, a group dialog's subgroups, and the parent group in its heading (`Koordinationskreis ➡️ UG Photovoltaik`), so the tree can be walked back up. A node naming neither a group nor a known user renders an explicit empty state rather than a blank user card. The org chart draws groups only by default (`with_members` is opt-in) and only the ones that still exist — `visible_groups()` adds a retired group back when the chart is scoped to it (`?limit_group=`), so a link from a past role does not land on an empty canvas. Clicking a group opens its dialog, which lists the members with the role each holds, using the same `role-badge role-<role>` classes and group hue as `/members`, plus the `Karenz` badge for anybody currently on leave. Below that, `former_member_rows()` lists everybody who was in the group before — one entry per finished `GroupRole` period with its dates, newest departure first, so a member who later became coordinator appears with both. A retired group (see below) says so in its heading and reports how long it existed (`group_lifetime()`), and its member list is labelled as the membership it had when it was dissolved.
- **Worker** (`app/worker.py`) is the former runner loop: update user list from Nextcloud → fetch changed Collectives pages → parse groups/protocols → periodic tasks (avatar fetching via Pillow, mailinglist distribution, calendar/deck reminders). It runs sync code via `asyncio.to_thread` and sleeps according to `sleep_minutes`/quiet hours from the bot config.
- **`cli.py`** is a Click CLI for one-off operations (manual sync, clear parsed data, XLSX import).

### Storage — SQLite via Edgy, with a sync bridge

`app/db.py` owns the Edgy registry and a **dedicated database event-loop thread**: Edgy is async-first but the parsing pipeline/worker are sync, so ALL database access goes through `run_db(coro)`, which dispatches to that single loop (one connection pool, serialized SQLite writes, WAL mode). Never await Edgy queries on the server loop directly.

`app/models/base.py` defines `BaseDBModel`: sync facade methods `store()`/`remove()`/`fetch()`/`fetch_one()`/`count()`. Conventions:

- `natural_key_fields` makes `store()` upsert by natural key (e.g. `page_id`, `username`, Decision's computed `natural_key`) instead of inserting duplicates.
- Persistence side effects go in `after_store()`/`before_remove()` hooks — `CollectivePage` rebuilds the `mentions` table and the FTS index there and cascades deletes to Protocol/Decision; `Decision` maintains its own FTS entry. Keep these hooks in sync when adding indexed content.
- `__init__` materializes field defaults eagerly (Edgy leaves them unset until insert), so fresh instances support plain attribute access.

Full-text search is a raw FTS5 virtual table `search_index` (`doc_type` ∈ page|decision), maintained in the store/remove hooks and queried via `app.db.search()` (unicode61 tokenizer, prefix matching, weighted bm25 ranking, `snippet()` highlighting). German is handled by `app/textnorm.py`: a `lemmas` FTS column carries lemmatized tokens and dictionary-based compound-word splits (both via simplemma), and `fts_escape()` expands query terms the same way — so "Gießkannen"/"gekauft" match "Gießkanne"/"kaufen" and "Geräte" matches "Gartengeräte". Decisions are indexed with their context (agenda heading above the `::: success` block, objections, group, date). `_migrate_schema()` in `app/db.py` upgrades older databases (new columns, FTS rebuild) at startup. The `mentions` table replaces the old CouchDB map/reduce view; `KVState` is a small key-value store for calendar/deck processed-item state.

### Configuration — two layers

1. **Env vars** → `app/settings.py` (pydantic-settings, nested delimiter `__`, e.g. `NEXTCLOUD__BASE_URL`). Infrastructure: URLs, credentials, Sentry, `DATABASE_URL`. `AUTH__MEMBER_GROUP_NAME` (default `Mitglieder`) names the legacy fallback for the authentik group whose members count as members; the preferred setting is `organisation.authentik_group_membership_required` on the bot-config page (a list, someone in any group qualifies, empty falls back to the env var, `""`/no groups shows every user).
2. **Runtime bot config lives in Nextcloud itself**: `BotConfig.load_config()` (`app/services/config.py`) fetches a Collectives page (`configuration_page_id`) and parses a YAML block out of it. This holds all the keyword lists that drive markdown parsing (group prefixes, protocol/decision/moderation keywords), notification channel mappings, cooldowns, quiet hours. `config.example.yml` documents the shape. Parsing behavior changes are usually config-keyword changes, not code changes.

### Parsing pipeline

`app/services/collectives_loader.py` fetches page metadata via the Nextcloud OCS Collectives API and raw markdown via WebDAV (admin Basic auth), upserting `CollectivePage` rows. `collectives_parser.py` classifies pages by title/path into group/protocol subtypes; the models' `update_from_page()` methods do the actual keyword-driven markdown parsing. Every list it fills (`coordination`/`delegate`/`members`/`short_names`/`chat_channels`/`on_leave`) is reset at the start, so the page is the truth and an entry removed from the wiki disappears here too; `short_names` additionally get lower-cased, deduplicated and sorted by `Group.normalize_short_names()`, which `Group.store()` applies to every write so no caller can persist a duplicated list. `dedupe_short_names()` (`collectives_parser.py`) repairs rows stored before that, since pages are only re-parsed when they change. Protocols extract decisions from `::: success ... :::` blocks into `Decision` rows (deleting a protocol/page cascades to its decisions). User mentions everywhere use `user_regex` from `app/settings.py` (`mention://user/<name>`).

### Matrix chat rooms

`app/services/matrix.py` is a thin wrapper around the Matrix Client-Server API (resolve alias, create room, read members, invite, join) using the admin token from `settings.matrix`; `app/services/matrix_rooms.py` turns a `Group` into channels and syncs them. Each group gets one public room named after the group (`"AG Struktur"` → `#ag-struktur:<server_name>`, see `channel_slug()` for the German transliteration), plus one per name listed after the `Chat-Gruppen:` keyword on the page (default `chat-gruppen`, with `chat-rooms`/`chat-räume` and the legacy `chat-kanäle` spellings also accepted; configured via `organisation.group_chat_channel_keywords`, parsed into `Group.chat_channels`). Channel names are run through `textnorm.plain_name()` both when parsed and in `channels_for()`, so a linked entry like `[AG Struktur](https://chat…)` becomes the plain name. Rooms are created with `visibility: public` (listed in the local room directory, so users find them by searching) and `creation_content: {"m.federate": false}` (server-local); `ensure_published()` re-lists a room that lost its directory entry on every sync, while federation is fixed at creation time. New rooms get `users_default: MEMBER_POWER_LEVEL` (50) and `PERMISSIVE_EVENT_POWER_LEVELS` through `power_level_content_override`; `ensure_permissions()` merges the same policy into an existing room's `m.room.power_levels` on the next sync. Members may change name/topic/avatar, invite, kick/ban/redact and edit most state, but `m.room.canonical_alias`, `m.room.power_levels`, `m.room.join_rules`, `m.room.guest_access`, encryption and federation-related events are pinned to the bot's admin level (100); explicit per-user entries and the rest of the event stay untouched, the bot is not added to `users` (newer room versions reject the creator there), and a bot that may not edit the event only logs a warning. `ensure_joinable()` reopens an existing room or space that is still invite-only/restricted (`m.room.join_rules: public`), and `sync_channel()` joins a pre-existing room before applying the policy. `check_room_policy()` warns about existing rooms that are federated or encrypted, because Matrix cannot change either after creation. `sync_group_rooms()` runs after `GroupRole.sync_group()` in `parse_groups`, so rooms and memberships are reconciled whenever a group page changes; it swallows its own errors so a chat outage never breaks parsing. Invited user ids come from the authentik username (`NCUserList.chat_username`) — the same handle Rocket.Chat uses — and are filtered through `NCUserList.filter_members()`: only enabled users in one of the `organisation.authentik_group_membership_required` groups are invited, so a former member still named on a page is skipped. The sync only ever **adds**: a user with any existing membership event (join/invite/leave/ban) is skipped, so leaving a room is not undone and nobody gets invited twice. The optional `chat` block (`ChatConfig`) describes a space tree: `sync_chat_structure()` creates the `root_space` and its `root_channels`, one `<top-level-group>-space` per organigram top-level group (the top group plus parentless groups, minus `Großgruppe`, unless the group is a child of an `extra_spaces` entry), and every `extra_spaces` key as a space containing its named rooms. With `chat.room_per_group`, every active group also gets its room, and subgroup rooms are linked into the nearest ancestor space (`UG Mobilität` -> `AG Haus-space`, walking up the `parent_group` chain until an automatic or custom space is found). Spaces/rooms are linked with idempotent `m.space.child`/`m.space.parent` events, auto spaces contain their group's rooms, and all spaces hang below the root space. `sync_chat_structure()` runs once per worker iteration and from `cli.py sync-matrix`; with `chat.root_channels_autojoin` it additionally invites every authentik-filtered member to the root space and the root channels, and with `chat.group_space_autojoin` (default on) it invites each top-level group's own members to that group's automatic `<group>-space` (Matrix only supports invites, not joining somebody else, and only the group's own page roles count, not its subgroups'). Everything is inert unless `MATRIX__HOMESERVER_URL` and `MATRIX__ADMIN_TOKEN` are set (`settings.matrix.enabled`); `cli.py sync-matrix` walks the space tree and all stored groups for the initial rollout.

Notifications reuse those rooms: `app/services/matrix_notify.py::send_matrix_message()` turns a logical channel name into the same alias slug and posts an `m.text` message (markdown rendered to `formatted_body`, sanitized with nh3) into the room if it already exists — it never creates a channel room. `@user` channels go out as DMs instead: `direct_room()` reuses the room recorded in the bot's `m.direct` account data (skipping rooms the recipient left) and creates one via `create_dm_room()` otherwise, which is the one case where a notification does create a room. `app/services/notify.py` tries Apprise targets first, then Matrix, then the Rocket.Chat webhook — but while both chat systems are configured, `dual_send_enabled()` (`NOTIFY_DUAL_SEND`, default on) makes every non-Apprise notification go to Matrix _and_ Rocket.Chat instead of using the webhook only as a fallback, so a migration can keep both live. `notify.target_channel()` applies the testing overrides — `NOTIFY_CHANNEL_OVERWRITE` (env, wins) over the bot-config `notifier.channel_overwrite` — and `send_rocketchat_message` honours the env one as well, so no path escapes the redirect. `Notifier.check_event` (calendar) falls back to `Group.find_in_text(summary)` → `channel_slug(group.name)` when no `channel_keywords` entry matches, so "AG Struktur Treffen" lands in `ag-struktur`; `calendar_notifier.group_channel_fallback: false` disables that. How long before an event its reminder goes out is configured per channel: a `channel_keywords` entry is either the short form (a keyword list, using the notifier-wide `notify_before`) or an object with `keywords`, `notify_before` (a duration like `7d`/`36h`, or a list of them for several reminders), `agenda_deadline` and an optional `channel` override; group-channel events use `group_channel_notify_before`. `check_event` sends each reminder once, keyed by `uid|instance start|lead`, so every occurrence of a recurring event is announced, and the CalDAV search reaches as far as the longest lead time.

### Role history

`Group` rows only hold the _current_ membership of a group page, so every observed membership is additionally recorded in the `group_roles` table (`app/models/group_role.py`) as a row with `role` (coordination/delegate/member), `start_date` and — once the role ends — `end_date`; open rows (`end_date is None`) are the roles held right now. `GroupRole.sync_group()` runs after `Group.update_from_page()` in `parse_groups` and closes/opens rows by comparing the parsed group against the stored ones, dating changes with the group page's Nextcloud timestamp rather than the sync time. It is idempotent: a role that reappears after being closed at the same (or a later) timestamp is reopened instead of duplicated, so re-parsing all pages does not fragment the history. `backfill_role_history()` seeds groups that were parsed before the table existed (skipped after the first run), and deleting a `Group` closes its open rows without dropping the history. `/members` (`app/controllers/members.py`) renders the current roles from the `Group` rows (the source of truth) with their start dates from `group_roles` (past periods appear only in the member dialog, not as a column); the member and role detail partials are swapped into a dialog via htmx.

Groups are retired by `retire_stale_groups()` (`app/services/collectives_parser.py`), which runs over all stored groups after the per-page parsing: a group whose `CollectivePage` row is gone (deleted in Nextcloud, see `delete_orphaned_pages`) or whose page sits below an archive page (`organisation.archive_page_names`, default `archiv`/`archive` — matched per path segment, so `Archiv 2024` counts but `Archivierung` does not) is marked inactive rather than deleted. `Group.retire()` sets `end_date` and closes the group's open roles; the row itself survives with the membership it had, so navigating to the group (from a past role, say) still answers who was in it and how long it existed. `Group.start_date` records the first sync that saw the page (the group dialog falls back to the oldest recorded role for groups stored before the lifecycle existed), and parsing the page again — e.g. after it was moved back out of the archive — clears `end_date` and revives the group. Everything describing the present therefore asks for the active groups only (`Group.fetch_active()` / `Group.active_cached()`: current roles on `/members`, the org chart, `find_in_text()` chat routing, Matrix room sync, the leave sweep and the role backfill), while `all_cached()`/`get_by_name()` still resolve retired ones by name — an active group of the same name wins. Because archiving a page archives its subpages, subgroups retire with their parent; the sweep walks every group instead of only the changed pages because moving a page does not touch its subpages' timestamps. For the same reason `store_pages` treats a changed path or title as a change (`_moved()`), otherwise subpages would keep their pre-move path. Retirement is dated by the sync that noticed it, not by the page timestamp, since moving or deleting a page in Nextcloud leaves the modification time untouched.

Who counts as a member comes from authentik: `update_from_authentik()` stores each user's group names in `NCUser.authentik_groups`, and `NCUserList.is_member()` checks them against `organisation.authentik_group_membership_required` (falling back to `settings.auth.member_group_name`). The overview and the group page's user picker list members only; the role history dialogs and the org chart still show everyone a group page names, so past roles of people who left the association stay visible. The filter switches itself off when the setting is empty, when authentik is not connected, or while no user has group data yet (i.e. before the first sync after the upgrade) — otherwise those cases would render an empty member list. The same fetch also loads users that Nextcloud does not know at all — minors without an account, for example — when one of their authentik groups is listed in `organisation.authentik_user_sync_groups` (default `Mitglieder`, `Minderjährige`; `[]` loads Nextcloud users only); their display name, mail and custom `address` attribute come from authentik, and `update_from_nextcloud()` does not disable those rows. Full names always come from authentik when it has one: `_apply_authentik_data()` overwrites `displayname` for every user, and `update_from_nextcloud()` keeps a stored name of users with an `authentik_username` instead of resetting it to Nextcloud's (mail and address still come from Nextcloud, with authentik only filling gaps). For every user Nextcloud has no `address` for, `update_from_authentik()` fills the address (and its Top) from authentik's `attributes.address`.

### Leave ("Karenz")

Being on leave is a property of the _person_, not of a single group: whoever is marked anywhere counts as unavailable everywhere. The marker is written on a group page, either as a section of its own (`**Karenz:** @anna`, which does _not_ make anyone a member of that group) or inline behind a name in one of the role sections (`- @anna (Karenz bis 30.06.2026)`); both are keyword-driven via `organisation.leave_person_keywords` / `leave_until_keywords`, dates read as `DD.MM.YYYY` or `YYYY-MM-DD`. `Group.update_from_page()` parses it into `Group.on_leave` / `Group.leave_until` — what _this page_ says — and `MemberLeave.sync_groups()` (`app/models/member_leave.py`) turns that into the global status plus its history, mirroring `GroupRole`: `start_date` (dated by the page's Nextcloud timestamp), `until_date` (the announced end) and `end_date` (when it actually ended). A leave ends either because the announced date passed or because the marker disappeared from the wiki, whichever comes first — so a leave nobody bothers to remove still expires on its own, and the expiry is evaluated on read (`is_current()`) as well as during the sync. Like `retire_stale_groups()` the sweep walks _every_ stored group rather than the changed page (`sync_member_leaves()` in `collectives_parser.py`, called right after it in `process_pages`), because dropping the marker from the one page that carried it ends the leave no matter which page was edited; it is idempotent, so a full re-parse neither duplicates a running leave nor restarts an expired one. `/members` shows a `Karenz` badge with the end date and dims the member's role badges in every group, the member dialog reports the periods with their dates, and `role_holders()` marks current holders the same way. `MemberLeave.group_name` keeps the page the marker stands on — surfaced as `leave_group` by `leave_fields()` and as `group` by `member_leaves()` — and the member and group dialogs name it ("Recorded in"), since a member's badge in one group is usually there because of a marker on another group's page.

### Room directory & Tops

The `users` table stores the Nextcloud profile `address` and the **Top** parsed
from it (`extract_top` in `app/models/user.py`: the part after the first `/`,
so "Simone-Veil-Gasse 7/33, 1210 Wien" becomes "33"). The address is filled by
`update_from_nextcloud()`, together with the profile `phone` (and `email`), and
falls back to the `address` attribute in authentik when Nextcloud has none.
Incomplete profiles are tolerated: a freshly created account whose `email`
(and address/phone/groups) is still `null` parses as an empty value, and a
single failing user is logged and skipped instead of aborting the whole
iteration (which would also skip the authentik sync and page parsing).
`/members` shows the Top behind the name ("Alice Muster (Top 10)", plain text)
and filters by floor (`?floor=`, the Tops of that `floor_config` floor) and by
authentik member group: a dropdown with one checkbox per group in
`organisation.authentik_group_membership_required` (e.g. `Mitglieder`,
`Minderjährige`), all ticked by default, each one toggled on its own
(`?member_group=…` repeated; the hidden `member_groups_filtered` marker tells
"none ticked" apart from the default, like `/rooms`). It is shown only while
the member filter is in effect. The member dialog shows the
Top, its configured floor, the contact details (full address, phone as a
`tel:` link, email as a `mailto:` link) and the person's authentik groups.
The member dialog also shows the profile photo, embedded in the dialog's own
response as a `data:` URI (`avatar_data_uri()` in `app/controllers/members.py`)
— a separate image request was blocked in production on its way through the
SSO proxy, while the htmx request gets through. `_avatar_jpeg()` takes the JPEG
the worker's `AvatarFetcher` stored in the avatar folder and otherwise fetches
it live from Nextcloud with the admin login (cached in-process for an hour, a
miss for ten minutes); the avatar settings fall back to `AvatarConfig()`
defaults when the bot config cannot load. `/members/avatar/{username}`
(`member_avatar()`, known users only) serves the same JPEG as a plain URL. Every photo goes
through `to_jpeg()` (`app/services/avatar_fetcher.py`): fully decoded, so a
truncated file falls back to Nextcloud instead of rendering half, turned
upright by its EXIF orientation, transparency laid onto white, re-encoded as
JPEG. The worker writes avatars with `write_atomically()` so the endpoint
never reads a half-written file. The dialog shows it round at the right edge
next to the close button, or not at all when there is none.
Generated stand-ins are never shown: Nextcloud's initials avatar
(`X-NC-IsCustomAvatar: 0`) and authentik's `user_default` picture come back as
`AvatarResult(is_placeholder=True)`, `_fetch_raw_avatar()` keeps looking in the
next source for a real photo, and the worker still stores a placeholder (other
consumers of the folder may expect a file) but records it in
`originals/<user>.placeholder`, which makes `stored_avatar()` return None.
`avatar_data_uri()` is then None — no image, not a placeholder — just like for
users without a Nextcloud account or whose photo failed to load. The `/members`
list shows a 48 px centre-cropped thumbnail (`to_thumbnail()`,
`avatar_thumb_uri()`, cached per file mtime) as a 1em circle before the name,
also as `data:` URI; it only uses the stored file or an earlier live fetch, so
the list never waits for Nextcloud. The worker refreshes avatars on every
iteration (`sleep_minutes`); `avatare.avatar_refresh_seconds` is not used.
Both external API views carry `top`.

Residents of a Top on `/rooms` are every _active_ user with an address, not
only members (`floor_rows()` uses `get_enabled_users()`), so people who are
deliberately not on `/members` — minors from the authentik `Minderjährige`
group — still appear in their flat and stay clickable into the same member
dialog.

The physical room directory is configured statically in the bot-config YAML as
`floor_config`: a floor number -> comma-separated rooms (or a YAML list).
Numeric rooms are Tops, everything else is a shared room ("Viertelsaal").
A room entry may end in an emoji ("Waschküche 🧺"); `parse_floor_config()`
splits it off into `BotConfig.room_emojis` (keyed by the plain name) so the
name itself stays matchable, and `/rooms` plus the API show it next to the
room; a room without one falls back to 🏠 (`ROOM_EMOJI_FALLBACK`). Only the
last whitespace-separated token counts, and only when it is made of symbol
codepoints — "WC 2. OG" and "Top 33" keep their names.
Groups name the rooms they use in a "**Räume:** Viertelsaal, Viertelküche"
section (keywords in `organisation.group_room_keywords`); `Group.update_from_page`
stores them in `Group.rooms` (rebuilt on every parse, like the other lists).
`/rooms` (`app/controllers/rooms.py` + `app/services/rooms.py`) joins both: per
floor it lists every configured room, the members whose Top matches and the
active groups that named it. Tops are private homes, so a Top card only lists
its residents and never a Groups section. The page's two checkboxes
(Gemeinschaftsräume/Privaträume, both checked by default) filter the list down
to shared rooms or Tops; `floor_rows(include_shared=…, include_private=…)`
does the filtering, and a floor whose rooms were all filtered out is left out
entirely (heading included). Only rooms in `floor_config` appear; a group name
is matched case-insensitively and a leading "Top" is ignored. Existing rows
get the new `address`/`top`/`rooms` columns from `_migrate_schema()`, and
existing groups only fill `rooms` when their page is parsed again
(`sync --update-all`).

Groups also carry an emoji: `OCSCollectivePage.emoji` is copied into
`Group.emoji` on every parse (the column has existed since the SQLite rewrite,
so no migration is needed). It prefixes the group's node in the org chart and
its heading in the group dialog, and appears on the group badges (member, role
and room lists) through the optional `emoji` argument of the shared badge
macros.

### Login (OIDC) & API token

`app/auth.py` holds the `AuthMiddleware` (registered in `app/main.py`) and the session helpers; `app/services/oidc.py` is the framework-free OIDC client (discovery + JWKS cached for an hour, authorization-code flow with PKCE, ID token verified with PyJWT against the provider keys — asymmetric algorithms only — plus issuer/audience/expiry/nonce, userinfo merged in, `OIDC__ALLOWED_GROUPS` checked case-insensitively); `app/controllers/auth.py` serves `/auth/login`, `/auth/callback`, `/auth/logout`, `/auth/logged-out` and `/auth/me`. Everything is opt-in via `settings.oidc.enabled` (`OIDC__ISSUER_URL` + `OIDC__CLIENT_ID`); without it the middleware is a no-op and the SSO proxy stays responsible. When enabled, every path except `/health`, `/static/`, `/auth/` and the two self-authenticating dashboard endpoints needs either the session cookie or `API_TOKEN` as bearer: browsers are redirected to `/auth/login?next=…` (which bounces silently through the provider when the user is already signed in there), htmx requests get `401` + `HX-Redirect` to the page in `HX-Current-URL`, everything else a JSON 401. The session is a stateless HMAC-signed cookie (`nb_session`, key from `OIDC__SESSION_SECRET`, else derived from the client secret) holding username/name/email/groups/sub; the login state/nonce/PKCE verifier travel in a 10-minute signed cookie scoped to `/auth`. `current_user(request)` returns that `User` (or the `API_TOKEN_USER` pseudo-user for token requests); `template_context` passes it as `current_user`, which the sidebar shows with a logout link. The redirect URI is built from `PUBLIC_URL` (falling back to the request URL), and `next` only accepts local paths. Note that Ravyn injects its app state into any handler parameter named `state`, so the callback reads the query string directly. `/api/v1/decisions` and `/api/v1/protocols` accept `API_TOKEN` as well as `DASHBOARD_API_TOKEN`.

### External API

`app/controllers/api.py` serves a read-only OpenAPI 3.1 API for other tools and
`app/services/external_api.py` builds its three views from the same data: all
active groups with their emoji, parent group, primary Matrix room and current
members (`/api/v1/groups`), all association users with their current groups
(`/api/v1/members`: the member-filtered users plus everybody in the groups the
user sync loads, so minors are included; each group entry carries its emoji
and each member their `authentik_groups`. `?authentik_group=Mitglieder` keeps
only users in that authentik group, case-insensitively — `Minderjährige` lists
the minors, `authentik_groups` is accepted as an alias), plus the room
directory (`/api/v1/rooms`: every `floor_config` room with its `emoji`, floor,
`kind` community/private, the residents of a Top and the active groups naming
the room with their emoji and coordinators; `?kind=community` lists shared
rooms only, e.g. for a cleaning app, `?kind=private` Tops only).
`rooms_payload()` reuses `floor_rows()` from `app/services/rooms.py`, so it
matches `/rooms`. Only the present is exposed — `Group.active_cached()` plus
its parsed role fields; `GroupRole` and `MemberLeave` history is deliberately
ignored, and retired groups are left out.
`matrix_room` carries the alias of the room derived from the group name
(`#ag-struktur:example.com`, via `matrix_rooms.room_alias()`), stays empty
while Matrix is not configured, and never names one of the extra channels from
the page. The organisation endpoints carry no auth of their own: the login middleware
(or the SSO proxy, without OIDC) guards them, and `API_TOKEN` opens them to
scripts. The
hand-written spec is served at `/api/openapi.json`, and `/api/docs` renders it
in `api_docs.html`. Add new endpoints to both the spec helper and the docs page.

Two further endpoints serve the Treibhaus dashboard (tag "Dashboard API"):
`/api/v1/decisions` (`?limit=1..50&group=&active_only=`) and
`/api/v1/protocols` (`?limit=1..50&group=&include_future=`), built by
`decisions_payload()`/`protocols_payload()` in `external_api.py`. Unlike the
organisation views they require `Authorization: Bearer <DASHBOARD_API_TOKEN>`
(constant-time compare in `_dashboard_auth_error()`; no token configured → 503,
never open), because the dashboard backend calls the bot on its internal
address, bypassing the SSO proxy. Both sort by the parsed _meeting_ date
(`parse_loose_date()`: `YYYY-MM-DD…` or `DD.MM.YYYY…`), never `updated_at`,
with the id / page id as tie-breaker; future protocols are excluded unless
`include_future=true`, with or without a group filter. Text is plain
(`plain_preview()` strips markdown and mentions), links are built from
`PUBLIC_URL` (relative without it) and external links pass only when `https://`.
`source_synced_at` is the end of the worker's last page sync
(`record_sync_time()` in `run_iteration`, stored in `KVState`).

### Protocol versioning & media

Protocol pages are versioned self-contained in the bot database: on every content change during sync, `ProtocolVersion.record()` stores a full markdown snapshot, a unified diff to the previous version and the editing user (Nextcloud `lastUserId`); `app/services/protocol_media.py` copies referenced `.attachments.<id>/` files to the media folder (env var `MEDIA_FOLDER`, default `/data/media`) laid out as `YYYY/MM/DD/<page-id>/attachments/<folder-id>/<name>` (date = protocol date) so old attachments can be pruned by date; `ProtocolMedia` rows hold the metadata, and a pruned file just 404s without being re-downloaded. Both are hooked into `store_pages` and (for backfill) `parse_protocols` and are idempotent. `/protocols/{page_id}/view` (optionally `?version=N`) serves the protocol from `app/controllers/protocol_view.py`: an htmx request (opened from the protocols page or logbook via `hx-get`/`hx-push-url`) gets the popup partial (`partials/protocol_view.html`) swapped into a dialog; any other request (a bookmarked or shared link, opened fresh) gets the same content rendered as a full standalone page (`protocol_page.html`) — both include the shared `partials/protocol_view_body.html`, so every protocol/version is directly linkable. It renders the markdown (`app/services/protocol_render.py`: `::: x :::` callouts, `mention://` links, media links rewritten to `/protocols/{page_id}/media/{folder-id}/{name}`, output sanitized with nh3), lists the version history with per-version diffs and shows each version's raw markdown for manual restoring — the app itself never writes back to Nextcloud. `delete_orphaned_pages` never deletes protocol pages older than 7 days (`PROTOCOL_DELETE_PROTECTION_DAYS`), so protocols that vanish from Nextcloud keep their history here; renames are unaffected since the page_id stays stable.

### i18n

User-facing strings in Python must be wrapped with `_()` (or `_n()`) from `app.settings`; templates get `_`/`_n` passed in explicitly via `app/i18n.py::template_context` (the request language comes from the `lang` cookie or Accept-Language). The gettext catalog is stored in a ContextVar, so per-request switching is thread-safe; `locale.setlocale` is process-global and only set once at startup. After adding/changing strings run `make update_po`, translate in `locales/de/LC_MESSAGES/messages.po`, then `make compile`.

## Tests

Tests run without a database: they mock `bot_config` and patch `store`/`remove`/`fetch` on the models, so the Edgy registry never connects. `tests/conftest.py` resets the class-level caches (`Group._cached_groups`, `NCUserList._cached_users`) between tests. Coverage focuses on markdown parsing (`Group.update_from_page`, `Protocol.extract_decisions`) and the calendar notifier; loaders, mail, and controllers are untested.
