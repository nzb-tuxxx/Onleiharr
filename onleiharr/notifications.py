from __future__ import annotations

import html
import logging
import shlex
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

import apprise

from onleiharr.config import AppConfig, NotificationConfig

if TYPE_CHECKING:
    from onleiharr._vendor.onleihe import MediaItem
    from onleiharr.cli import WatchedMedia

logger = logging.getLogger(__name__)

DEFAULT_MEDIA_TITLE = "Onleihe: New media"


def build_apprise(config: AppConfig) -> apprise.Apprise | None:
    apobj = apprise.Apprise()

    for url in config.notification.urls:
        apobj.add(url)

    if config.notification.apprise_config_path:
        apprise_config = apprise.AppriseConfig()
        apprise_config.add(str(config.notification.apprise_config_path))
        apobj.add(apprise_config)

    if not apobj:
        logger.warning(
            "No Apprise notification targets configured; notifications disabled."
        )
        return None

    return apobj


def target_supports_only_image_attachments(target: object) -> bool:
    supported = getattr(target, "attach_supported_mime_type", None)
    return isinstance(supported, str) and "image/" in supported and "|" not in supported


def attachment_for_target(
    target: object,
    file_attachments: list[str],
    image_attachments: list[str],
) -> list[str]:
    if not getattr(target, "attachment_support", False):
        return []
    if target_supports_only_image_attachments(target):
        return image_attachments[:1]
    return file_attachments or image_attachments[:1]


def display_title(media: WatchedMedia | MediaItem) -> str:
    title = (
        getattr(media, "title", None)
        or getattr(media, "product_id", None)
        or getattr(media, "id", None)
        or "unknown"
    )
    subtitle = getattr(media, "subtitle", None)
    if not subtitle:
        return str(title)
    title_text = str(title)
    subtitle_text = str(subtitle).strip()
    if not subtitle_text or subtitle_text in title_text:
        return title_text
    return f"{title_text} ({subtitle_text})"


def format_message(media: WatchedMedia, availability_message: str) -> str:
    label = media.media_type or "MEDIA"
    author = f" - {', '.join(media.authors)}" if media.authors else ""
    return f'[{label}] <b><a href="{media.url}">{display_title(media)}{author}</a></b> {availability_message}'


def media_image_urls(media: WatchedMedia | None) -> list[str]:
    return [media.cover_url] if media and media.cover_url else []


def notify(
    apobj: apprise.Apprise | None,
    settings: NotificationConfig,
    event: str,
    media: WatchedMedia,
    message: str,
    download_path: Path | None,
) -> bool:
    if event not in settings.events:
        return True
    delivered = send_notification(
        apobj,
        format_message(media, message),
        attachments=[download_path] if download_path and settings.attach_downloads else None,
        image_urls=media_image_urls(media),
        title="Onleihe: Unmatched media" if event == "unmatched_media" else DEFAULT_MEDIA_TITLE,
    )
    if delivered and apobj is not None:
        logger.info(
            "Sent %s notification for %r (product_id=%r).",
            event,
            media.title,
            media.product_id,
            extra={"local_only": True},
        )
    return delivered


def send_notification(
    apobj: apprise.Apprise | None,
    message: str,
    attachments: Iterable[Path | str] | None = None,
    image_urls: Iterable[str] | None = None,
    *,
    title: str = DEFAULT_MEDIA_TITLE,
) -> bool:
    try:
        if _deliver(apobj, message, attachments, image_urls, title=title):
            return True
        logger.error("Apprise reported a delivery failure.")
    except Exception as exc:
        # Plugin exceptions may include destination credentials.
        logger.error("Apprise delivery failed (%s).", type(exc).__name__)
    return False


def _deliver(
    apobj: apprise.Apprise | None,
    message: str,
    attachments: Iterable[Path | str] | None,
    image_urls: Iterable[str] | None,
    *,
    title: str,
) -> bool:
    if apobj is None:
        logger.warning(
            "Notification skipped because no Apprise targets are configured."
        )
        return True
    file_attachments: list[str] = []
    image_attachments = [str(url) for url in image_urls or [] if url]
    if attachments:
        for attachment in attachments:
            if isinstance(attachment, Path):
                if attachment.exists():
                    file_attachments.append(str(attachment))
                else:
                    logger.warning("Attachment not found; skipping: %s", attachment)
            else:
                file_attachments.append(str(attachment))

    if not file_attachments and not image_attachments:
        return apobj.notify(title=title, body=message) is not False

    notified = False
    delivery_succeeded = True
    unsupported_targets = 0
    for target in apobj.find():
        target_attachments = attachment_for_target(
            target, file_attachments, image_attachments
        )
        if target_attachments:
            result = target.notify(title=title, body=message, attach=target_attachments)
            notified = True
            delivery_succeeded = delivery_succeeded and result is not False
            continue
        unsupported_targets += 1
        result = target.notify(title=title, body=message)
        notified = True
        delivery_succeeded = delivery_succeeded and result is not False
    if unsupported_targets:
        logger.warning(
            "Some Apprise targets do not support usable attachments; sent text-only notification to them."
        )
    if not notified:
        logger.warning("No Apprise targets available for notification.")
    return notified and delivery_succeeded


def external_auth_message(config: AppConfig) -> str:
    login_command = f"onleiharr --login -c {shlex.quote(str(config.config_path))}"
    restart_command = "systemctl --user restart onleiharr"
    return (
        "<b>Die externe Onleihe-Anmeldung muss erneuert werden.</b><br>"
        "Session per SSH erneuern:<br>"
        f"<code>{html.escape(login_command)}</code><br>"
        "Danach den Dienst neu starten:<br>"
        f"<code>{html.escape(restart_command)}</code>"
    )


class AppriseLogHandler(logging.Handler):
    """Forward watcher diagnostics without forwarding arbitrary runtime data."""

    def __init__(self, apobj: apprise.Apprise, level: str) -> None:
        super().__init__(level)
        self.apobj = apobj
        self.sending = False
        self.recent: dict[tuple[int, str], float] = {}

    def emit(self, record: logging.LogRecord) -> None:
        if self.sending or getattr(record, "local_only", False):
            return
        if record.name not in {"onleiharr.cli", "onleiharr.gourou"}:
            return
        self.sending = True
        try:
            title = getattr(
                record, "notification_title", f"Onleiharr: {record.levelname}"
            )
            body = getattr(record, "notification_body", None)
            if body is None:
                # Watcher messages use literal %-templates. Never interpolate paths,
                # exceptions, media metadata, tokens or other external strings.
                args = tuple(
                    value if type(value) in (int, float) else "…"
                    for value in (record.args or ())
                )
                body = html.escape(record.msg % args if args else record.msg)
            key = (record.levelno, body)
            now = time.monotonic()
            if record.levelno < logging.CRITICAL:
                self.recent = {
                    k: expiry for k, expiry in self.recent.items() if expiry > now
                }
                if key in self.recent:
                    return
            if (
                send_notification(self.apobj, body, title=title)
                and record.levelno < logging.CRITICAL
            ):
                self.recent[key] = now + 900
        except Exception as exc:
            logger.error("Could not forward watcher log (%s).", type(exc).__name__)
        finally:
            self.sending = False


@contextmanager
def forward_logs(apobj: apprise.Apprise | None, level: str) -> Iterator[None]:
    if apobj is None or level == "OFF":
        yield
        return
    package = logging.getLogger("onleiharr")
    previous = package.level
    handler = AppriseLogHandler(apobj, level)
    package.setLevel(min(package.getEffectiveLevel(), handler.level))
    package.addHandler(handler)
    try:
        yield
    finally:
        package.removeHandler(handler)
        package.setLevel(previous)
        handler.close()
