from __future__ import annotations

import json
import math
import os
import sys
from dataclasses import dataclass, field
from logging import getLogger
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

try:  # Python 3.11+
    import tomllib  # type: ignore[attr-defined]
except ModuleNotFoundError:  # pragma: no cover
    try:
        import tomli as tomllib  # type: ignore[no-redef]
    except ModuleNotFoundError:  # pragma: no cover
        tomllib = None  # type: ignore[assignment]


logger = getLogger(__name__)
DEFAULT_NOTIFICATION_EVENTS = frozenset({"new_media", "my_media_download"})
NOTIFICATION_EVENTS = DEFAULT_NOTIFICATION_EVENTS | {"unmatched_media"}
LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
DEFAULT_MAX_ACTION_ATTEMPTS = 3
DEFAULT_FILENAME = "onleiharr.toml"
DEFAULT_CATEGORY_SORT_FIELD = "licence.stockChangedTimestamp"
KEYWORD_MATCH_CONTAINS = "contains"
KEYWORD_MATCH_WORD_START = "word_start"
DEFAULT_KEYWORD_MATCH_MODE = KEYWORD_MATCH_CONTAINS
KEYWORD_MATCH_MODES = frozenset({KEYWORD_MATCH_CONTAINS, KEYWORD_MATCH_WORD_START})


@dataclass
class Credentials:
    username: str | None
    password: str | None
    host: str
    onleihe_name: str | None
    library_name: str | None
    onleihe_id: str | None
    library_id: str | None
    auth_type: str = "upa"
    session_path: Path | None = None


@dataclass
class WatchCategory:
    category_ids: list[str]
    keywords: list[str]
    category_urls: list[str] = field(default_factory=list)
    description: str | None = None
    media_types: list[str] = field(default_factory=list)
    filters: list[dict[str, Any]] = field(default_factory=list)
    sort_field: str = DEFAULT_CATEGORY_SORT_FIELD
    sort_order: str = "DESC"
    thema_codes: list[str] = field(default_factory=list)
    notify_unmatched: bool = True

    @property
    def label(self) -> str:
        return self.description or ",".join((self.category_ids or self.thema_codes)[:2])


@dataclass
class NotificationConfig:
    urls: list[str]
    apprise_config_path: Path | None
    test_notification: bool
    events: frozenset[str] = DEFAULT_NOTIFICATION_EVENTS
    log_level: str = "CRITICAL"
    attach_downloads: bool = True


@dataclass
class GourouConfig:
    bin_dir: Path | None
    adept_dir: Path | None
    download_dir: Path | None
    download_permissions: int | None
    timeout_secs: float
    remove_drm: bool
    remove_drm_ack: str | None
    lendings_poll_interval_secs: float


@dataclass
class GeneralConfig:
    poll_interval_secs: float
    watch_product_ids: list[str]
    watch_categories: list[WatchCategory]
    keyword_match_mode: str = DEFAULT_KEYWORD_MATCH_MODE
    max_action_attempts: int = DEFAULT_MAX_ACTION_ATTEMPTS
    log_level: str = "INFO"


@dataclass
class ExternalAuthConfig:
    auto_login: bool = False
    headless: bool = True
    timeout_secs: float = 120.0
    username: str | None = field(default=None, repr=False)
    password: str | None = field(default=None, repr=False)
    max_login_attempts: int = 5


@dataclass
class AppConfig:
    general: GeneralConfig
    notification: NotificationConfig
    credentials: Credentials
    gourou: GourouConfig
    config_path: Path
    external_auth: ExternalAuthConfig = field(default_factory=ExternalAuthConfig)


class ConfigError(Exception):
    """Raised when configuration loading fails."""


TOP_LEVEL_KEYS = {"general", "watch_categories", "notification", "credentials", "gourou", "external_auth"}
SECTION_KEYS = {
    "general": {"log_level", "max_action_attempts", "poll_interval_secs", "watch_product_ids", "keyword_match_mode"},
    "notification": {"urls", "apprise_config_path", "test_notification", "events", "log_level", "attach_downloads", "email"},
    "credentials": {
        "username",
        "password",
        "host",
        "onleihe_name",
        "library_name",
        "onleihe_id",
        "library_id",
        "auth_type",
        "session_path",
    },
    "gourou": {
        "bin_dir",
        "adept_dir",
        "download_dir",
        "download_permissions",
        "timeout_secs",
        "remove_drm",
        "remove_drm_ack",
        "lendings_poll_interval_secs",
        "lendings_notify",
    },
    "external_auth": {"auto_login", "headless", "timeout_secs", "username", "password", "max_login_attempts"},
}
WATCH_CATEGORY_KEYS = {
    "description",
    "category_ids",
    "category_urls",
    "keywords",
    "notify_unmatched",
    "media_types",
    "filters",
    "sort_field",
}


def default_config_path() -> Path:
    if os.name == "nt":
        base = Path(os.getenv("APPDATA", Path.home() / "AppData" / "Roaming"))
        return base / "onleiharr" / DEFAULT_FILENAME
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "onleiharr" / DEFAULT_FILENAME
    user_path = Path.home() / ".config" / "onleiharr" / DEFAULT_FILENAME
    system_path = Path("/etc/onleiharr") / DEFAULT_FILENAME
    if user_path.exists():
        return user_path
    if system_path.exists():
        return system_path
    return user_path


def ensure_default_config(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(_default_template())
    except Exception:
        path.unlink(missing_ok=True)
        raise


def _default_template() -> str:
    return """# onleiharr configuration

[general]
poll_interval_secs = 300.0
# log_level = "INFO"  # Console and systemd journal
# max_action_attempts = 3
keyword_match_mode = "word_start"
watch_product_ids = [
  "69b3ed6bc56755bf97cb3b9a", # example: magazine/product series
]

[[watch_categories]]
description = "Sachbuch & Ratgeber"
# notify_unmatched = true
category_ids = [
  "65afa17e40246d5939bdbb53",
  "65afa17e40246d5939bdbb54",
]
category_urls = [
  # "https://niedersachsen.onleihe.de/search?categories=%5B%2265afa17e40246d5939bdbb53%22%5D",
]
# sort_field = "licence.stockChangedTimestamp"  # Default: newest stock changes first.
# sort_field = "publicationDate"  # Newest bibliographic publication dates first.
keywords = [
  "keyword fragment one",
  "keyword fragment two",
]

[notification]
# urls = [
#   "tgram://{bot_token}/{chat_id}/?format=html",
#   "pover://{user_key}@{app_token}/?format=html&priority=-1",
# ]
# apprise_config_path = "apprise.yml"
# Use [] to disable media notifications. Add "unmatched_media" for other category titles.
events = ["new_media", "my_media_download"]
# OFF, CRITICAL, ERROR, WARNING, INFO, DEBUG
log_level = "CRITICAL"
# Attach downloaded media to notifications on supported targets.
# Disable this when using public notification relays.
# attach_downloads = true
test_notification = false

[gourou]
# bin_dir = "~/bin"
# adept_dir = "~/.config/adept"
# download_dir = "~/Downloads/Onleiharr"
download_permissions = "0644"
# timeout_secs = 30.0
# remove_drm = false
# remove_drm_ack = "I_UNDERSTAND"
# lendings_poll_interval_secs = 21600.0

[credentials]
host = "niedersachsen.onleihe.de"
onleihe_name = "Onleihe Niedersachsen"
library_name = "Stadtbibliothek Achim"
# onleihe_id = ""
# library_id = ""
auth_type = "upa" # upa or open_id
# session_path = "~/.config/onleiharr/session.json"
username = "your-username"
password = "your-password"
"""


def console_log_level(value: object) -> str:
    level = str(value).strip().upper()
    if level not in LOG_LEVELS:
        raise ConfigError("Invalid general.log_level. Expected DEBUG, INFO, WARNING, ERROR or CRITICAL.")
    return level


def load_config(
    path: Path, env: os._Environ[str] | None = None, *, cli_log_level: str | None = None
) -> AppConfig:
    environ = env if env is not None else os.environ
    data = _read_toml(path)
    _validate_config_shape(data)

    general_section = _section(data, "general")
    notification_section = _section(data, "notification")
    credentials_section = _section(data, "credentials")
    gourou_section = _section(data, "gourou")

    console_level = console_log_level(
        cli_log_level or environ.get("ONLEIHARR_LOG_LEVEL", general_section.get("log_level", "INFO"))
    )
    poll_interval_env = _env_float(environ.get("ONLEIHARR_POLL_INTERVAL"))
    poll_interval = (
        poll_interval_env
        if poll_interval_env is not None
        else float(general_section.get("poll_interval_secs", 300.0))
    )
    max_attempts = general_section.get("max_action_attempts", DEFAULT_MAX_ACTION_ATTEMPTS)
    if type(max_attempts) is not int or max_attempts < 1:
        raise ConfigError("general.max_action_attempts must be a positive integer.")
    keyword_match_mode = str(
        general_section.get("keyword_match_mode", DEFAULT_KEYWORD_MATCH_MODE)
    ).strip()
    if keyword_match_mode not in KEYWORD_MATCH_MODES:
        choices = ", ".join(sorted(KEYWORD_MATCH_MODES))
        raise ConfigError(
            f"Invalid general.keyword_match_mode={keyword_match_mode!r}; expected one of: {choices}."
        )

    watch_product_ids = _dedupe(_env_list(environ.get("ONLEIHARR_WATCH_PRODUCT_IDS"))
                                or _string_list(general_section.get("watch_product_ids")))
    watch_categories = _load_watch_categories(data.get("watch_categories", []))

    apprise_urls = _env_list(environ.get("ONLEIHARR_APPRISE_URLS")) or _string_list(
        notification_section.get("urls")
    )
    apprise_value = environ.get("ONLEIHARR_APPRISE_CONFIG") or notification_section.get(
        "apprise_config_path"
    )
    apprise_path = (
        _resolve_optional_path_value(str(apprise_value), base=path.parent)
        if apprise_value
        else None
    )
    if _optional_str(
        environ.get("ONLEIHARR_EMAIL") or notification_section.get("email")
    ):
        logger.warning(
            "notification.email and ONLEIHARR_EMAIL are unused. Configure email via Apprise URLs."
        )
    events = _notification_events(notification_section, gourou_section, environ)
    log_level = (
        str(
            environ.get(
                "ONLEIHARR_NOTIFICATION_LOG_LEVEL",
                notification_section.get("log_level", "CRITICAL"),
            )
        )
        .strip()
        .upper()
    )
    if log_level not in (*LOG_LEVELS, "OFF"):
        raise ConfigError(
            "Invalid notification.log_level. Expected OFF, CRITICAL, ERROR, WARNING, INFO or DEBUG."
        )

    attach_downloads = notification_section.get("attach_downloads", True)
    override = environ.get("ONLEIHARR_NOTIFICATION_ATTACH_DOWNLOADS")
    if override is not None:
        value = override.strip().lower()
        if value not in {"1", "true", "yes", "on", "0", "false", "no", "off"}:
            raise ConfigError("ONLEIHARR_NOTIFICATION_ATTACH_DOWNLOADS must be a boolean.")
        attach_downloads = _env_bool(value)
    if not isinstance(attach_downloads, bool):
        raise ConfigError("notification.attach_downloads must be a boolean.")

    test_notification_env = environ.get("ONLEIHARR_TEST_NOTIFICATION")
    test_notification = (
        _env_bool(test_notification_env)
        if test_notification_env is not None
        else bool(notification_section.get("test_notification", False))
    )

    credentials = _load_credentials(credentials_section, environ, base=path.parent)
    gourou = _load_gourou(gourou_section, environ, base=path.parent)
    external_auth = _load_external_auth(_section(data, "external_auth"), environ)

    return AppConfig(
        general=GeneralConfig(
            poll_interval_secs=float(poll_interval),
            log_level=console_level,
            watch_product_ids=watch_product_ids,
            watch_categories=watch_categories,
            keyword_match_mode=keyword_match_mode,
            max_action_attempts=max_attempts,
        ),
        notification=NotificationConfig(
            urls=apprise_urls,
            apprise_config_path=apprise_path,
            test_notification=test_notification,
            events=events,
            log_level=log_level,
            attach_downloads=attach_downloads,
        ),
        credentials=credentials,
        gourou=gourou,
        external_auth=external_auth,
        config_path=path,
    )


def _notification_events(
    section: dict[str, Any], gourou: dict[str, Any], environ: os._Environ[str]
) -> frozenset[str]:
    legacy = environ.get("ONLEIHARR_GOUROU_LENDINGS_NOTIFY")
    if legacy is not None or "lendings_notify" in gourou:
        logger.warning(
            "gourou.lendings_notify and ONLEIHARR_GOUROU_LENDINGS_NOTIFY are deprecated. "
            "Use notification.events or ONLEIHARR_NOTIFICATION_EVENTS."
        )
    raw = environ.get("ONLEIHARR_NOTIFICATION_EVENTS")
    if raw is not None:
        events = _env_list(raw)
    elif "events" in section:
        events = section["events"]
    else:
        enabled = (
            _env_bool(legacy)
            if legacy is not None
            else gourou.get("lendings_notify", True)
        )
        return DEFAULT_NOTIFICATION_EVENTS if enabled else frozenset({"new_media"})
    if not isinstance(events, list) or any(
        not isinstance(event, str) or event not in NOTIFICATION_EVENTS
        for event in events
    ):
        raise ConfigError(
            "notification.events must be a list containing only new_media, unmatched_media and my_media_download."
        )
    return frozenset(events)


def _load_credentials(
    section: dict[str, Any], environ: os._Environ[str], *, base: Path
) -> Credentials:
    username = environ.get("ONLEIHARR_USERNAME") or section.get("username")
    password = environ.get("ONLEIHARR_PASSWORD") or section.get("password")
    host = environ.get("ONLEIHARR_HOST") or section.get("host")
    onleihe_name = environ.get("ONLEIHARR_ONLEIHE_NAME") or section.get("onleihe_name")
    library_name = environ.get("ONLEIHARR_LIBRARY_NAME") or section.get("library_name")
    onleihe_id = environ.get("ONLEIHARR_ONLEIHE_ID") or section.get("onleihe_id")
    library_id = environ.get("ONLEIHARR_LIBRARY_ID") or section.get("library_id")
    auth_type = str(environ.get("ONLEIHARR_AUTH_TYPE") or section.get("auth_type") or "upa").casefold()
    session_value = environ.get("ONLEIHARR_SESSION_PATH") or section.get("session_path")

    if auth_type not in {"upa", "open_id"}:
        raise ConfigError("credentials.auth_type must be 'upa' or 'open_id'.")
    if not host:
        raise ConfigError("Credentials incomplete. Set host.")
    if auth_type == "upa" and (not username or not password):
        raise ConfigError("UPA credentials incomplete. Set username/password.")
    if not (onleihe_id or onleihe_name):
        raise ConfigError("Credentials incomplete. Set onleihe_name or onleihe_id.")
    if not (library_id or library_name):
        raise ConfigError("Credentials incomplete. Set library_name or library_id.")

    return Credentials(
        username=str(username) if username else None,
        password=str(password) if password else None,
        host=str(host),
        onleihe_name=_optional_str(onleihe_name),
        library_name=_optional_str(library_name),
        onleihe_id=_optional_str(onleihe_id),
        library_id=_optional_str(library_id),
        auth_type=auth_type,
        session_path=_resolve_optional_path_value(str(session_value), base=base) if session_value else None,
    )


def _load_watch_categories(raw_categories: Any) -> list[WatchCategory]:
    if raw_categories is None:
        return []
    if not isinstance(raw_categories, list):
        raise ConfigError("[[watch_categories]] must be an array of tables.")

    categories: list[WatchCategory] = []
    for index, raw in enumerate(raw_categories, start=1):
        if not isinstance(raw, dict):
            raise ConfigError(f"watch_categories entry {index} must be a table.")
        try:
            categories.append(_load_watch_category(raw, index))
        except ConfigError as exc:
            raise ConfigError(f"watch_categories entry {index}: {exc}") from exc
    return categories


def _load_watch_category(raw: dict[str, Any], index: int) -> WatchCategory:
    category_ids = _string_list(raw.get("category_ids"))
    category_urls = _string_list(raw.get("category_urls"))
    merged_ids, thema_codes = resolve_watch_categories(category_urls, category_ids)
    media_types = _string_list(raw.get("media_types"))
    filters = _dict_list(raw.get("filters"))
    sort_field = _optional_str(raw.get("sort_field", DEFAULT_CATEGORY_SORT_FIELD))
    if sort_field not in (DEFAULT_CATEGORY_SORT_FIELD, "publicationDate"):
        raise ConfigError(
            f'sort_field must be "{DEFAULT_CATEGORY_SORT_FIELD}" or "publicationDate".'
        )
    conflicting_sort = False
    for url in category_urls:
        if urlparse(url).scheme == "http":
            logger.warning("watch_categories entry %d: category URL should use HTTPS.", index)
        options = extract_category_options_from_url(url)
        media_types.extend(options.media_types)
        filters.extend(options.filters)
        if any(value != sort_field for value in options.sort_fields) or any(
            value.lower() not in {"desc", "descending"} for value in options.sort_types
        ):
            conflicting_sort = True
    if conflicting_sort:
        logger.warning(
            "watch_categories entry %d: ignoring conflicting URL sorting (sortField/sortType). "
            "Using %s descending. Set sort_field in this watch to change the field.",
            index, sort_field,
        )
    if thema_codes and any(item.get("field") == "themaCategories.id" for item in filters):
        raise ConfigError("Use categoryId= without additional Thema filters.")
    notify_unmatched = raw.get("notify_unmatched", True)
    if not isinstance(notify_unmatched, bool):
        raise ConfigError("notify_unmatched must be a boolean.")
    keywords = _string_list(raw.get("keywords"))
    if not keywords:
        raise ConfigError("Watch needs at least one keyword.")
    return WatchCategory(
        category_ids=merged_ids,
        thema_codes=thema_codes,
        category_urls=category_urls,
        keywords=keywords,
        notify_unmatched=notify_unmatched,
        description=_optional_str(raw.get("description")),
        media_types=_dedupe(media_types),
        filters=_dedupe_filters(filters),
        sort_field=sort_field,
        sort_order="DESC",
    )


def _validate_config_shape(data: dict[str, Any]) -> None:
    unknown_top_level = sorted(set(data) - TOP_LEVEL_KEYS)
    if unknown_top_level:
        if "watch_product_ids" in unknown_top_level:
            raise ConfigError("watch_product_ids must be configured under [general].")
        raise ConfigError(f"Unknown top-level config keys: {', '.join(unknown_top_level)}")

    for section_name, allowed_keys in SECTION_KEYS.items():
        section = data.get(section_name)
        if section is None:
            continue
        if not isinstance(section, dict):
            raise ConfigError(f"[{section_name}] must be a table.")
        unknown_keys = sorted(set(section) - allowed_keys)
        if unknown_keys:
            raise ConfigError(f"Unknown [{section_name}] config keys: {', '.join(unknown_keys)}")

    raw_categories = data.get("watch_categories")
    if raw_categories is None:
        return
    if not isinstance(raw_categories, list):
        raise ConfigError("[[watch_categories]] must be an array of tables.")
    for index, category in enumerate(raw_categories, start=1):
        if not isinstance(category, dict):
            raise ConfigError(f"watch_categories entry {index} must be a table.")
        unknown_keys = sorted(set(category) - WATCH_CATEGORY_KEYS)
        if unknown_keys:
            if "watch_product_ids" in unknown_keys:
                raise ConfigError(
                    f"watch_product_ids is inside watch_categories entry {index}; "
                    "move it to [general]."
                )
            raise ConfigError(
                f"Unknown watch_categories entry {index} config keys: {', '.join(unknown_keys)}"
            )


@dataclass(frozen=True)
class CategoryUrlOptions:
    media_types: list[str]
    filters: list[dict[str, Any]]
    sort_fields: list[str]
    sort_types: list[str]


FILTER_QUERY_FIELDS = {
    "authors_fullName",
    "language",
    "licence.isAvailable",
    "mediaType",
    "publisher.name",
    "rating.value",
    "themaCategories.id",
}

FILTER_QUERY_ALIASES = {
    "author": "authors_fullName",
    "authors": "authors_fullName",
    "available": "licence.isAvailable",
    "isAvailable": "licence.isAvailable",
    "languages": "language",
    "publisher": "publisher.name",
    "rating": "rating.value",
    "themaCategory": "themaCategories.id",
    "themaCategories": "themaCategories.id",
}


def resolve_watch_categories(
    urls: list[str], category_ids: list[str] | None = None
) -> tuple[list[str], list[str]]:
    """Validate a whole watch, including combinations across URLs."""
    ids = list(category_ids or [])
    codes: list[str] = []
    has_thema_filter = False
    for url in urls:
        try:
            parsed = urlparse(url)
        except ValueError as exc:
            raise ConfigError("Invalid category URL.") from exc
        query = parse_qs(parsed.query, keep_blank_values=True)
        if parsed.scheme not in {"https", "http"} or not parsed.hostname:
            raise ConfigError("Use an HTTP or HTTPS category URL with a host.")
        if "categoryId" in query:
            if "categories" in query or any(
                FILTER_QUERY_ALIASES.get(key, key) == "themaCategories.id" for key in query
            ):
                raise ConfigError("Ambiguous category URL. Use only categoryId=.")
            for value in query["categoryId"]:
                for part in value.split(","):
                    code = part.strip()
                    if not code.isascii() or not code.isalnum():
                        raise ConfigError("Invalid categoryId= code.")
                    codes.append(code)
        elif "categories" in query:
            ids.extend(extract_category_ids_from_url(url))
        else:
            options = extract_category_options_from_url(url)
            if not (options.media_types or options.filters or options.sort_fields):
                raise ConfigError("URL needs a category, supported filters or a sort field.")
            if any(item["field"] == "themaCategories.id" for item in options.filters):
                has_thema_filter = True
    if codes and has_thema_filter:
        raise ConfigError("Use categoryId= without additional Thema filters.")
    if ids and codes:
        raise ConfigError("Use separate watches for categoryId= and category_ids or categories=.")
    if not ids and not codes:
        raise ConfigError("A watch needs category_ids or category_urls with categories= or categoryId=.")
    return _dedupe(ids), _dedupe(codes)


def extract_category_ids_from_url(url: str) -> list[str]:
    query = parse_qs(urlparse(url).query, keep_blank_values=True)
    values = query.get("categories")
    if not values:
        return []
    ids: list[str] = []
    for value in values:
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ConfigError("Invalid categories= JSON in category URL.") from exc
        if not isinstance(parsed, list) or not parsed or not all(
            isinstance(item, str) and item.strip() for item in parsed
        ):
            raise ConfigError("Expected a non-empty list of category IDs in categories=.")
        ids.extend(item.strip() for item in parsed)
    return ids


def extract_category_options_from_url(url: str) -> CategoryUrlOptions:
    query = parse_qs(urlparse(url).query)
    media_types = _split_query_values(query.get("mediaType", []))
    filters = []
    for key, values in query.items():
        field = FILTER_QUERY_ALIASES.get(key, key)
        if key in {"categories", "mediaType", "sortField", "sortType"}:
            continue
        if field not in FILTER_QUERY_FIELDS:
            continue
        clean_values = _split_query_values(values)
        if clean_values:
            filters.append({"field": field, "values": clean_values})
    return CategoryUrlOptions(
        media_types=media_types,
        filters=filters,
        sort_fields=query.get("sortField", []),
        sort_types=query.get("sortType", []),
    )


def _split_query_values(values: list[str]) -> list[str]:
    result: list[str] = []
    for value in values:
        result.extend(part.strip() for part in value.split(",") if part.strip())
    return result


def _load_gourou(section: dict[str, Any], environ: os._Environ[str], *, base: Path) -> GourouConfig:
    timeout = _env_float(environ.get("ONLEIHARR_GOUROU_TIMEOUT"))
    remove_drm_env = environ.get("ONLEIHARR_GOUROU_REMOVE_DRM")
    lendings_poll_interval_env = _env_float(environ.get("ONLEIHARR_GOUROU_LENDINGS_POLL_INTERVAL"))

    return GourouConfig(
        bin_dir=_resolve_optional_path_value(
            environ.get("ONLEIHARR_GOUROU_BIN_DIR") or section.get("bin_dir"),
            base=base,
        ),
        adept_dir=_resolve_optional_path_value(
            environ.get("ONLEIHARR_GOUROU_ADEPT_DIR") or section.get("adept_dir"),
            base=base,
        ),
        download_dir=_resolve_optional_path_value(
            environ.get("ONLEIHARR_GOUROU_DOWNLOAD_DIR") or section.get("download_dir"),
            base=base,
        ),
        download_permissions=_parse_permissions(
            environ.get("ONLEIHARR_GOUROU_DOWNLOAD_PERMISSIONS")
            or section.get("download_permissions")
            or "0644"
        ),
        timeout_secs=float(timeout if timeout is not None else section.get("timeout_secs", 30.0)),
        remove_drm=(
            _env_bool(remove_drm_env)
            if remove_drm_env is not None
            else bool(section.get("remove_drm", False))
        ),
        remove_drm_ack=_optional_str(environ.get("ONLEIHARR_GOUROU_ACK_DRM") or section.get("remove_drm_ack")),
        lendings_poll_interval_secs=float(
            lendings_poll_interval_env
            if lendings_poll_interval_env is not None
            else section.get("lendings_poll_interval_secs", 21600.0)
        ),
    )


def _load_external_auth(
    section: dict[str, Any], environ: os._Environ[str]
) -> ExternalAuthConfig:
    auto_login = section.get("auto_login", False)
    headless = section.get("headless", True)
    timeout_secs = section.get("timeout_secs", 120.0)
    max_login_attempts = section.get("max_login_attempts", 5)

    for key in ("auto_login", "headless"):
        if key in section and not isinstance(section[key], bool):
            raise ConfigError(f"external_auth.{key} must be a boolean.")
    for key in ("username", "password"):
        if key in section and not isinstance(section[key], str):
            raise ConfigError(f"external_auth.{key} must be a string.")
    if (
        type(timeout_secs) not in (int, float)
        or not math.isfinite(timeout_secs)
        or timeout_secs <= 0
    ):
        raise ConfigError(
            "external_auth.timeout_secs must be finite and greater than zero."
        )
    if type(max_login_attempts) is not int or max_login_attempts <= 0:
        raise ConfigError(
            "external_auth.max_login_attempts must be a positive integer."
        )

    username = _optional_str(
        environ.get("ONLEIHARR_EXTERNAL_USERNAME", section.get("username"))
    )
    password = environ.get("ONLEIHARR_EXTERNAL_PASSWORD", section.get("password"))
    password = password if password and password.strip() else None

    # Only the automatic login path needs credentials. An interactive
    # renewal may run outside the environment of the watcher service.
    return ExternalAuthConfig(
        auto_login=auto_login,
        headless=headless,
        timeout_secs=timeout_secs,
        username=username,
        password=password,
        max_login_attempts=max_login_attempts,
    )


def _read_toml(path: Path) -> dict[str, Any]:
    if tomllib is None:
        raise ConfigError("tomllib not available; use Python 3.11+ or install tomli.")
    try:
        with path.open("rb") as fh:
            return tomllib.load(fh)
    except FileNotFoundError as exc:
        raise ConfigError(f"Config file not found: {path}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"Invalid TOML in config file {path}: {exc}") from exc


def _section(data: dict[str, Any], name: str) -> dict[str, Any]:
    value = data.get(name, {})
    if not isinstance(value, dict):
        raise ConfigError(f"[{name}] must be a table.")
    return value


def _string_list(value: Any) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ConfigError("Expected a list of strings.")
    return [str(item).strip() for item in value if str(item).strip()]


def _dict_list(value: Any) -> list[dict[str, Any]]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ConfigError("Expected a list of tables.")
    return [dict(item) for item in value if isinstance(item, dict)]


def _env_list(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [item.strip() for item in raw.split(",") if item.strip()]


def _env_float(raw: str | None) -> float | None:
    if raw is None:
        return None
    try:
        return float(raw)
    except ValueError as exc:
        raise ConfigError(f"Invalid float value: {raw}") from exc


def _env_bool(raw: str | None) -> bool:
    if raw is None:
        return False
    return raw.lower() in {"1", "true", "yes", "on"}


def _dedupe(values: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        if value in seen:
            continue
        seen.add(value)
        result.append(value)
    return result


def _dedupe_filters(filters: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_field: dict[str, list[str]] = {}
    for item in filters:
        field = _optional_str(item.get("field"))
        values = _string_list(item.get("values"))
        if not field or not values:
            continue
        existing = by_field.setdefault(field, [])
        for value in values:
            if value not in existing:
                existing.append(value)
    return [{"field": field, "values": values} for field, values in by_field.items()]


def _parse_permissions(value: str | int | None) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ConfigError("Invalid download_permissions value; expected octal string like 0644.")
    if isinstance(value, int):
        if value <= 0o777:
            return value
        if value <= 777:
            return int(str(value), 8)
        raise ConfigError("Invalid download_permissions value; use 0644/0o644 or an integer <= 0o777.")
    raw = str(value).strip()
    if not raw:
        return None
    try:
        return int(raw, 8)
    except ValueError as exc:
        raise ConfigError("Invalid download_permissions value; use octal like 0644 or 0o644.") from exc


def _resolve_optional_path_value(value: str | Path | None, base: Path) -> Path | None:
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    candidate = Path(raw).expanduser()
    return candidate if candidate.is_absolute() else (base / candidate)


def _optional_str(value: Any) -> str | None:
    if value is None:
        return None
    raw = str(value).strip()
    return raw or None
