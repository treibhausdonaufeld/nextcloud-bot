from __future__ import annotations

import logging
import re
import threading
import time
import unicodedata
from datetime import timedelta
from typing import Dict, List, Optional

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator

from app.settings import settings
from app.textnorm import plain_name

logger = logging.getLogger(__name__)


# Codepoint categories a token may be made of to count as an emoji: symbols
# (🛋), modifier symbols (skin tones), combining marks (variation selectors)
# and format characters (the zero-width joiner).
_EMOJI_CATEGORIES = {"So", "Sk", "Mn", "Cf"}
_EMOJI_MARKS = {"\ufe0f", "\u200d", "\u20e3"}  # VS16, ZWJ, combining keycap


def _is_emoji_token(token: str) -> bool:
    """Whether a whitespace-separated token is an emoji rather than a word.

    Room names are German words or Top numbers, so a token that contains a
    letter or a plain digit is never taken as the emoji. That keeps "WC 2. OG"
    intact while accepting sequences like "🛠️", "👩‍💻" or "🏳️‍🌈".
    """
    if not token:
        return False

    has_symbol = False
    for char in token:
        if char in _EMOJI_MARKS:
            continue
        category = unicodedata.category(char)
        if category == "So":
            has_symbol = True
        elif category not in _EMOJI_CATEGORIES:
            return False
    return has_symbol


def split_room_emoji(entry: str) -> tuple[str, str]:
    """Split a configured room entry into its name and its emoji.

    The emoji is the trailing whitespace-separated token:
    "Viertelsaal 🗣️" -> ("Viertelsaal", "🗣️"); a plain name simply has no
    emoji. The name keeps its inner spaces ("WC 2. OG").
    """
    name = "" if entry is None else str(entry).strip()
    if not name:
        return "", ""
    head, separator, token = name.rpartition(" ")
    if separator and _is_emoji_token(token):
        return head.strip(), token
    return name, ""


def room_emoji_key(name: str) -> str:
    """Comparison key under which a configured room's emoji is stored.

    Plain name and case only — unlike `rooms.room_key()` it does not fold
    "Top 33" and "33" together, because the room directory looks the emoji up
    with the very spelling (`floor_config`) it was parsed from.
    """
    return plain_name(name or "").strip().casefold()


def _room_entries(value) -> list:
    """The entries of one floor: comma string, YAML list, or a single value."""
    if value is None:
        return []
    if isinstance(value, str):
        return value.split(",")
    if isinstance(value, (list, tuple, set)):
        return list(value)
    return [value]


def parse_floor_config(value) -> tuple[Dict[int, List[str]], Dict[str, str]]:
    """Parse `floor_config` into floor -> room names plus room -> emoji.

    Each room entry may carry a trailing emoji ("Waschküche 🧺"); it is kept
    out of the room name so matching against group pages is unaffected.
    """
    if not value:
        return {}, {}

    if not isinstance(value, dict):
        raise ValueError("floor_config must map floor numbers to room lists")

    floors: Dict[int, List[str]] = {}
    emojis: Dict[str, str] = {}
    for floor, rooms in value.items():
        try:
            floor_number = int(str(floor).strip())
        except (TypeError, ValueError):
            raise ValueError(f"floor_config key {floor!r} is not a number")

        names: List[str] = []
        for raw in _room_entries(rooms):
            name, emoji = split_room_emoji(raw)
            if not name:
                continue
            names.append(name)
            if emoji:
                emojis[room_emoji_key(name)] = emoji
        floors[floor_number] = names

    return floors, emojis


class OrganisationConfig(BaseModel):
    group_prefixes: List[str] = Field(default_factory=lambda: ["AG", "UG", "PG"])
    # Names of the authentik groups that decide who counts as a member of the
    # association. Someone in any of these groups is listed on /members and is
    # the only kind of user invited to a Matrix room; everybody else (e.g. a
    # former member still named on a wiki page) is skipped. Empty falls back
    # to `AUTH__MEMBER_GROUP_NAME`, so existing deployments keep working.
    authentik_group_membership_required: List[str] = Field(default_factory=list)
    # Names of the authentik groups whose members are loaded into the user
    # list even when Nextcloud does not know them (e.g. minors who have no
    # Nextcloud account yet). Everyone outside these groups still has to exist
    # in Nextcloud. An empty list loads Nextcloud users only.
    authentik_user_sync_groups: List[str] = Field(
        default_factory=lambda: ["Mitglieder", "Minderjährige"]
    )
    group_shortname_keywords: List[str] = Field(
        default_factory=lambda: ["schlagwörter", "kurznamen", "shortnames"]
    )
    # Keywords introducing the rooms a group uses, e.g.
    # "**Räume:** Viertelsaal, Viertelküche". The names are matched against
    # `BotConfig.floor_config` (case-insensitively, ignoring a leading "Top").
    group_room_keywords: List[str] = Field(
        default_factory=lambda: ["räume", "raum", "rooms", "room"]
    )
    # Keywords introducing extra Matrix chat groups on a group page, e.g.
    # "Chat-Gruppen: Fragen an AG Struktur, Termine". Each comma-separated
    # name becomes an additional public room next to the group's own one.
    # "chat-gruppen" is the default; "chat-rooms"/"chat-räume" are accepted
    # alternatives. The older names stay recognised so existing wiki pages
    # keep working.
    group_chat_channel_keywords: List[str] = Field(
        default_factory=lambda: [
            "chat-gruppen",
            "chat-gruppe",
            "chatgruppen",
            "chat-rooms",
            "chat-room",
            "chatrooms",
            "chat-räume",
            "chat-raeume",
            "chatraum",
            # Legacy names (kept for backwards compatibility).
            "chat-kanäle",
            "chat-kanaele",
            "chat-kanal",
            "chatkanäle",
            "chat-channels",
            "chat-channel",
        ]
    )
    top_group_name: str = "Koordinationskreis"
    extra_groups: Dict[str, List[str]] = Field(default_factory=dict)
    # Page names that mark an archive: a group page moved below one of them
    # (together with its subpages) counts as dissolved.
    archive_page_names: List[str] = Field(default_factory=lambda: ["archiv", "archive"])
    protocol_subtype_keywords: List[str] = Field(
        default_factory=lambda: ["protocol", "protocols", "protokoll", "protokolle"]
    )

    # where protocol summaries will be posted
    protocol_channel_name: str = "protokolle"

    # template keyword inside protocols
    protocol_template_keyword: str = "# Vorlagen"
    protocol_decision_example_title: str = "Titel in erster Reihe und fett"

    # cooldown time to wait before parsing a protocol
    protocol_cooldown_minutes: int = 60

    # notification settings for protocols
    protocol_max_age_days: int = 30

    decision_title_keywords: List[str] = Field(
        default_factory=lambda: ["entscheidung", "decision", "beschluss", "resolution"]
    )
    decision_valid_until_keywords: List[str] = Field(
        default_factory=lambda: ["gültig bis", "valid until", "befristet auf"]
    )
    decision_objection_keywords: List[str] = Field(
        default_factory=lambda: ["einwände", "objections", "einwand"]
    )

    protocol_person_keywords: List[str] = Field(
        default_factory=lambda: [
            "protokollant",
            "protokollantin",
            "protokoll",
            "protokollant:in",
        ]
    )
    moderation_person_keywords: List[str] = Field(
        default_factory=lambda: [
            "moderation",
            "moderator",
            "moderatorin",
            "moderator:in",
            "moderiert von",
        ]
    )
    participant_person_keywords: List[str] = Field(
        default_factory=lambda: [
            "teilnehmer",
            "teilnehmende",
            "teilnehmerin",
            "teilnehmerinnen",
        ]
    )

    # keywords that introduce the meeting time in the protocol header
    meeting_time_keywords: List[str] = Field(
        default_factory=lambda: [
            "zeit",
            "uhrzeit",
            "beginn",
            "startzeit",
            "time",
            "wann",
        ]
    )
    # keywords that introduce the meeting location in the protocol header
    meeting_location_keywords: List[str] = Field(
        default_factory=lambda: ["ort", "location", "wo", "raum", "treffpunkt"]
    )
    # words signalling an online meeting (matched anywhere in the header block)
    online_meeting_keywords: List[str] = Field(
        default_factory=lambda: [
            "online",
            "zoom",
            "jitsi",
            "bbb",
            "bigbluebutton",
            "video",
            "digital",
            "remote",
            "meet",
        ]
    )
    # words signalling an in-person meeting
    in_person_meeting_keywords: List[str] = Field(
        default_factory=lambda: [
            "präsenz",
            "vor ort",
            "in person",
            "persönlich",
            "real",
            "analog",
        ]
    )

    coordination_person_keywords: List[str] = Field(
        default_factory=lambda: [
            "koordination",
            "koordinator",
            "koordinatorin",
            "koordinator:in",
            "sprecher",
            "sprecherin",
            "sprecher:in",
        ]
    )
    delegate_person_keywords: List[str] = Field(
        default_factory=lambda: ["delegierter", "delegierte"]
    )
    member_person_keywords: List[str] = Field(
        default_factory=lambda: ["mitglied", "mitglieder"]
    )
    # Keywords marking somebody as being on leave ("Karenz"). Recognised both
    # as a section of its own ("**Karenz:** @anna") and inline behind a
    # member's mention ("@anna (Karenz bis 30.06.2026)"). The status is
    # global: whoever is marked on any group page counts as unavailable in
    # every group.
    leave_person_keywords: List[str] = Field(
        default_factory=lambda: [
            "karenz",
            "karenziert",
            "karenzen",
            "beurlaubt",
            "auszeit",
            "sabbatical",
            "abwesend",
            "on leave",
        ]
    )
    # Words introducing the end of a leave ("Karenz bis 30.06.2026"). Without
    # one of them a leave is open-ended and lasts until the marker is removed.
    leave_until_keywords: List[str] = Field(
        default_factory=lambda: ["bis", "until", "till", "endet", "ende"]
    )

    @field_validator("group_prefixes", mode="before")
    def to_upper(cls, v: List[str]) -> List[str]:
        return [prefix.upper() for prefix in v]

    @field_validator("extra_groups", mode="before")
    def to_upper_extra_groups(cls, v: Dict[str, List[str]]) -> Dict[str, List[str]]:
        # convert keys and values to uppercase
        return {k.upper(): [name.upper() for name in vlist] for k, vlist in v.items()}


class AvatarConfig(BaseModel):
    fetch_avatar: bool = True
    avatar_folder: str = "/avatare"
    avatar_refresh_seconds: int = 86400
    avatar_sources: List[str] = Field(
        default_factory=lambda: ["nextcloud", "authentik"]
    )


class DeckChannelMappingItem(BaseModel):
    board_id: int
    channel: str


class DeckReminderConfig(BaseModel):
    enabled: bool = True
    cards_processed_storage: str = "/data/processed_cards.json"
    notify_before_days: int = 3
    remind_after_days: int = 3
    deck_channel_mapping: List[DeckChannelMappingItem] = Field(default_factory=list)


_DURATION_RE = re.compile(
    r"^(?:(?P<w>\d+)w)?(?:(?P<d>\d+)d)?(?:(?P<h>\d+)h)?(?:(?P<m>\d+)m(?:in)?)?$"
)


def parse_duration(value: object) -> timedelta:
    """A lead time from the bot config: "7d", "36h", "2d12h", "1w", "90m".

    A plain number means days, so `notify_before: 7` keeps reading naturally.
    """
    if isinstance(value, timedelta):
        return value
    if isinstance(value, bool):
        raise ValueError(f"Invalid duration: {value!r}")
    if isinstance(value, (int, float)):
        return timedelta(days=value)
    if isinstance(value, str):
        text = value.strip().lower().replace(" ", "")
        if re.fullmatch(r"\d+(?:\.\d+)?", text):
            return timedelta(days=float(text))
        match = _DURATION_RE.fullmatch(text)
        if text and match:
            parts = {k: int(v or 0) for k, v in match.groupdict().items()}
            return timedelta(
                weeks=parts["w"], days=parts["d"], hours=parts["h"], minutes=parts["m"]
            )
    raise ValueError(
        f"Invalid duration {value!r}, expected e.g. '7d', '36h', '2d12h' or '90m'"
    )


def parse_durations(value: object) -> Optional[List[timedelta]]:
    """One lead time or a list of them, deduplicated and longest first."""
    if value is None:
        return None
    items = value if isinstance(value, (list, tuple)) else [value]
    durations = sorted({parse_duration(item) for item in items}, reverse=True)
    if not durations:
        return None
    if any(d <= timedelta(0) for d in durations):
        raise ValueError("Lead times must be positive")
    return durations


class CalendarChannelConfig(BaseModel):
    """One `channel_keywords` entry of the calendar notifier.

    The short form `channel: [kw1, kw2]` is turned into this with only
    `keywords` set, so it inherits the notifier-wide lead time.
    """

    keywords: List[str] = Field(default_factory=list)
    # Room to post to; defaults to the entry's key. Lets several entries
    # (with different lead times) share one channel.
    channel: Optional[str] = None
    # How long before the event the reminder goes out; a list sends one
    # reminder per lead time. None = the notifier's `notify_before`.
    notify_before: Optional[List[timedelta]] = None
    # Adds "please add agenda items until <start - agenda_deadline>".
    agenda_deadline: Optional[timedelta] = None

    @field_validator("keywords", mode="before")
    def lower_keywords(cls, v):
        if isinstance(v, str):
            v = [v]
        return [str(keyword).lower() for keyword in v or []]

    @field_validator("notify_before", mode="before")
    def to_durations(cls, v):
        return parse_durations(v)

    @field_validator("agenda_deadline", mode="before")
    def to_duration(cls, v):
        return None if v is None else parse_duration(v)


class CalendarNotifierConfig(BaseModel):
    caldav_url: Optional[str] = None
    enabled: bool = True
    # Legacy: the lead time used to be the end of the search window. It is
    # still the default when `notify_before` is not set.
    search_end_days: int = 8
    timezone: str = "Europe/Vienna"

    # Default lead time(s) for every channel that doesn't set its own.
    notify_before: Optional[List[timedelta]] = None

    channel_keywords: Dict[str, CalendarChannelConfig] = Field(default_factory=dict)

    # When no channel_keywords entry matches, announce the event in the
    # channel of the group named in its title ("AG Struktur Treffen" ->
    # ag-struktur). Set to false to only notify the mapped channels.
    group_channel_fallback: bool = True
    # Lead time(s) for those group channels; None = `notify_before`.
    group_channel_notify_before: Optional[List[timedelta]] = None

    @field_validator("notify_before", "group_channel_notify_before", mode="before")
    def to_durations(cls, v):
        return parse_durations(v)

    @field_validator("channel_keywords", mode="before")
    def short_form(cls, v):
        if not v:
            return {}
        return {
            name: {"keywords": entry} if isinstance(entry, (list, str)) else entry
            for name, entry in v.items()
        }

    def default_notify_before(self) -> List[timedelta]:
        return self.notify_before or [timedelta(days=self.search_end_days)]

    def all_lead_times(self) -> List[timedelta]:
        leads = list(self.default_notify_before())
        leads += self.group_channel_notify_before or []
        for entry in self.channel_keywords.values():
            leads += entry.notify_before or []
        return leads

    def max_lead_time(self) -> timedelta:
        return max(self.all_lead_times())


class MailerListItem(BaseModel):
    prefix: str = ""
    groups: List[str] = Field(default_factory=list)


class MailerConfig(BaseModel):
    restrict_sender: bool = False
    additional_allowed_senders: List[str] = Field(default_factory=list)
    reply_to_original_sender: bool = True
    send_to_sender: bool = False
    lists: Dict[str, MailerListItem] = Field(default_factory=dict)

    # Address that answers with an overview of every configured list and how
    # many recipients it has, instead of distributing the mail. Senders must
    # be enabled users in the database. Set to "" to disable the overview.
    list_info_address: str = "list@treibhausdonaufeld.at"

    # Domains whose senders are always accepted, without being an entry in
    # the database (for the overview) or in `additional_allowed_senders`
    # (for distribution). Example: ["treibhausdonaufeld.at"].
    allowed_domains: List[str] = Field(default_factory=list)

    # IMAP folder processed mails are moved to so they are not handled again.
    # Empty = use the folder the server flags as \Trash, falling back to
    # "Trash". Set e.g. "INBOX.Trash" for servers with a different layout.
    trash_folder: str = ""

    @field_validator("additional_allowed_senders", mode="before")
    def to_lower(cls, v: List[str]) -> List[str]:
        return [email.lower() for email in v]

    @field_validator("list_info_address", mode="before")
    def info_address_to_lower(cls, v: str) -> str:
        return v.lower() if isinstance(v, str) else v

    @field_validator("allowed_domains", mode="before")
    def normalize_domains(cls, v: List[str]) -> List[str]:
        if not isinstance(v, list):
            return v
        return [domain.strip().lower().lstrip("@") for domain in v if domain.strip()]

    def allows_domain(self, email: str) -> bool:
        """Whether the mail address' domain is on the whitelist."""
        if not email or "@" not in email:
            return False
        domain = email.rsplit("@", 1)[1].lower()
        return domain in self.allowed_domains


class StormAlertConfig(BaseModel):
    """Send a storm warning when the wind forecast exceeds a threshold.

    The forecast is fetched from Open-Meteo (free, no API key) for the
    configured location (Vienna by default). Whenever any hour in the next
    ``forecast_hours`` predicts wind above ``wind_threshold_kmh``, the alarm
    goes out through ``app.services.notify``, which delivers to both Matrix and
    Rocket.Chat while both are configured. Alerts are de-duplicated per local
    day so the message is not re-sent on every worker iteration.
    """

    enabled: bool = True

    # Logical channel the alarm is sent to (see ``app.services.notify``). Falls
    # back to Rocket.Chat / Matrix like every other notification.
    channel: str = "allgemein"

    location_name: str = "Wien"
    latitude: float = 48.2082
    longitude: float = 16.3738

    # Wind speed (km/h) above which a storm warning is raised. The task asks
    # for 45 km/h.
    wind_threshold_kmh: float = 45.0

    # How far into the future the forecast is scanned for storm winds.
    forecast_hours: int = 24

    timezone: str = "Europe/Vienna"


class MailboxItem(BaseModel):
    """A mailbox from the bot config and the people who should access it.

    ``users`` entries may be a Nextcloud uid, an authentik username or a
    display name (see ``NCUserList.resolve_user``); the privileged side is
    applied by the host-side provisioner, not by the bot itself.
    """

    name: str = ""
    users: List[str] = Field(default_factory=list)


class NotifierConfig(BaseModel):
    """Configuration for generic notifications sent via Apprise.

    Logical channel names (the same names used elsewhere, e.g. deck/calendar
    channel mappings) are mapped to one or more Apprise service URLs. When a
    channel has no Apprise targets configured, notifications fall back to the
    legacy Rocket.Chat incoming webhook (``settings.rocketchat``).
    """

    enabled: bool = True

    # Title/source name shown by services that support it (defaults to the
    # bot name from settings when left empty).
    title: str = ""

    # Override the target channel for all notifications (debugging aid,
    # mirrors settings.rocketchat.channel_overwrite).
    channel_overwrite: str = ""

    # Apprise URLs applied to every notification, regardless of channel.
    default_urls: List[str] = Field(default_factory=list)

    # Map a logical channel name to a list of Apprise service URLs.
    channels: Dict[str, List[str]] = Field(default_factory=dict)


class ChatConfig(BaseModel):
    """Matrix space/room organisation configured on the bot-config page.

    The ``chat`` block is optional. When ``root_space`` is empty the structure
    sync is disabled; otherwise the bot creates the root space, the root
    channels and the configured extra spaces, and keeps the group spaces and
    their rooms nested below them.
    """

    # Name of the root space that contains the general channels and every
    # other space. Empty disables the whole structure sync.
    root_space: str = ""

    # General rooms placed directly in the root space.
    root_channels: List[str] = Field(default_factory=list)

    # Invite every member (the same authentik-filtered set as the group rooms)
    # to the root space and to each `root_channels` room. Matrix only lets the
    # bot *invite* foreign users — it cannot join them — so they still accept
    # the invite. Existing membership events are respected: somebody who left
    # or declined is not invited again.
    root_channels_autojoin: bool = False

    # Give every top-level group from the organigram its own space
    # ("AG Haus" -> "AG Haus-space").
    space_per_toplevel_group: bool = False

    # Invite the members of each top-level group (filtered like everywhere
    # else through the authentik member groups) to that group's automatic
    # "<group>-space". Matrix only lets the bot *invite* people, and an
    # existing membership event is respected, so somebody who left or
    # declined is not invited again.
    group_space_autojoin: bool = True

    # Create a room for every group (including subgroups) and place subgroup
    # rooms in the space of their parent group ("UG Mobilität" under
    # "AG Haus-space"). Parent spaces come from `space_per_toplevel_group`
    # or from an `extra_spaces` entry listing the parent.
    room_per_group: bool = False

    # Manually curated spaces: space display name -> regular room names that
    # belong in it. A top-level group listed here does not get an automatic
    # space; its existing group room is placed in the custom space instead.
    extra_spaces: Dict[str, List[str]] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def accept_kebab_case(cls, data):
        """Accept both `root_space` and `root-space` spellings."""
        if not isinstance(data, dict):
            return data
        aliases = {
            "root-space": "root_space",
            "root-channels": "root_channels",
            "root-channels-autojoin": "root_channels_autojoin",
            "space-per-toplevel-group": "space_per_toplevel_group",
            "group-space-autojoin": "group_space_autojoin",
            "room-per-group": "room_per_group",
            "extra-spaces": "extra_spaces",
        }
        return {aliases.get(key, key): value for key, value in data.items()}


class BotConfig(BaseModel):
    # time to sleep between runs in minutes
    sleep_minutes: int = 30

    # no notification during quiet hours (22:00 - 07:00)
    quiet_hours_start: int = 22
    quiet_hours_end: int = 7

    organisation: OrganisationConfig = OrganisationConfig()
    avatare: AvatarConfig = AvatarConfig()
    deck_reminder: DeckReminderConfig = DeckReminderConfig()
    calendar_notifier: CalendarNotifierConfig = CalendarNotifierConfig()
    storm_alert: StormAlertConfig = StormAlertConfig()
    mailer: MailerConfig = MailerConfig()
    # Shared mailboxes (address -> name + people) published as a desired-state
    # file for the host-side mailbox provisioner; see app/services/mailbox_sync.
    mailbox: Dict[str, MailboxItem] = Field(default_factory=dict)
    notifier: NotifierConfig = NotifierConfig()
    chat: ChatConfig = ChatConfig()

    # Physical rooms of the housing project, grouped by floor. Numeric room
    # names are Top numbers (the part after the "/" in a member's address,
    # e.g. "Simone-Veil-Gasse 7/33" -> "33"); anything else is a shared room
    # such as "Viertelsaal". Groups name the rooms they use on their page
    # ("**Räume:** Viertelsaal"), and /rooms builds the directory from this
    # mapping plus those assignments. A room entry may end in an emoji
    # ("Waschküche 🧺"), which is split off into `room_emojis`.
    floor_config: Dict[int, List[str]] = Field(default_factory=dict)

    # Emoji per configured room, split off from `floor_config` entries and
    # keyed by the plain room name. Filled by `split_room_emojis()`; rooms
    # without one are simply missing and fall back to 🏠 in the room directory.
    room_emojis: Dict[str, str] = Field(default_factory=dict)

    data: Dict = {}

    @field_validator("sleep_minutes")
    def sleep_positive(cls, v):
        if v < 0:
            raise ValueError("sleep_minutes must be non-negative")
        return v

    @model_validator(mode="before")
    @classmethod
    def split_room_emojis(cls, data):
        """Move the emoji out of every `floor_config` room into `room_emojis`.

        Runs before field validation, so `split_floor_rooms()` below only ever
        sees plain names. An explicitly supplied `room_emojis` map wins over
        the inline ones.
        """
        if not isinstance(data, dict) or data.get("floor_config") is None:
            return data

        floors, emojis = parse_floor_config(data["floor_config"])
        emojis.update(
            {
                room_emoji_key(name): emoji
                for name, emoji in (data.get("room_emojis") or {}).items()
            }
        )
        return {**data, "floor_config": floors, "room_emojis": emojis}

    @field_validator("floor_config", mode="before")
    @classmethod
    def split_floor_rooms(cls, value):
        """Accept "1,2,3" as well as a YAML list for a floor's rooms.

        The compact comma-separated form is what the config page documents;
        lists work too, so a floor with no numeric Tops stays readable.
        """
        floors, _ = parse_floor_config(value)
        return floors

    @classmethod
    def load_config(cls) -> BotConfig:
        """Load bot configuration from the Nextcloud Collectives configuration page."""
        # Imported here: `app.models.group` imports this module, so importing
        # the models at module level makes the import order decide whether
        # `bot_config` exists yet.
        from app.models.collective_page import CollectivePage

        config_page = CollectivePage.get_from_page_id(
            page_id=settings.nextcloud.configuration_page_id
        )

        raw = config_page.content or ""
        yaml_text = extract_yaml_block(raw)
        if not yaml_text:
            raise ValueError(
                "No YAML configuration block found in the configuration page"
            )

        parsed = yaml.safe_load(yaml_text)
        logger.info("Loaded bot configuration from collectives page %s", config_page.id)

        return cls(**parsed)


def extract_yaml_block(content: str) -> Optional[str]:
    """Extract the first fenced YAML block (``` ... ```) using a regular expression.

    This will match an optional language marker after the opening fence, e.g. ```yaml\n...
    Returns the inner YAML text or None if not found.
    """
    if not content:
        return None

    # Regex: opening fence ```, optional language marker until newline, then capture until closing fence
    m = re.search(r"```(?:[^\n]*\n)?(.*?)```", content, flags=re.DOTALL)
    if not m:
        return None

    yaml_text = m.group(1).strip()
    # replace "\t" with spaces for YAML parsing
    yaml_text = yaml_text.replace("\t", "  ")

    return yaml_text if yaml_text else None


class LazyBotConfig:
    """Lazy loader for BotConfig.

    - Loads on first access.
    - On every access it will attempt to reload from DB with retries.
    - If reload fails, returns last cached value (if any) or raises.
    """

    def __init__(self, retries: int = 3, delay: float = 1.0):
        self._lock = threading.RLock()
        self._cached: Optional[BotConfig] = None
        self._retries = int(retries)
        self._delay = float(delay)

    def reload(self) -> BotConfig:
        last_exc: Exception | None = None
        for attempt in range(1, self._retries + 1):
            try:
                cfg = BotConfig.load_config()
                with self._lock:
                    self._cached = cfg
                logger.debug(
                    "Loaded bot configuration (attempt %d/%d)", attempt, self._retries
                )
                return cfg
            except Exception as exc:
                last_exc = exc
                logger.warning(
                    "Failed to load bot configuration (attempt %d/%d): %s",
                    attempt,
                    self._retries,
                    exc,
                )
                time.sleep(self._delay)
        # all attempts failed
        with self._lock:
            if self._cached is not None:
                logger.warning(
                    "Returning cached bot configuration after %d failed reload attempts",
                    self._retries,
                )
                return self._cached
        # no cached config available -> re-raise last exception
        raise last_exc or RuntimeError("Unknown error loading BotConfig")

    def get(self) -> BotConfig:
        # ensure at least one load happened and attempt to refresh on each access
        with self._lock:
            if self._cached is None:
                return self.reload()

        return self._cached
        # try to reload but don't blow up if reload fails; return cached instead
        # try:
        #     return self.reload()
        # except Exception:
        #     with self._lock:
        #         return self._cached  # type: ignore[return-value]

    def __getattr__(self, name: str):
        cfg = self.get()
        return getattr(cfg, name)

    def __repr__(self) -> str:
        with self._lock:
            return f"<LazyBotConfig cached={'yes' if self._cached else 'no'}>"


# export a module-level instance
bot_config = LazyBotConfig()
