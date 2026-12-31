from __future__ import annotations

import argparse
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
import unicodedata
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Iterable
from typing import Literal
from urllib.parse import parse_qs, urlparse

import apprise

from onleiharr._vendor.onleihe import (
    MediaItem,
    OnleiheAPIError,
    OnleiheAuthError,
    OnleiheClient,
    OnleiheNotFoundError,
    ProductDetails,
    SessionState,
)
from onleiharr.auth import (
    default_session_path,
    external_login_automated,
    external_login_browser,
    external_login_manual,
    load_session,
    save_session,
)
from onleiharr.config import (
    AppConfig,
    ConfigError,
    DEFAULT_CATEGORY_SORT_FIELD,
    DEFAULT_KEYWORD_MATCH_MODE,
    DEFAULT_MAX_ACTION_ATTEMPTS,
    KEYWORD_MATCH_CONTAINS,
    KEYWORD_MATCH_WORD_START,
    LOG_LEVELS,
    WatchCategory,
    console_log_level,
    default_config_path,
    load_config,
)
from onleiharr.gourou import GourouClient, GourouError
from onleiharr.notifications import (
    build_apprise,
    display_title,
    external_auth_message,
    forward_logs,
    notify,
    send_notification,
)
from onleiharr.wizard import run_first_start_wizard

logger = logging.getLogger(__name__)

MAX_LOAN_CHECKS = 3
DRM_ACK_TOKEN = "I_UNDERSTAND"
# Catalogue titles sometimes use a spacing accent for an apostrophe, as in c´t.
KEYWORD_APOSTROPHES = str.maketrans(dict.fromkeys("´`’‘ʼ′", "'"))
PRODUCT_ID_RE = re.compile(r"^[0-9a-fA-F]{24}$")


@dataclass(frozen=True)
class WatchedMedia:
    product_id: str
    title: str
    url: str
    media_type: str | None
    authors: tuple[str, ...]
    subtitle: str | None
    publication_date: str | None
    available: bool
    availability_text: str | None
    acsm_url: str | None
    source: str
    keyword_required: bool
    keyword_matched: bool
    cover_url: str | None = None
    last_in_stock: datetime | None = None


@dataclass(frozen=True)
class WatchSummary:
    label: str
    total: int
    matched: int | None = None


@dataclass(frozen=True)
class WatchPollResult:
    media: list[WatchedMedia]
    errors: int = 0
    successful_sources: frozenset[str] = field(default_factory=frozenset)
    unmatched: list[WatchedMedia] = field(default_factory=list)
    newest_stock: dict[str, datetime] = field(default_factory=dict)
    summaries: dict[str, WatchSummary] = field(default_factory=dict)
    silent_unmatched: list[WatchedMedia] = field(default_factory=list)


@dataclass(frozen=True)
class CategoryWatchResult:
    media: list[WatchedMedia]
    total: int
    unmatched: list[WatchedMedia] = field(default_factory=list)
    newest_stock: datetime | None = None


class MaintenanceDetectedError(OnleiheAPIError):
    """Raised when an operation fails while Onleihe maintenance is active."""


def load_version() -> str:
    try:
        from importlib.metadata import version as metadata_version

        return metadata_version("onleiharr")
    except Exception:
        return "0.0.0"


def install_user_systemd(config_path: Path) -> None:
    systemctl = shutil.which("systemctl")
    if not systemctl:
        raise ConfigError("systemctl not found; cannot install user systemd unit")

    unit_dir = Path.home() / ".config" / "systemd" / "user"
    unit_dir.mkdir(parents=True, exist_ok=True)
    unit_path = unit_dir / "onleiharr.service"

    executable = shutil.which("onleiharr") or "%h/.local/bin/onleiharr"
    unit_content = """[Unit]
Description=Onleiharr (user)
After=network.target

[Service]
Type=simple
ExecStart={exec_start}
Restart=on-failure
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=default.target
""".format(exec_start=f"{executable} -c {config_path} watch")

    unit_path.write_text(unit_content, encoding="utf-8")

    logger.info("Installed user unit at %s", unit_path)
    try:
        subprocess.run([systemctl, "--user", "is-active", "default.target"], check=True, capture_output=True)
    except subprocess.CalledProcessError:
        logger.warning("User systemd may be inactive. Consider: loginctl enable-linger $USER")

    logger.info("Next steps:")
    logger.info("  systemctl --user daemon-reload")
    logger.info("  systemctl --user enable --now onleiharr")
    logger.info("  journalctl --user -u onleiharr -f")


def _add_common_options(parser: argparse.ArgumentParser, *, suppress_defaults: bool = False) -> None:
    default = argparse.SUPPRESS if suppress_defaults else None
    parser.add_argument(
        "-c",
        "--config",
        dest="config_path",
        type=Path,
        default=default,
        help="Path to onleiharr.toml",
    )
    parser.add_argument(
        "--log-level",
        dest="log_level",
        choices=LOG_LEVELS,
        default=argparse.SUPPRESS if suppress_defaults else None,
        help="Console and journal logging level (overrides ONLEIHARR_LOG_LEVEL and general.log_level)",
    )
    parser.add_argument("--version", action="version", version=load_version())


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Onleiharr watcher and auto-renter")
    _add_common_options(parser)
    parser.add_argument(
        "--install-as-user-systemd",
        action="store_true",
        dest="install_user_systemd",
        help="Install a user-mode systemd unit for onleiharr",
    )
    parser.add_argument(
        "--init-config",
        action="store_true",
        dest="init_config",
        help="Run the first-start configuration wizard",
    )
    parser.add_argument(
        "--no-wizard",
        action="store_true",
        dest="no_wizard",
        help="Do not start the interactive wizard when the config is missing",
    )
    parser.add_argument("--once", action="store_true", help="Run a single poll iteration and exit")
    parser.add_argument(
        "--login",
        action="store_true",
        dest="external_login",
        help="Authorize an external-library login and update its local session",
    )
    parser.add_argument(
        "--login-browser",
        action="store_true",
        help="Use a managed local browser for --login instead of the SSH-friendly manual flow",
    )
    parser.add_argument("--interval", type=float, dest="interval", help="Override poll interval in seconds")
    parser.add_argument(
        "--test-notification",
        action="store_true",
        dest="test_notification",
        help="Force a notification test on startup",
    )

    subparsers = parser.add_subparsers(dest="command")
    watch_parser = subparsers.add_parser("watch", help="Run the Onleiharr watcher")
    _add_common_options(watch_parser, suppress_defaults=True)
    watch_parser.add_argument(
        "--once",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Run a single poll iteration and exit",
    )
    watch_parser.add_argument(
        "--interval",
        type=float,
        dest="interval",
        default=argparse.SUPPRESS,
        help="Override poll interval in seconds",
    )
    watch_parser.add_argument(
        "--test-notification",
        action="store_true",
        dest="test_notification",
        default=argparse.SUPPRESS,
        help="Force a notification test on startup",
    )

    download_parser = subparsers.add_parser("download", help="Download one Onleihe medium")
    _add_common_options(download_parser, suppress_defaults=True)
    download_parser.add_argument("target", help="Onleihe product ID or product URL")

    return parser


def _http_request_level(record: logging.LogRecord) -> bool:
    if record.levelno == logging.INFO and str(record.msg).startswith("HTTP Request:"):
        record.levelno = logging.DEBUG
        record.levelname = "DEBUG"
    return True


def setup_logging(level: str) -> logging.StreamHandler:
    format_string = (
        "%(levelname)s %(name)s: %(message)s"
        if os.getenv("JOURNAL_STREAM") or os.getenv("INVOCATION_ID")
        else "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
    )
    # httpx2 emits request URLs at INFO. Keep them out of normal journal output.
    logging.getLogger("httpx2").addFilter(_http_request_level)
    console = logging.StreamHandler()
    console.setLevel(level)
    logging.basicConfig(level=level, format=format_string, handlers=[console])
    return console


def resolve_config_path(args: argparse.Namespace) -> Path:
    if args.config_path:
        return args.config_path
    env_path = os.getenv("ONLEIHARR_CONFIG")
    if env_path:
        return Path(env_path)
    return default_config_path()


def print_setup_instructions(path: Path) -> None:
    command = f"onleiharr -c {shlex.quote(str(path))}"
    print(
        f"Config written to {path}\n\n"
        "Next steps:\n"
        f"  {command} watch --once\n"
        f"  {command} --install-as-user-systemd\n"
        "  systemctl --user daemon-reload\n"
        "  systemctl --user enable --now onleiharr\n"
        "  journalctl --user -u onleiharr -f"
    )


def ensure_config_or_exit(path: Path, *, allow_wizard: bool = True) -> None:
    if path.exists():
        return
    if allow_wizard and sys.stdin.isatty() and sys.stdout.isatty():
        try:
            created = run_first_start_wizard(path, version=load_version())
        except KeyboardInterrupt:
            logger.info("Wizard interrupted; no config written.")
            sys.exit(1)
        if created:
            print_setup_instructions(path)
            return
        logger.info("Wizard cancelled; no config written.")
        sys.exit(1)
    logger.error(
        "Config file not found at %s. Run 'onleiharr --init-config%s' in an interactive terminal.",
        path,
        f" -c {path}" if path else "",
    )
    sys.exit(1)


def confirm_config_overwrite(path: Path) -> bool:
    logger.warning("Config already exists at %s.", path)
    answer = input(f"Overwrite and create a new config at {path}? [y/N]: ").strip().casefold()
    return answer in {"y", "yes", "j", "ja"}


def confirm_invalid_config_delete(path: Path, exc: ConfigError) -> bool:
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return False

    logger.error("Configuration error in %s: %s", path, exc)
    logger.error(
        "If this config was migrated from an older v2-compatible Onleiharr release, "
        "remove it and create a new v3 config. The old config format is not compatible."
    )
    answer = input(f"Delete invalid config at {path} and create a new one? [y/N]: ").strip().casefold()
    return answer in {"y", "yes", "j", "ja"}


def recover_invalid_config_or_exit(path: Path, exc: ConfigError, *, allow_wizard: bool) -> bool:
    if not allow_wizard or not confirm_invalid_config_delete(path, exc):
        return False
    try:
        path.unlink()
    except OSError as unlink_exc:
        logger.error("Failed to delete invalid config at %s: %s", path, unlink_exc)
        return False
    logger.info("Deleted invalid config at %s.", path)
    ensure_config_or_exit(path, allow_wizard=allow_wizard)
    return True


def matches_filter(
    media: WatchedMedia | MediaItem,
    filters: Iterable[str],
    *,
    mode: str = DEFAULT_KEYWORD_MATCH_MODE,
) -> bool:
    fields = [
        getattr(media, "title", None),
        getattr(media, "subtitle", None),
        " ".join(getattr(media, "authors", []) or []),
    ]
    entries = [entry.translate(KEYWORD_APOSTROPHES) for entry in filters if entry]
    values = (str(value).translate(KEYWORD_APOSTROPHES) for value in fields if value)
    if mode == KEYWORD_MATCH_CONTAINS:
        haystack = " ".join(values).lower()
        return any(entry.lower() in haystack for entry in entries)
    if mode != KEYWORD_MATCH_WORD_START:
        raise ValueError(f"Unsupported keyword match mode: {mode}")

    keywords = [entry.casefold() for entry in entries]
    for value in values:
        haystack = value.casefold()
        for keyword in keywords:
            start = haystack.find(keyword)
            while start >= 0:
                if start == 0 or not _is_keyword_word_character(haystack[start - 1]):
                    return True
                start = haystack.find(keyword, start + 1)
    return False


def _is_keyword_word_character(character: str) -> bool:
    return character.isalnum() or unicodedata.category(character).startswith("M")


def create_onleihe_client(config: AppConfig) -> OnleiheClient:
    session_callback = None
    if config.credentials.auth_type == "open_id":
        session_path = config.credentials.session_path or default_session_path(config.config_path)

        def session_callback(session: SessionState) -> None:
            save_session(session_path, session)

    return OnleiheClient(
        host=config.credentials.host,
        onleihe_id=config.credentials.onleihe_id,
        onleihe_name=config.credentials.onleihe_name,
        library_id=config.credentials.library_id,
        library_name=config.credentials.library_name,
        session_callback=session_callback,
    )


def _automatic_login(client: OnleiheClient, config: AppConfig) -> None:
    settings = config.external_auth
    if not settings.username or not settings.password:
        raise ConfigError("Automatic login requires library credentials.")
    external_login_automated(
        client,
        username=settings.username,
        password=settings.password,
        headless=settings.headless,
        timeout_secs=settings.timeout_secs,
    )


def _login_limit_error(limit: int) -> OnleiheAuthError:
    return OnleiheAuthError(
        f"OIDC automated login failed after {limit} attempts. "
        "Check your credentials and the availability of the library login service."
    )


def _refresh_session(client: OnleiheClient, config: AppConfig) -> None:
    path = config.credentials.session_path or default_session_path(config.config_path)
    client.session = load_session(path)
    client.onleihe_id = client.session.onleihe_id or client.onleihe_id
    client.library_id = client.session.library_id or client.library_id
    client.refresh()


def login(client: OnleiheClient, config: AppConfig) -> None:
    if config.credentials.auth_type == "open_id":
        try:
            _refresh_session(client, config)
        except OnleiheAuthError:
            if not config.external_auth.auto_login:
                raise
            _automatic_login(client, config)
        return
    client.login(
        config.credentials.username,
        config.credentials.password,
        onleihe_id=config.credentials.onleihe_id,
        onleihe_name=config.credentials.onleihe_name,
        library_id=config.credentials.library_id,
        library_name=config.credentials.library_name,
    )


def recover_authentication(
    client: OnleiheClient,
    config: AppConfig,
    *,
    failed_operation: str,
    login_attempts: int,
) -> int | None:
    if config.credentials.auth_type == "upa":
        if login_attempts >= 1:
            return None
        logger.warning(
            "Onleihe authentication expired during %s; attempting a fresh UPA login.",
            failed_operation,
        )
        login(client, config)
        logger.info("Onleihe UPA login recovered; retrying the poll cycle.")
        return 1
    if config.credentials.auth_type != "open_id" or not config.external_auth.auto_login:
        return None
    max_attempts = config.external_auth.max_login_attempts
    if login_attempts >= max_attempts:
        raise _login_limit_error(max_attempts) from None
    logger.warning(
        "Onleihe authentication expired during %s; attempting automated OIDC login.",
        failed_operation,
    )
    attempts = login_attempts
    while attempts < max_attempts:
        try:
            _automatic_login(client, config)
        except OnleiheAPIError as exc:
            if suspend_if_maintenance_active(
                client, config.general.poll_interval_secs, failed_operation=failed_operation
            ):
                continue
            if not isinstance(exc, OnleiheAuthError):
                raise
            attempts += 1
            if attempts >= max_attempts:
                break
            logger.error(
                "Automated OIDC login failed during %s (attempt %d/%d)",
                failed_operation,
                attempts,
                max_attempts,
            )
        else:
            logger.info("Onleihe OIDC login recovered; retrying the poll cycle.")
            return attempts + 1
    raise _login_limit_error(max_attempts) from None


def media_from_item(
    item: MediaItem,
    *,
    host: str,
    source: str,
    keyword_required: bool,
    keyword_matched: bool,
) -> WatchedMedia | None:
    product_id = item.product_id or item.id
    if not product_id:
        return None
    title = item.title or product_id
    availability = item.availability or {}
    availability_count = availability.get("availability", 0)
    if not isinstance(availability_count, int):
        availability_count = 0
    available = bool(availability.get("isAvailable") or availability_count > 0)
    availability_text = availability.get("availabilityDate") or availability.get("expectedAvailableAt")
    return WatchedMedia(
        product_id=str(product_id),
        title=title,
        url=f"https://{host}/mymedia/mediadetail?productId={product_id}",
        media_type=item.media_type,
        authors=tuple(item.authors),
        subtitle=item.subtitle,
        publication_date=item.publication_date,
        available=available,
        availability_text=str(availability_text) if availability_text else None,
        acsm_url=item.acsm_url,
        source=source,
        keyword_required=keyword_required,
        keyword_matched=keyword_matched,
        cover_url=item.cover_url,
        last_in_stock=item.last_in_stock,
    )


def raw_product(product: ProductDetails) -> dict[str, object]:
    raw = product.raw.get("product")
    return raw if isinstance(raw, dict) else {}


def product_is_container(product: ProductDetails) -> bool:
    raw = raw_product(product)
    return raw.get("isContainer") is True or bool(product.included_media)


def product_container_ids(product: ProductDetails) -> list[str]:
    container_ids = raw_product(product).get("containerIds", [])
    if not isinstance(container_ids, list):
        return []
    return [str(container_id) for container_id in container_ids if container_id]


def product_label(product: ProductDetails) -> str:
    return (
        " ".join(part for part in [product.title, product.subtitle] if part)
        or product.product_id
        or product.id
        or "unknown"
    )


def normalize_product_watch_ids(client: OnleiheClient, product_ids: list[str]) -> list[str]:
    normalized: list[str] = []
    seen: set[str] = set()

    def add(product_id: str) -> None:
        if product_id in seen:
            return
        seen.add(product_id)
        normalized.append(product_id)

    for product_id in product_ids:
        try:
            product = client.get_product(product_id, include_user_context=False)
        except OnleiheNotFoundError as exc:
            logger.error(
                "Product watch %s does not exist in the Onleihe API; disabling this watch target: %s",
                product_id,
                exc,
            )
            continue
        except OnleiheAPIError:
            raise
        except Exception as exc:
            logger.exception(
                "Failed to resolve product watch %s during startup; keeping original id: %s",
                product_id,
                exc,
            )
            add(product_id)
            continue

        resolved_id = product.product_id or product.id or product_id
        if product_is_container(product):
            if resolved_id != product_id:
                logger.info("Product watch %s resolves to container %s.", product_id, resolved_id)
            add(str(resolved_id))
            continue

        container_ids = product_container_ids(product)
        if container_ids:
            logger.info(
                "Product watch %s is issue \"%s\"; watching container id(s) instead: %s",
                product_id,
                product_label(product),
                ", ".join(container_ids),
            )
            for container_id in container_ids:
                add(container_id)
            continue

        logger.warning(
            "Product watch %s is a single product without container ids; only this medium will be watched.",
            product_id,
        )
        add(product_id)

    if len(normalized) < len(product_ids):
        logger.info(
            "Deduplicated product watches from %d configured ids to %d effective ids.",
            len(product_ids),
            len(normalized),
        )
    return normalized


def fetch_product_watch_media(
    client: OnleiheClient, product_id: str
) -> tuple[str, list[WatchedMedia]]:
    product = client.get_product(product_id, include_user_context=False)
    items = product.included_media
    if not items:
        container_ids = product_container_ids(product)
        if container_ids:
            items = []
            for container_id in container_ids:
                container = client.get_product(container_id, include_user_context=False)
                container_items = container.included_media
                if not container_items and product_is_container(container):
                    raise OnleiheAPIError(
                        f"Product watch {product_id} resolved to container {container_id}, "
                        "but its product details contained no included media"
                    )
                items.extend(container_items or [container])
            logger.debug(
                "Resolved product watch %s through %d container ids to %d media items",
                product_id,
                len(container_ids),
                len(items),
            )
    if not items:
        if product_is_container(product):
            raise OnleiheAPIError(
                f"Product watch {product_id} is a container, but its product details "
                "contained no included media"
            )
        logger.warning(
            "Product watch %s is a single product without container ids; only this medium will be watched.",
            product_id,
        )
        items = [product]
    media: list[WatchedMedia] = []
    for item in items:
        converted = media_from_item(
            item,
            host=client.host,
            source=f"product:{product_id}",
            keyword_required=False,
            keyword_matched=True,
        )
        if converted:
            media.append(converted)
    return product_label(product), media


def fetch_category_watch_media(
    client: OnleiheClient,
    watch: WatchCategory,
    *,
    source: str | None = None,
    keyword_match_mode: str = DEFAULT_KEYWORD_MATCH_MODE,
) -> CategoryWatchResult:
    sort = [{"field": watch.sort_field, "order": watch.sort_order}]
    post_filters: list[dict[str, object]] = []
    if watch.media_types:
        post_filters.append({"field": "mediaType", "values": watch.media_types})
    post_filters.extend(watch.filters)
    if watch.thema_codes:
        result = client.search_thema_categories(
            watch.thema_codes, sort=sort, post_filters=merge_filters(post_filters)
        )
    else:
        body = client.build_category_search_body(watch.category_ids, sort=sort)
        filters = [*body.get("postFilters", []), *post_filters]
        if filters:
            body["postFilters"] = merge_filters(filters)
        result = client.search_media(raw_body=body, require_login=False)
    media: list[WatchedMedia] = []
    unmatched: list[WatchedMedia] = []
    source = source or f"category:{watch.label}"
    total = len(result.items)
    for item in result.items:
        keyword_matched = matches_filter(item, watch.keywords, mode=keyword_match_mode)
        converted = media_from_item(
            item,
            host=client.host,
            source=source,
            keyword_required=True,
            keyword_matched=keyword_matched,
        )
        if converted:
            if keyword_matched:
                media.append(converted)
            else:
                unmatched.append(converted)
    # The first page sets the baseline even when none of its titles match.
    newest_stock = None
    if watch.sort_field == DEFAULT_CATEGORY_SORT_FIELD:
        newest_stock = max(
            (item.last_in_stock for item in result.items if item.last_in_stock is not None),
            default=None,
        )
    return CategoryWatchResult(
        media=media, total=total, unmatched=unmatched, newest_stock=newest_stock
    )


def merge_filters(filters: list[dict[str, object]]) -> list[dict[str, object]]:
    by_field: dict[str, dict[str, object]] = {}
    for item in filters:
        field = item.get("field")
        values = item.get("values")
        if not isinstance(field, str) or not isinstance(values, list):
            continue
        merged = by_field.setdefault(field, {"values": []})
        target = merged["values"]
        if not isinstance(target, list):
            continue
        if "type" in item and "type" not in merged:
            merged["type"] = item["type"]
        if "operator" in item and "operator" not in merged:
            merged["operator"] = item["operator"]
        for value in values:
            value_str = str(value)
            if value_str not in target:
                target.append(value_str)
    result = []
    for field, item in by_field.items():
        values = item["values"]
        if not isinstance(values, list):
            continue
        merged_filter = {"field": field, "values": values}
        if len(values) > 1:
            merged_filter["type"] = str(item.get("type") or "TERMS")
            merged_filter["operator"] = str(item.get("operator") or "OR")
        else:
            if "type" in item:
                merged_filter["type"] = str(item["type"])
            if "operator" in item:
                merged_filter["operator"] = str(item["operator"])
        result.append(merged_filter)
    return result


def fetch_all_watched_media(
    client: OnleiheClient,
    config: AppConfig,
) -> WatchPollResult:
    media: list[WatchedMedia] = []
    unmatched: list[WatchedMedia] = []
    errors = 0
    successful_sources: set[str] = set()
    newest_stock: dict[str, datetime] = {}
    summaries: dict[str, WatchSummary] = {}
    silent_unmatched: list[WatchedMedia] = []
    for product_id in config.general.watch_product_ids:
        source = f"product:{product_id}"
        try:
            title, product_media = fetch_product_watch_media(client, product_id)
            successful_sources.add(source)
            summaries[source] = WatchSummary(title, len(product_media))
            media.extend(product_media)
        except OnleiheNotFoundError as exc:
            errors += 1
            logger.warning(
                "Product watch %s not found; skipping this poll: %s", product_id, exc
            )
        except OnleiheAuthError:
            raise
        except Exception as exc:
            errors += 1
            logger.exception("Failed to fetch product watch %s: %s", product_id, exc)
    for index, watch in enumerate(config.general.watch_categories):
        label = watch.label
        source = f"category:{index}:{label}"
        try:
            category_result = fetch_category_watch_media(
                client,
                watch,
                source=source,
                keyword_match_mode=getattr(
                    config.general,
                    "keyword_match_mode",
                    DEFAULT_KEYWORD_MATCH_MODE,
                ),
            )
            successful_sources.add(source)
            summaries[source] = WatchSummary(label, category_result.total, len(category_result.media))
            if category_result.newest_stock is not None:
                newest_stock[source] = category_result.newest_stock
            media.extend(category_result.media)
            if watch.notify_unmatched and "unmatched_media" in config.notification.events:
                unmatched.extend(category_result.unmatched)
            else:
                silent_unmatched.extend(category_result.unmatched)
        except OnleiheAuthError:
            raise
        except Exception as exc:
            errors += 1
            logger.exception("Failed to fetch category watch %s: %s", watch.label, exc)
    return WatchPollResult(
        media=media,
        errors=errors,
        successful_sources=frozenset(successful_sources),
        unmatched=unmatched,
        newest_stock=newest_stock,
        summaries=summaries,
        silent_unmatched=silent_unmatched,
    )


def download_acsm_with_gourou(
    *,
    product_id: str,
    title: str,
    acsm_url: str | None,
    client: OnleiheClient,
    gourou_client: GourouClient | None,
) -> tuple[bool, Path | None]:
    if gourou_client is None:
        logger.debug("Gourou download disabled; skipping '%s'.", title)
        return False, None
    if not acsm_url:
        logger.warning("No ACSM URL found for '%s'; download skipped.", title)
        return False, None

    try:
        logger.info("Fetching ACSM for '%s'...", title)
        acsm_content = client.download_acsm(acsm_url)
        if not acsm_content:
            logger.error("Failed to download ACSM for '%s'.", title)
            return False, None

        fd, tmp_path = tempfile.mkstemp(prefix=f"onleiharr_{product_id}_", suffix=".acsm")
        os.close(fd)
        acsm_path = Path(tmp_path)
        acsm_path.write_bytes(acsm_content)

        cleanup = False
        try:
            result = gourou_client.download_acsm(acsm_path, notify=False)
            cleanup = True
            if not result.output_path or not result.output_path.exists():
                logger.warning("acsmdownloader finished without a usable output path. Will retry later.")
                return False, None
            if gourou_client.config.remove_drm and result.output_path.suffix.lower() in {".pdf", ".epub"}:
                try:
                    gourou_client.remove_drm(result.output_path)
                    logger.info("DRM removed for %s.", result.output_path)
                except GourouError as exc:
                    logger.error("DRM removal failed for %s: %s", result.output_path, exc)
            if gourou_client.config.download_permissions is not None:
                result.output_path.chmod(gourou_client.config.download_permissions)
            logger.info("Downloaded media to %s.", result.output_path)
            return True, result.output_path
        except GourouError as exc:
            logger.error("Gourou download failed for '%s': %s", title, exc)
            return False, None
        finally:
            if cleanup:
                try:
                    acsm_path.unlink()
                except OSError:
                    logger.debug("Failed to remove ACSM file %s.", acsm_path, exc_info=True)
            else:
                logger.info("Keeping ACSM file for debugging: %s", acsm_path)
    except OnleiheAuthError:
        raise
    except Exception as exc:
        logger.exception("Unexpected error during download for '%s': %s", title, exc)
        return False, None


def run_startup_checks(config: AppConfig) -> None:
    if config.gourou.remove_drm:
        if config.gourou.remove_drm_ack != DRM_ACK_TOKEN:
            logger.warning(
                "DRM removal requested but not acknowledged; set gourou.remove_drm_ack or "
                "ONLEIHARR_GOUROU_ACK_DRM to '%s'. Disabling DRM removal.",
                DRM_ACK_TOKEN,
            )
            config.gourou.remove_drm = False
        else:
            logger.warning("DRM removal is enabled. Ensure this is legal in your jurisdiction.")


def build_gourou_client(config: AppConfig) -> GourouClient | None:
    run_startup_checks(config)
    gourou_client = GourouClient(config.gourou)
    if not gourou_client.has_binaries(["acsmdownloader"]):
        logger.warning(
            "libgourou binaries not found; auto-download disabled. "
            "Install them in PATH or set gourou.bin_dir / ONLEIHARR_GOUROU_BIN_DIR."
        )
        return None
    return gourou_client


def parse_download_target(value: str, *, expected_host: str) -> str:
    value = value.strip()
    if PRODUCT_ID_RE.fullmatch(value):
        return value.casefold()

    parsed = urlparse(value)
    if parsed.scheme.casefold() != "https" or not parsed.hostname:
        raise ValueError("target must be a 24-character product ID or an HTTPS Onleihe URL")
    if parsed.hostname.casefold() != expected_host.casefold():
        raise ValueError(
            f"product URL host {parsed.hostname!r} does not match configured host {expected_host!r}"
        )
    product_ids = [item.strip() for item in parse_qs(parsed.query).get("productId", []) if item.strip()]
    if len(product_ids) != 1 or not PRODUCT_ID_RE.fullmatch(product_ids[0]):
        raise ValueError("product URL must contain exactly one valid productId parameter")
    return product_ids[0].casefold()


def select_download_media(
    product: ProductDetails,
    *,
    input_func=input,
) -> MediaItem | ProductDetails:
    if not product_is_container(product):
        return product
    media = product.included_media
    if not media:
        raise ConfigError(f"Product {product_label(product)} is a container without downloadable media.")
    if len(media) == 1:
        return media[0]
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        choices = ", ".join(
            f"{display_title(item)} ({item.product_id or item.id or 'unknown'})" for item in media
        )
        raise ConfigError(f"Product contains multiple media; pass one product ID directly: {choices}")

    print("Select a medium to download:")
    for index, item in enumerate(media, start=1):
        print(
            f"  {index}. {display_title(item)} "
            f"[{item.media_type or 'MEDIA'}] ({item.product_id or item.id or 'unknown'})"
        )
    while True:
        answer = input_func("Selection (empty to cancel): ").strip()
        if not answer:
            raise ConfigError("Download cancelled.")
        try:
            selected = int(answer)
        except ValueError:
            selected = 0
        if 1 <= selected <= len(media):
            return media[selected - 1]
        print(f"Enter a number between 1 and {len(media)}.")


def _media_product_id(media: MediaItem | ProductDetails) -> str:
    product_id = media.product_id or media.id
    if not product_id:
        raise ConfigError("Selected medium has no product ID.")
    return str(product_id)


def _media_is_available(media: MediaItem | ProductDetails) -> bool:
    availability = media.availability or {}
    count = availability.get("availability", 0)
    return bool(availability.get("isAvailable") or (isinstance(count, int) and count > 0))


def _find_lend_id(payload: object) -> str | None:
    if isinstance(payload, dict):
        for key in ("lendId", "lend_id"):
            value = payload.get(key)
            if value:
                return str(value)
        for value in payload.values():
            found = _find_lend_id(value)
            if found:
                return found
    elif isinstance(payload, list):
        for value in payload:
            found = _find_lend_id(value)
            if found:
                return found
    return None


def _find_my_media_item(client: OnleiheClient, product_id: str) -> MediaItem | None:
    for item in client.get_my_media_items(include_player_licences=False):
        if item.product_id == product_id or item.id == product_id:
            return item
    return None


def _wait_for_lend_id(
    client: OnleiheClient,
    product_id: str,
    *,
    attempts: int = 6,
    interval: float = 0.5,
) -> tuple[str | None, MediaItem | None]:
    for attempt in range(attempts):
        item = _find_my_media_item(client, product_id)
        if item is not None and item.lend_id:
            return item.lend_id, item
        if attempt + 1 < attempts:
            time.sleep(interval)
    return None, None


def _verify_lend_returned(
    client: OnleiheClient,
    product_id: str,
    *,
    attempts: int = 6,
    interval: float = 0.5,
) -> bool:
    for attempt in range(attempts):
        items = client.get_my_media_items(include_player_licences=False)
        if not any(item.product_id == product_id or item.id == product_id for item in items):
            return True
        if attempt + 1 < attempts:
            time.sleep(interval)
    return False


def run_download_command(config: AppConfig, target: str) -> int:
    try:
        product_id = parse_download_target(target, expected_host=config.credentials.host)
    except ValueError as exc:
        logger.error("Invalid download target: %s", exc)
        return 1

    run_startup_checks(config)
    gourou_client = GourouClient(config.gourou)
    try:
        gourou_client.validate_download_readiness()
    except GourouError as exc:
        logger.warning("Gourou download is not ready: %s", exc)
        return 1

    with create_onleihe_client(config) as client:
        login(client, config)
        product = client.get_product(product_id, include_user_context=True)
        selected = select_download_media(product)
        selected_id = _media_product_id(selected)
        title = display_title(selected)

        existing = _find_my_media_item(client, selected_id)
        created_lend_id: str | None = None
        acsm_url = existing.acsm_url if existing is not None else selected.acsm_url
        if existing is not None and not acsm_url and existing.lend_id:
            acsm_url = client.get_player_licence(existing.lend_id).get("acsm_url")
        if existing is None:
            if not _media_is_available(selected):
                logger.error("'%s' is not currently available; download does not create reservations.", title)
                return 1
            logger.warning(
                "This command will lend '%s', download it, and return the new lending immediately. "
                "Early return ends your right to use the downloaded copy; delete it yourself to comply "
                "with the Onleihe terms.",
                title,
            )
            lend_result = client.lend(selected_id)
            created_lend_id = _find_lend_id(lend_result)
            lent_item: MediaItem | None = None
            if created_lend_id is None:
                created_lend_id, lent_item = _wait_for_lend_id(client, selected_id)
            if created_lend_id is None:
                logger.error(
                    "The lending succeeded, but its lending ID could not be determined. "
                    "No download was started; return the medium manually in Onleihe."
                )
                return 1
            if lent_item is None:
                lent_item = _find_my_media_item(client, selected_id)
            acsm_url = lend_result.get("acsm_url") or (lent_item.acsm_url if lent_item else None)
            if not acsm_url and lent_item is not None and lent_item.lend_id:
                acsm_url = client.get_player_licence(lent_item.lend_id).get("acsm_url")

        downloaded = False
        returned = created_lend_id is None
        try:
            downloaded, _ = download_acsm_with_gourou(
                product_id=selected_id,
                title=title,
                acsm_url=acsm_url,
                client=client,
                gourou_client=gourou_client,
            )
        finally:
            if created_lend_id is not None:
                try:
                    client.return_lend(created_lend_id)
                    returned = _verify_lend_returned(client, selected_id)
                    if returned:
                        logger.info("Returned newly created lending for '%s'.", title)
                    else:
                        logger.error(
                            "Return was accepted but could not be verified; the lending for '%s' may still be active.",
                            title,
                        )
                except OnleiheAPIError as exc:
                    logger.error(
                        "Could not return the newly created lending for '%s'; it may still be active: %s",
                        title,
                        exc,
                    )
                    returned = False
        return 0 if downloaded and returned else 1


def _download_watch_loan(
    media: WatchedMedia,
    client: OnleiheClient,
    gourou_client: GourouClient | None,
    downloaded_ids: set[str],
    acsm_url: str | None,
    lend_id: str | None = None,
) -> Path | None:
    if media.media_type in {"E_AUDIO", "AUDIO"}:
        logger.info("Skipping download for audio media '%s'.", media.title)
        return None
    if gourou_client is None or media.product_id in downloaded_ids:
        return None
    acsm_url = acsm_url or media.acsm_url
    if not acsm_url and lend_id:
        try:
            acsm_url = client.get_player_licence(lend_id).get("acsm_url")
        except OnleiheAuthError:
            raise
        except OnleiheAPIError as exc:
            logger.error("Could not fetch licence for '%s' (HTTP %s).", media.title, exc.status_code)
            return None
    downloaded, path = download_acsm_with_gourou(
        product_id=media.product_id,
        title=media.title,
        acsm_url=acsm_url,
        client=client,
        gourou_client=gourou_client,
    )
    if downloaded:
        downloaded_ids.add(media.product_id)
    return path


def maybe_lend_or_reserve(
    pending: PendingAction,
    client: OnleiheClient,
    gourou_client: GourouClient | None,
    rented_media_ids: set[str],
    downloaded_media_ids: set[str],
) -> tuple[str, Path | None]:
    media = pending.media
    if not media.keyword_matched:
        return ("available" if media.available else availability_text(media)), None
    if media.product_id in rented_media_ids:
        return "already handled this run", None

    if media.available:
        logger.info("%s is available, attempting auto lend", media.title)
        try:
            pending.action = "lend"
            lend_result = client.lend(media.product_id)
        except OnleiheAPIError as exc:
            if isinstance(exc, OnleiheAuthError) or exc.after_lend:
                raise
            if is_maintenance_active(client):
                raise MaintenanceDetectedError(
                    f"Auto lend failed for {media.product_id} while Onleihe maintenance is active"
                ) from exc
            if not lend_failure_allows_reserve(exc):
                raise
            logger.warning(
                "Auto lend failed for '%s' because it no longer appears lendable; attempting reservation.",
                media.title,
            )
            pending.action = "reserve"
            client.reserve(media.product_id)
            rented_media_ids.add(media.product_id)
            return "auto reserved after lend failed", None
        if lend_result.get("lend_unconfirmed") is True:
            raise OnleiheAPIError("Lending job did not confirm the loan")
        rented_media_ids.add(media.product_id)
        download_path = _download_watch_loan(
            media, client, gourou_client, downloaded_media_ids, lend_result.get("acsm_url")
        )
        return "auto lent :)", download_path

    pending.action = "reserve"
    logger.info("%s is unavailable, attempting to reserve", media.title)
    client.reserve(media.product_id)
    rented_media_ids.add(media.product_id)
    return f"auto reserved - {availability_text(media)}", None


@dataclass
class PendingAction:
    media: WatchedMedia
    failures: int = 0
    retry_at: float | None = None
    action: Literal["lend", "reserve"] | None = None
    checks: int = 0
    reconcile: bool = False
    message: str | None = None
    download_path: Path | None = None
    confirmed_loan: MediaItem | None = None

    def rejected(self, limit: int) -> None:
        self.failures += 1
        if self.failures >= limit:
            self.retry_at = None
            self.message = f"auto lend/reserve failed after {self.failures} attempt(s) - please check manually"
            return
        delay = 900 if self.failures == 1 else 3600
        self.retry_at = time.monotonic() + delay
        if self.failures == 1:
            self.message = "auto lend/reserve failed - will retry"


def _log_action_error(
    pending: PendingAction, exc: Exception, limit: int, *, checking: bool = False
) -> None:
    # Exceptions and response bodies can contain secrets. Only log controlled details.
    operation = "My Media check" if checking else "attempt"
    number = pending.checks + 1 if checking else pending.failures + 1
    context = (pending.action, pending.media.title, operation, number, limit)
    if isinstance(exc, OnleiheAPIError):
        if exc.status_code is not None:
            logger.error(
                "Auto %s for '%s' (%s %d/%d) failed (HTTP %d, messageId %s).",
                *context, exc.status_code, exc.message_id or "unavailable",
            )
        else:
            logger.error(
                "Auto %s for '%s' (%s %d/%d) failed (%s).",
                *context, exc.transport_error or type(exc).__name__,
            )
        return

    # Include frame locations only, without source lines, locals or exception text.
    frames = traceback.extract_tb(exc.__traceback__, limit=-5)
    locations = " -> ".join(
        f"{Path(frame.filename).name}:{frame.lineno} in {frame.name}" for frame in frames
    )
    logger.error(
        "Unexpected auto %s failure for '%s' (%s %d/%d, %s). Frames: %s",
        *context, type(exc).__name__, locations,
    )


def process_watch_action(
    pending: PendingAction,
    client: OnleiheClient,
    config: AppConfig,
    apobj: apprise.Apprise | None,
    gourou_client: GourouClient | None,
    rented_ids: set[str],
    downloaded_ids: set[str],
    *,
    listed: bool,
) -> bool:
    """Return True once both the account action and delivery are settled."""
    media = pending.media
    # Keep a pending notice and its deadline intact across auth and maintenance.
    # Only a new result may supersede an undelivered message.
    retry_due = listed and pending.retry_at is not None and time.monotonic() >= pending.retry_at
    first_attempt = pending.retry_at is None and pending.message is None
    if not pending.reconcile and (first_attempt or retry_due):
        limit = getattr(config.general, "max_action_attempts", DEFAULT_MAX_ACTION_ATTEMPTS)
        try:
            pending.message, pending.download_path = maybe_lend_or_reserve(
                pending, client, gourou_client, rented_ids, downloaded_ids
            )
            pending.retry_at = None
        except OnleiheAuthError as exc:
            pending.reconcile = exc.after_lend or media.product_id in rented_ids
            raise
        except MaintenanceDetectedError as exc:
            if isinstance(exc.__cause__, OnleiheAPIError):
                pending.reconcile = uncertain_action(exc.__cause__)
            raise
        except OnleiheAPIError as exc:
            pending.reconcile = uncertain_action(exc)
            if is_maintenance_active(client):
                raise MaintenanceDetectedError("Watcher action interrupted") from exc
            _log_action_error(pending, exc, limit)
            if not pending.reconcile:
                pending.rejected(limit)
        except Exception as exc:
            _log_action_error(pending, exc, limit)
            pending.retry_at = None
            pending.message = "auto lend/reserve interrupted - please check manually"

    if pending.reconcile:
        # A failed check must never put the original POST back on the retry path.
        pending.retry_at = None
        max_checks = MAX_LOAN_CHECKS if pending.action == "lend" else 1
        if pending.checks == 0:
            logger.warning(
                "Auto %s outcome uncertain for '%s'. Checking My Media.",
                pending.action, media.title,
            )
        else:
            logger.debug(
                "Checking My Media for '%s' (%d/%d).",
                media.title, pending.checks + 1, max_checks,
            )
        try:
            item = _find_my_media_item(client, media.product_id)
        except OnleiheAuthError:
            raise
        except Exception as exc:
            if isinstance(exc, OnleiheAPIError) and is_maintenance_active(client):
                raise MaintenanceDetectedError("Account check interrupted") from None
            _log_action_error(pending, exc, max_checks, checking=True)
            item = None
        pending.checks += 1
        if item is not None and item.lend_id:
            rented_ids.add(media.product_id)
            pending.message = "lending confirmed in My Media"
            if pending.action == "lend":
                pending.confirmed_loan = item
            logger.info(
                "Lending confirmed for '%s' after %d My Media check(s).",
                media.title, pending.checks,
            )
        elif pending.checks < max_checks:
            return False
        else:
            logger.error(
                "Auto %s outcome still unknown for '%s' after %d My Media check(s). Check manually.",
                pending.action, media.title, pending.checks,
            )
            pending.message = "auto lend/reserve outcome unknown - please check manually"
        pending.reconcile = False

    # An interrupted download resumes here without another account check or POST.
    if pending.confirmed_loan is not None:
        loan = pending.confirmed_loan
        pending.download_path = _download_watch_loan(
            media, client, gourou_client, downloaded_ids, loan.acsm_url, loan.lend_id
        )
        pending.confirmed_loan = None

    if pending.message is not None:
        if not notify(apobj, config.notification, "new_media", media, pending.message, pending.download_path):
            logger.error("Media notification failed, retrying delivery.", extra={"local_only": True})
            return False
        pending.message = None
    return pending.retry_at is None


def uncertain_action(exc: OnleiheAPIError) -> bool:
    # A connection failure on a follow-up read says nothing about the earlier POST.
    if exc.after_lend:
        return True
    if exc.before_submission:
        return False
    code = exc.status_code
    return code is None or code == 408 or not 400 <= code < 500


def lend_failure_allows_reserve(exc: OnleiheAPIError) -> bool:
    if exc.before_submission or exc.after_lend or isinstance(exc, OnleiheAuthError):
        return False
    if exc.status_code != 409 or not isinstance(exc.payload, dict):
        return False
    return exc.payload.get("messageId") == "no-available-licences"


def availability_text(media: WatchedMedia) -> str:
    if media.available:
        return "available"
    if media.availability_text:
        return f"not available until <b>{media.availability_text}</b>"
    return "not available"


def process_my_media_downloads(
    client: OnleiheClient,
    config: AppConfig,
    apobj: apprise.Apprise | None,
    gourou_client: GourouClient | None,
    downloaded_media_ids: set[str],
    *,
    seed_only: bool,
) -> int:
    if gourou_client is None:
        return 0
    handled = 0
    for item in client.get_my_media_items(include_player_licences=False):
        product_id = item.product_id or item.id
        if not product_id or product_id in downloaded_media_ids:
            continue
        if seed_only and (item.acsm_url or item.lend_id):
            downloaded_media_ids.add(product_id)
            handled += 1
            continue
        acsm_url = item.acsm_url
        if not acsm_url and item.lend_id and not seed_only:
            licence = client.get_player_licence(item.lend_id)
            acsm_url = licence.get("acsm_url")
        if not acsm_url:
            continue
        downloaded, download_path = download_acsm_with_gourou(
            product_id=product_id,
            title=item.title or product_id,
            acsm_url=acsm_url,
            client=client,
            gourou_client=gourou_client,
        )
        if downloaded:
            downloaded_media_ids.add(product_id)
            handled += 1
            media = media_from_item(
                item,
                host=client.host,
                source="my-media",
                keyword_required=False,
                keyword_matched=True,
            )
            if media is not None:
                notify(
                    apobj, config.notification, "my_media_download", media, "auto downloaded", download_path
                )
    return handled


def is_maintenance_active(client: OnleiheClient) -> bool:
    try:
        return client.maintenance_active()
    except OnleiheAPIError as exc:
        logger.warning("Could not check Onleihe maintenance status; continuing normal polling: %s", exc)
        return False


def wait_for_maintenance_end(
    client: OnleiheClient,
    poll_interval_secs: float,
    *,
    already_active: bool = False,
) -> None:
    waiting = already_active
    if already_active:
        time.sleep(poll_interval_secs)
    while is_maintenance_active(client):
        if not waiting:
            logger.warning("Onleihe maintenance is active; suspending polling until maintenance ends.")
        else:
            logger.debug("Onleihe maintenance is still active; polling remains suspended.")
        waiting = True
        time.sleep(poll_interval_secs)
    if waiting:
        logger.info("Onleihe maintenance ended; resuming polling.")


def suspend_if_maintenance_active(
    client: OnleiheClient,
    poll_interval_secs: float,
    *,
    failed_operation: str,
) -> bool:
    if not is_maintenance_active(client):
        return False
    logger.warning("%s failed while Onleihe maintenance is active; retrying after maintenance ends.", failed_operation)
    wait_for_maintenance_end(client, poll_interval_secs, already_active=True)
    return True


def initialize_onleihe_session(
    client: OnleiheClient,
    config: AppConfig,
    apobj: apprise.Apprise | None,
    gourou_client: GourouClient | None,
    downloaded_media_ids: set[str],
    lendings_enabled: bool,
    lendings_interval_secs: float,
) -> float | None:
    automatic = config.external_auth.auto_login and config.credentials.auth_type == "open_id"
    login_attempts = 0
    authenticated = False
    while True:
        try:
            if not authenticated:
                # The watcher uses the same retry budget for refresh failure
                # and authentication failures while priming its caches.
                if automatic:
                    _refresh_session(client, config)
                else:
                    login(client, config)
                authenticated = True
            if config.general.watch_product_ids:
                config.general.watch_product_ids = normalize_product_watch_ids(
                    client,
                    config.general.watch_product_ids,
                )
            if not lendings_enabled:
                return None
            try:
                seeded = process_my_media_downloads(
                    client,
                    config,
                    apobj,
                    gourou_client,
                    downloaded_media_ids,
                    seed_only=True,
                )
            except OnleiheAuthError:
                raise
            except OnleiheAPIError as exc:
                seeded = 0
                if suspend_if_maintenance_active(
                    client,
                    config.general.poll_interval_secs,
                    failed_operation="Initial my-media scan",
                ):
                    continue
                logger.exception("Failed to prime my-media cache; will retry later: %s", exc)
            except Exception as exc:
                seeded = 0
                logger.exception("Failed to prime my-media cache; will retry later: %s", exc)
            logger.info("Primed my-media cache with %d items.", seeded)
            return time.monotonic() + lendings_interval_secs
        except OnleiheAuthError:
            if not automatic:
                if suspend_if_maintenance_active(
                    client, config.general.poll_interval_secs, failed_operation="Onleihe startup"
                ):
                    continue
                raise
            attempts = recover_authentication(
                client, config, failed_operation="startup", login_attempts=login_attempts
            )
            if attempts is None:
                raise
            login_attempts = attempts
            authenticated = True
        except OnleiheAPIError:
            if suspend_if_maintenance_active(
                client,
                config.general.poll_interval_secs,
                failed_operation="Onleihe startup",
            ):
                continue
            raise


def run_loop(config: AppConfig, args: argparse.Namespace) -> None:
    apobj = build_apprise(config)
    with forward_logs(apobj, config.notification.log_level):
        try:
            if args.test_notification or config.notification.test_notification:
                send_notification(apobj, "Onleiharr test notification", title="Onleiharr: Test")
            _watch(config, args, apobj)
        except OnleiheAuthError:
            if config.credentials.auth_type == "open_id":
                notify_external_auth_required(apobj, config)
            else:
                logger.critical("Onleihe authentication failed. Check your UPA credentials.")
            raise
        except OnleiheAPIError as exc:
            logger.critical(
                "Watcher stopped after an Onleihe API failure (%s). Check service availability.",
                exc.status_code or type(exc).__name__,
            )
            raise
        except ConfigError:
            logger.critical("Watcher stopped due to a configuration error. Check your settings.")
            raise
        except Exception:
            logger.critical("Unexpected watcher failure. Check the local logs.", exc_info=True)
            raise


def notify_external_auth_required(apobj: apprise.Apprise | None, config: AppConfig) -> None:
    logger.critical(
        "Onleihe login required. Renew the session and restart the watcher.",
        extra={
            "notification_title": "Onleiharr: Anmeldung erneuern",
            "notification_body": external_auth_message(config) if apobj is not None else None,
        },
    )


@dataclass
class UnmatchedNotifications:
    """Track delivery independently so a later keyword match can still trigger a loan."""

    seen: set[str] = field(default_factory=set)
    pending: dict[str, WatchedMedia] = field(default_factory=dict)

    def collect(self, poll: WatchPollResult, primed_sources: set[str]) -> None:
        # An established watch takes precedence over one being primed this cycle.
        for item in poll.unmatched:
            if item.source in primed_sources and item.product_id not in self.seen:
                self.pending[item.product_id] = item
        self.seen.update(item.product_id for item in poll.unmatched)
        # A match supersedes queued notices even if maintenance interrupts processing.
        if self.pending:
            for item in poll.media:
                self.pending.pop(item.product_id, None)

    def deliver(
        self,
        config: AppConfig,
        apobj: apprise.Apprise | None,
        known_media_ids: set[str],
        pending_actions: dict[str, PendingAction],
    ) -> None:
        for product_id, media in list(self.pending.items()):
            if product_id in known_media_ids or product_id in pending_actions:
                del self.pending[product_id]
            elif notify(
                apobj, config.notification, "unmatched_media", media, availability_text(media), None
            ):
                del self.pending[product_id]


def filter_category_backfill(
    poll: WatchPollResult,
    baselines: dict[str, datetime],
    primed_sources: set[str],
    pending_actions: dict[str, PendingAction],
) -> WatchPollResult:
    """Ignore older titles entering the first page without advancing the initial cutoff."""

    def eligible(item: WatchedMedia) -> bool:
        cutoff = baselines.get(item.source)
        return (
            cutoff is None
            or item.last_in_stock is None
            or item.last_in_stock >= cutoff
            or item.product_id in pending_actions
        )

    media = [item for item in poll.media if eligible(item)]
    unmatched = [item for item in poll.unmatched if eligible(item)]
    for source, timestamp in poll.newest_stock.items():
        if source not in primed_sources:
            baselines[source] = timestamp
            logger.debug("Initial stock timestamp for %s is %s.", source, timestamp)
    return replace(
        poll, media=media, unmatched=unmatched,
        silent_unmatched=[item for item in poll.silent_unmatched if eligible(item)],
    )


def log_watch_summaries(
    poll: WatchPollResult,
    primed: set[str],
    new_matches: set[str],
    seen_unmatched: set[str],
    known: set[str],
    pending: dict[str, PendingAction],
) -> None:
    matches: dict[str, set[str]] = {}
    others: dict[str, set[str]] = {}
    for item in poll.media:
        if item.product_id in new_matches and item.product_id not in pending:
            matches.setdefault(item.source, set()).add(item.product_id)
    for item in poll.unmatched + poll.silent_unmatched:
        key = item.product_id
        if (
            key not in seen_unmatched
            and key not in known
            and key not in new_matches
            and key not in pending
        ):
            others.setdefault(item.source, set()).add(key)

    seen_unmatched.update(item.product_id for item in poll.unmatched)
    seen_unmatched.update(item.product_id for item in poll.silent_unmatched)

    # Repeated poll summaries belong in the journal, never in Apprise.
    local = {"local_only": True}
    for source, summary in poll.summaries.items():
        new = len(matches.get(source, ()))
        heading = (summary.label, summary.total, "" if summary.total == 1 else "s")
        if summary.matched is None:
            if source not in primed:
                logger.info("Primed product watch '%s': %d item%s.", *heading, extra=local)
            else:
                logger.info(
                    "Product watch '%s': %d item%s, %d new.", *heading, new, extra=local
                )
            continue
        counts = (*heading, summary.matched, summary.total - summary.matched)
        other = len(others.get(source, ()))
        if source not in primed:
            logger.info(
                "Primed category watch '%s': %d item%s, %d matched, %d unmatched.", *counts, extra=local
            )
        elif new or other:
            logger.info(
                "Category watch '%s': %d item%s, %d matched, %d unmatched, %d new (%d matched, %d unmatched).",
                *counts, new + other, new, other, extra=local,
            )
        else:
            logger.info(
                "Category watch '%s': %d item%s, %d matched, %d unmatched, 0 new.", *counts, extra=local
            )


def _watch(config: AppConfig, args: argparse.Namespace, apobj: apprise.Apprise | None) -> None:
    gourou_client = build_gourou_client(config)
    client = create_onleihe_client(config)

    pending_actions: dict[str, PendingAction] = {}
    unmatched = UnmatchedNotifications()
    logged_unmatched: set[str] = set()
    known_media_ids: set[str] = set()
    primed_sources: set[str] = set()
    stock_baselines: dict[str, datetime] = {}
    rented_media_ids: set[str] = set()
    downloaded_media_ids: set[str] = set()
    first_run = True
    lendings_interval_secs = float(config.gourou.lendings_poll_interval_secs)
    lendings_enabled = gourou_client is not None and lendings_interval_secs > 0
    lendings_next_check_ts: float | None = None
    login_attempts = 0

    try:
        lendings_next_check_ts = initialize_onleihe_session(
            client,
            config,
            apobj,
            gourou_client,
            downloaded_media_ids,
            lendings_enabled,
            lendings_interval_secs,
        )

        while True:
            try:
                poll_result = fetch_all_watched_media(client, config)
            except OnleiheAuthError:
                new_attempts = recover_authentication(
                    client,
                    config,
                    failed_operation="watch poll",
                    login_attempts=login_attempts,
                )
                if new_attempts is None:
                    raise
                login_attempts = new_attempts
                continue
            if poll_result.errors and suspend_if_maintenance_active(
                client,
                config.general.poll_interval_secs,
                failed_operation="Watch poll",
            ):
                continue
            poll_result = filter_category_backfill(
                poll_result, stock_baselines, primed_sources, pending_actions
            )
            current_media_list = poll_result.media
            current_media_by_id = {media.product_id: media for media in current_media_list}
            current_sources_by_id: dict[str, set[str]] = {}
            for media in current_media_list:
                current_sources_by_id.setdefault(media.product_id, set()).add(media.source)
            successful_sources = set(poll_result.successful_sources)
            if not successful_sources and not poll_result.errors:
                successful_sources.update(media.source for media in current_media_list)
            newly_primed_sources = successful_sources - primed_sources
            new_media_ids: set[str] = set()
            for product_id, sources in current_sources_by_id.items():
                if product_id in known_media_ids:
                    continue
                if sources & primed_sources or product_id in pending_actions:
                    new_media_ids.add(product_id)
                elif sources & newly_primed_sources:
                    known_media_ids.add(product_id)
            log_watch_summaries(
                poll_result, primed_sources, new_media_ids, logged_unmatched, known_media_ids, pending_actions,
            )
            unmatched.collect(poll_result, primed_sources)
            primed_sources.update(newly_primed_sources)

            if first_run:
                if poll_result.errors:
                    logger.warning(
                        "Initial media cache priming had %d failed watch target(s); "
                        "successful targets remain active and failed targets will be primed after recovery.",
                        poll_result.errors,
                    )
                first_run = False
                logger.info(
                    "Primed media cache with %d media items from %d watch target(s); "
                    "now polling every %d seconds",
                    len(known_media_ids),
                    len(primed_sources),
                    int(config.general.poll_interval_secs),
                )
            else:
                if newly_primed_sources:
                    logger.info(
                        "Primed %d recovered watch target(s) without treating existing media as new.",
                        len(newly_primed_sources),
                    )
                if poll_result.errors:
                    logger.warning(
                        "Watch poll had %d failed target(s); keeping existing cache for failed targets.",
                        poll_result.errors,
                    )

                restart_poll_after_auth_recovery = False
                # Delivery and reconciliation can finish after a title leaves the page.
                outstanding = {
                    key for key, action in pending_actions.items()
                    if action.message is not None or action.reconcile
                }
                for product_id in new_media_ids | outstanding:
                    if product_id not in pending_actions:
                        pending_actions[product_id] = PendingAction(current_media_by_id[product_id])
                    pending = pending_actions[product_id]
                    if (
                        product_id in new_media_ids
                        and not pending.reconcile
                        and (pending.message is None or pending.retry_at is not None)
                    ):
                        pending.media = current_media_by_id[product_id]
                    media = pending.media
                    try:
                        if process_watch_action(
                            pending, client, config, apobj, gourou_client,
                            rented_media_ids, downloaded_media_ids,
                            listed=product_id in new_media_ids,
                        ):
                            known_media_ids.add(product_id)
                            del pending_actions[product_id]
                    except MaintenanceDetectedError:
                        logger.warning(
                            "Pausing processing of '%s' during Onleihe maintenance.",
                            media.title,
                        )
                        wait_for_maintenance_end(
                            client,
                            config.general.poll_interval_secs,
                            already_active=True,
                        )
                        break
                    except OnleiheAuthError:
                        new_attempts = recover_authentication(
                            client,
                            config,
                            failed_operation=f"handling media '{media.title}'",
                            login_attempts=login_attempts,
                        )
                        if new_attempts is None:
                            raise
                        login_attempts = new_attempts
                        restart_poll_after_auth_recovery = True
                        break

                if restart_poll_after_auth_recovery:
                    continue

            unmatched.deliver(config, apobj, known_media_ids, pending_actions)

            if lendings_enabled and lendings_next_check_ts is not None and time.monotonic() >= lendings_next_check_ts:
                try:
                    count = process_my_media_downloads(
                        client,
                        config,
                        apobj,
                        gourou_client,
                        downloaded_media_ids,
                        seed_only=False,
                    )
                    logger.debug("My-media scan handled %d items.", count)
                except OnleiheAuthError:
                    new_attempts = recover_authentication(
                        client,
                        config,
                        failed_operation="my-media scan",
                        login_attempts=login_attempts,
                    )
                    if new_attempts is None:
                        raise
                    login_attempts = new_attempts
                    continue
                except OnleiheAPIError as exc:
                    if not suspend_if_maintenance_active(
                        client,
                        config.general.poll_interval_secs,
                        failed_operation="My-media scan",
                    ):
                        logger.exception("My-media scan failed; will retry later: %s", exc)
                except Exception as exc:
                    logger.exception("My-media scan failed; will retry later: %s", exc)
                lendings_next_check_ts = time.monotonic() + lendings_interval_secs

            if args.once:
                logger.info("--once set; exiting after first iteration")
                break

            login_attempts = 0
            time.sleep(config.general.poll_interval_secs)
    finally:
        client.close()


def log_banner(version: str) -> None:
    banner_lines = [
        "||  OOO   N   N  L      EEEEE  I  H   H  AAAAA  RRRR   RRRR   ||",
        "|| O   O  NN  N  L      E      I  H   H  A   A  R   R  R   R  ||",
        "|| O   O  N N N  L      EEEE   I  HHHHH  AAAAA  RRRR   RRRR   ||",
        "|| O   O  N  NN  L      E      I  H   H  A   A  R  R   R  R   ||",
        f"||  OOO   N   N  LLLLL  EEEEE  I  H   H  A   A  R   R  R   R  || {version}",
    ]
    for line in banner_lines:
        logger.info("%s", line)


def main(argv: list[str] | None = None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    parser = build_parser()
    args = parser.parse_args(argv)
    config_path = resolve_config_path(args)
    interactive = sys.stdin.isatty() and sys.stdout.isatty()
    first_start = not argv and interactive and not config_path.exists()
    if args.command is None and not (
        first_start or args.install_user_systemd or args.init_config or args.external_login
    ):
        parser.print_help()
        return 0

    try:
        initial_level = console_log_level(args.log_level or os.getenv("ONLEIHARR_LOG_LEVEL", "INFO"))
    except ConfigError:
        parser.error("Invalid ONLEIHARR_LOG_LEVEL. Expected " + ", ".join(LOG_LEVELS))
    console = setup_logging(initial_level)
    version = load_version()
    if args.install_user_systemd or args.init_config or first_start:
        log_banner(version)

    if args.install_user_systemd:
        ensure_config_or_exit(config_path, allow_wizard=not args.no_wizard)
        install_user_systemd(config_path)
        return 0

    if args.init_config or first_start:
        if config_path.exists():
            if not interactive:
                logger.error("Config already exists at %s; refusing to overwrite in non-interactive mode.", config_path)
                return 1
            if not confirm_config_overwrite(config_path):
                logger.info("Keeping existing config at %s.", config_path)
                return 0
        if not interactive:
            logger.error("--init-config requires an interactive terminal.")
            return 1
        try:
            if not run_first_start_wizard(config_path, version=version):
                return 1
        except KeyboardInterrupt:
            logger.info("Wizard interrupted; no config written.")
            return 1
        if first_start:
            print(
                "Configuration successfully created.\n\n"
                "Start the watcher:\n  onleiharr watch\n\n"
                "Download a medium:\n  onleiharr download <PRODUCT_ID>\n\n"
                "Show available commands:\n  onleiharr --help"
            )
        else:
            print_setup_instructions(config_path)
        return 0

    ensure_config_or_exit(config_path, allow_wizard=not args.no_wizard)

    try:
        config = load_config(config_path, cli_log_level=args.log_level)
    except ConfigError as exc:
        if recover_invalid_config_or_exit(config_path, exc, allow_wizard=not args.no_wizard):
            try:
                config = load_config(config_path, cli_log_level=args.log_level)
            except ConfigError as retry_exc:
                logger.error("Configuration error after recreating config: %s", retry_exc)
                return 1
        else:
            logger.error("Configuration error: %s", exc)
            return 1

    if config.general.log_level != initial_level:
        console.setLevel(config.general.log_level)
        logging.getLogger().setLevel(config.general.log_level)
    log_banner(version)

    if args.interval is not None:
        config.general.poll_interval_secs = args.interval

    if args.external_login:
        if config.credentials.auth_type != "open_id":
            logger.error("--login requires credentials.auth_type = 'open_id'.")
            return 1
        if not interactive:
            logger.error("--login requires an interactive terminal.")
            return 1
        with create_onleihe_client(config) as client:
            login_flow = external_login_browser if args.login_browser else external_login_manual
            # login_open_id persists the session via the client callback.
            session = login_flow(client)
            session_path = config.credentials.session_path or default_session_path(config.config_path)
            if session.expires_at:
                logger.info(
                    "Onleihe access token expires in approximately %d minutes; refresh is automatic.",
                    max(0, (session.expires_at - int(time.time())) // 60),
                )
        logger.info("External Onleihe login stored in %s.", session_path)
        return 0

    if args.command == "download":
        try:
            return run_download_command(config, args.target)
        except OnleiheAuthError as exc:
            logger.error("Onleihe authentication failed: %s", exc)
            return 1
        except OnleiheAPIError as exc:
            logger.error("Onleihe API error: %s", exc)
            return 1
        except ConfigError as exc:
            logger.error("Download error: %s", exc)
            return 1
        except KeyboardInterrupt:
            logger.info("Download interrupted by user")
            return 1

    logger.info(
        "Loaded config from %s with %d product watches and %d category watches.",
        config_path,
        len(config.general.watch_product_ids),
        len(config.general.watch_categories),
    )
    logger.debug("Configured product watch ids: %s", config.general.watch_product_ids)

    try:
        run_loop(config, args)
    except (OnleiheAPIError, ConfigError):
        return 1
    except KeyboardInterrupt:
        logger.info("Interrupted by user")
        return 0

    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
