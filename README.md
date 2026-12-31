# Onleiharr

[![CI](https://github.com/nzb-tuxxx/Onleiharr/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/nzb-tuxxx/Onleiharr/actions/workflows/ci.yml)

> [!WARNING]
> **Onleiharr 0.3 is a Public Beta for Onleihe v3 only.**
>
> Install the 0.3 beta only if your Onleihe account/library already uses Onleihe v3. The beta can still contain bugs; please report issues at <https://github.com/nzb-tuxxx/Onleiharr/issues>.
>
> Onleihe v2 users should stay on the latest stable v2-compatible release. Install the Onleihe v3 beta using the exact version `0.3.0b4`; do not enable pre-releases globally because that can also select incompatible pre-release dependencies.

Onleiharr watches Onleihe v3 products, product series, and category searches, sends notifications for new media, and can auto-lend/reserve matching items. The Onleihe v3 API client is vendored under `onleiharr/_vendor/onleihe`; no separate `onleihe` PyPI package is required.

- Watch product or series IDs directly.
- Watch broad category searches with keyword filters.
- Auto-lend or reserve watched items.
- Download a product or product URL manually from the CLI.
- Optional auto-downloads via libgourou and DRM removal with explicit acknowledgment.
- Send downloaded media through Apprise targets that support attachments.

## Installation
Requirements: Python 3.10+.

Stable / Onleihe v2-compatible:
- `pipx install onleiharr`
- `pipx upgrade onleiharr`
- `onleiharr --version`

Public Beta / Onleihe v3:
- pipx install or replacement: `pipx install --force 'onleiharr==0.3.0b4'`
- pip install: `pip install 'onleiharr==0.3.0b4'`
- pip upgrade: `pip install --upgrade 'onleiharr==0.3.0b4'`
- `onleiharr --version`

Before starting the 0.3 beta after upgrading from a v2-compatible Onleiharr release, move or remove your old config file. The old v2 config format is not compatible with 0.3 because watches now use Onleihe v3 product/category IDs instead of legacy URLs. On first start, Onleiharr can create a new config with the interactive wizard; alternatively run `onleiharr --init-config` and choose the dummy config template.

From source:
- `pip install -r requirements.txt`
- `python3 main.py`
- `python3 -m onleiharr`

## Quick Start
1. Run `onleiharr` in an interactive terminal. If no config exists, the first-start wizard opens.
2. Select your library, validate your credentials, and add optional product/category watches. After saving, Onleiharr prints example commands and exits.
3. Test once: `onleiharr watch --once`
4. Run continuously: `onleiharr watch`

Manual downloads use the same config and login as the watcher:

- Download one product: `onleiharr download 69b3ed6bc56755bf97cb3b9a`
- Download from a product URL: `onleiharr download 'https://niedersachsen.onleihe.de/search/mediadetail?productId=69b3ed6bc56755bf97cb3b9a'`

With an existing config or in a non-interactive terminal, `onleiharr` displays CLI help.
Use `onleiharr --help` to show help at any time.

If you run `watch` or `download` in an interactive terminal without a config, the wizard
opens first. After setup, Onleiharr continues with the requested command.

Manual config setup:
- Start the wizard explicitly: `onleiharr --init-config`
- Disable the wizard for scripts/services: `onleiharr --no-wizard watch`
- Renew an external-library login: `onleiharr --login`

### Adding your library
The first-start wizard (or `onleiharr --init-config`) guides you through adding your library:

1. Select your library from the Onleihe v3 API catalog.
2. Choose your authentication type:
   - **UPA** (username/password) — most municipal libraries.
   - **OpenID** — external libraries that redirect to their own identity provider (e.g., Münchner Stadtbibliothek).
3. Enter your credentials or follow the OpenID flow (see below).
4. Add product/category watches and configure notifications.

### External library login (OpenID)
Libraries such as Münchner Stadtbibliothek redirect authentication to their own identity provider. The wizard detects this through the Onleihe v3 API and prints an authorization URL. Open that URL on a local workstation, disable JavaScript for the login tab so the Onleihe web app cannot consume the one-time code, then paste the complete redirected URL into the SSH terminal. Onleiharr stores only the resulting Onleihe session in a private `session.json`; the library credentials are not written to the config.

For manual login, the server needs no browser. To open a local browser with
`onleiharr --login --login-browser`, install Playwright in the same environment
as Onleiharr. Both browser modes prefer system Chromium or Chrome. If neither
is installed, use Playwright's Chromium.

```sh
pipx inject onleiharr playwright
# Install the managed browser as the user running Onleiharr, if needed.
"$(pipx environment --value PIPX_LOCAL_VENVS)/onleiharr/bin/python" -m playwright install chromium
```

#### Optional automatic login for Münchner Stadtbibliothek

Automatic login is disabled by default. It currently supports only the Munich
provider at `https://ssl.muenchen.de`. Start with a working OpenID configuration
and the browser setup above. Add the following section to your TOML file.

```toml
[external_auth]
auto_login = true
headless = true
timeout_secs = 120.0
max_login_attempts = 5
```

Supply your library credentials to the process as `ONLEIHARR_EXTERNAL_USERNAME`
and `ONLEIHARR_EXTERNAL_PASSWORD`. Each overrides the corresponding optional
`username` or `password` entry in `[external_auth]`. The wizard never saves
these credentials. Restrict access to any file containing credentials.
Set `headless = false` for a visible browser on a desktop.

Onleiharr first tries to refresh the saved session. A missing or expired
session can trigger a browser login. Each successful login or refresh updates
the private session file. Explicit `--login` and
`--login --login-browser` remain interactive and work without the service's
credential environment. Only automatic login requires both credentials.

The browser shares one `timeout_secs` budget per attempt across navigation,
the login form, consent and the callback. The watcher allows up to five
automated login attempts at startup and up to
five across all phases of an interrupted poll cycle. Set `max_login_attempts`
to a positive integer to change this limit. Confirmed maintenance does not
consume attempts. A complete poll resets the counter. If recovery is disabled
or exhausted, the watcher exits with an authentication error and sends renewal
instructions when Apprise targets are configured and log forwarding is enabled. A manual download can attempt
one automatic login.

For UPA libraries, the watcher instead attempts one fresh login and immediately retries the interrupted poll cycle. If that login or the retried cycle fails authentication again, Onleiharr exits with an authentication error so a user systemd unit can apply its `Restart=on-failure` policy. A successful full poll cycle resets this one-attempt recovery allowance.

Default config path:
- Linux: `~/.config/onleiharr/onleiharr.toml`
- macOS: `~/Library/Application Support/onleiharr/onleiharr.toml`
- Windows: `%APPDATA%\onleiharr\onleiharr.toml`

CLI/env precedence for config path: `-c/--config` > `ONLEIHARR_CONFIG` > OS default.

## Configuration
```toml
[general]
poll_interval_secs = 300.0
# log_level = "INFO"  # Console and systemd journal
# max_action_attempts = 3
keyword_match_mode = "word_start"
watch_product_ids = [
  "69b3ed6bc56755bf97cb3b9a", # product or magazine series
  "69fcc1817003d0749a67b48d",
]

[[watch_categories]]
description = "Sachbuch & Ratgeber"
# notify_unmatched = true
category_ids = [
  "65afa17e40246d5939bdbb53",
  "65afa17e40246d5939bdbb54",
]
category_urls = [
  "https://niedersachsen.onleihe.de/search?categories=%5B%2265afa17e40246d5939bdbb53%22%5D",
]
# sort_field = "licence.stockChangedTimestamp"  # Default: newest stock changes first.
# sort_field = "publicationDate"  # Newest bibliographic publication dates first.
keywords = ["python", "meinHobby"]

[notification]
urls = [
  "tgram://{bot_token}/{chat_id}/?format=html",
]
events = ["new_media", "my_media_download"]
log_level = "CRITICAL"
# Attach downloaded media to notifications on supported targets.
# Disable this when using public notification relays.
# attach_downloads = true
test_notification = false

[credentials]
host = "niedersachsen.onleihe.de"
onleihe_name = "Onleihe Niedersachsen"
library_name = "Stadtbibliothek Achim"
# onleihe_id = ""
# library_id = ""
username = "your-username"
password = "your-password"

[gourou]
# bin_dir = "~/bin"
# adept_dir = "~/.config/adept"
# download_dir = "~/Downloads/Onleiharr"
download_permissions = "0644"
# timeout_secs = 30.0
# remove_drm = false
# remove_drm_ack = "I_UNDERSTAND"
# lendings_poll_interval_secs = 21600.0

[external_auth]
# auto_login = true
# username = "your-library-username"
# password = "your-library-password"
# headless = true
# timeout_secs = 120.0
# max_login_attempts = 5
```

For an external-login library, the wizard writes `auth_type = "open_id"` and `session_path = "session.json"` instead of `username` and `password`. For Munich, see the optional automatic login setup above.

Behavior:
- `watch_product_ids` are direct product or series watches and do not use keyword filtering.
- `watch_categories` combine `category_ids` and IDs extracted from `category_urls`, then search newest media first with a fixed page size of 50.
- For Thema categories, use a separate `[[watch_categories]]` table with e.g. `category_urls = ["https://niedersachsen.onleihe.de/search?categoryId=U&mediaType=E_MAGAZINE"]` and your `keywords`. The search includes subcategories. Multiple codes (e.g. `categoryId=U,F`) are combined with OR. A URL can supply just filters when another URL or `category_ids` supplies the category. Use HTTPS. Legacy HTTP URLs are parsed locally with a warning. Keep `categoryId=` separate from `categories=`, explicit `category_ids` and other Thema filters within a watch.
- Category watches always sort descending. The default `sort_field = "licence.stockChangedTimestamp"` puts recent stock changes first, including newly acquired older publications. The only alternative is `sort_field = "publicationDate"`, which sorts by bibliographic publication date.
- **Migration for existing watches** — Onleiharr now ignores `sortField` and `sortType` in category URLs. If you relied on `sortField=publicationDate`, add `sort_field = "publicationDate"` directly to the corresponding `[[watch_categories]]` table. Conflicting URL sorting produces one warning per watch when loading the config. Supplemental URLs containing only `sortField` remain valid when the category comes from elsewhere and can be removed.
- With stock sorting, the first successful poll of each category watch records the newest valid `lastInStockDate` on its first page in memory. Older titles that later enter the page do not trigger notifications, loans or reservations, even if indexed late. The cutoff stays fixed until restart. Equal timestamps, missing or invalid dates, and other sort orders use the usual product ID checks. Pending actions can still finish.
- Category watches automatically lend or reserve media only when their title, subtitle, or authors match the configured `keywords`. `keyword_match_mode = "word_start"` matches at the start of a field or after a separator (including spaces, `_`, `-`, and punctuation), so stems such as `finanz` still match `Finanzen` without matching the middle of unrelated words. Existing configs without this setting use the legacy `contains` mode.
- Both keyword modes treat common apostrophe variants alike in titles, subtitles and author names. For example, `c't` matches `c´t` and `c’t` but not `ct`. Notifications retain the original spelling.
- If `lendings_poll_interval_secs` is greater than `0`, the my-media poller downloads newly discovered lendings that were not primed at startup. Set it to `0` to disable this feature.
- Notification targets are optional. Without Apprise URLs/config, Onleiharr logs notification skips and keeps watching/downloading.
- Credentials can use names by default; IDs are optional exact overrides.

Environment overrides:
- `ONLEIHARR_CONFIG`
- `ONLEIHARR_EXTERNAL_USERNAME`, `ONLEIHARR_EXTERNAL_PASSWORD` (optional Munich login)
- `ONLEIHARR_USERNAME`, `ONLEIHARR_PASSWORD`, `ONLEIHARR_HOST`
- `ONLEIHARR_ONLEIHE_NAME`, `ONLEIHARR_ONLEIHE_ID`
- `ONLEIHARR_LIBRARY_NAME`, `ONLEIHARR_LIBRARY_ID`
- `ONLEIHARR_AUTH_TYPE`, `ONLEIHARR_SESSION_PATH`
- `ONLEIHARR_WATCH_PRODUCT_IDS`
- `ONLEIHARR_APPRISE_URLS`, `ONLEIHARR_APPRISE_CONFIG`
- `ONLEIHARR_LOG_LEVEL`, `ONLEIHARR_POLL_INTERVAL`, `ONLEIHARR_TEST_NOTIFICATION`
- `ONLEIHARR_GOUROU_BIN_DIR`, `ONLEIHARR_GOUROU_ADEPT_DIR`, `ONLEIHARR_GOUROU_DOWNLOAD_DIR`
- `ONLEIHARR_GOUROU_DOWNLOAD_PERMISSIONS`, `ONLEIHARR_GOUROU_TIMEOUT`
- `ONLEIHARR_GOUROU_REMOVE_DRM`, `ONLEIHARR_GOUROU_ACK_DRM`
- `ONLEIHARR_GOUROU_LENDINGS_POLL_INTERVAL`
- `ONLEIHARR_NOTIFICATION_EVENTS`, `ONLEIHARR_NOTIFICATION_LOG_LEVEL`, `ONLEIHARR_NOTIFICATION_ATTACH_DOWNLOADS`

## libgourou
libgourou is optional. Onleiharr can notify and auto-lend/reserve without it, but downloads require `acsmdownloader`.

### One-off downloads

`onleiharr download URL_OR_PRODUCT_ID` requires `acsmdownloader`, an activated ADEPT directory, and a
writable download directory. Existing lendings are reused; newly created lendings are returned after
the download. Series can be selected interactively, while scripts should pass an individual product ID.

> [!WARNING]
> An early return ends the right to use the downloaded copy. Onleiharr does not delete local files;
> you are responsible for deleting returned media as required by the Onleihe terms of use.

To enable DRM removal, set both:
- `gourou.remove_drm = true`
- `gourou.remove_drm_ack = "I_UNDERSTAND"`

This is not legal advice. You are responsible for verifying whether DRM removal for personal use is lawful in your jurisdiction. See `DISCLAIMER.md`.

## Notifications
Configure Apprise destinations once in `[notification].urls` or `apprise_config_path`. Use an Apprise mail URL for email. For alerts only when the watcher stops unexpectedly or needs intervention, keep your destinations and set these two keys under `[notification]`.

```toml
events = []
log_level = "CRITICAL"
```

| Use case | `events` | `log_level` |
| --- | --- | --- |
| Matched titles, My Media downloads and critical alerts (default) | `["new_media", "my_media_download"]` | `"CRITICAL"` |
| Also report category titles without a keyword match | `["new_media", "unmatched_media", "my_media_download"]` | `"CRITICAL"` |
| Include recoverable failures without media messages | `[]` | `"ERROR"` |
| Only successful downloads from My Media | `["my_media_download"]` | `"OFF"` |
| Newly watched items and critical alerts | `["new_media"]` | `"CRITICAL"` |

`new_media` includes the result of automatic lending or reservation. `my_media_download` applies to subsequent downloads from the My Media poller. Both use HTML and attach files or covers when supported. Disabling an event leaves polling, lending, reservations and downloads active.

Add `unmatched_media` to `[notification].events` to receive availability notices for other new titles in watched categories. These notices use the title `Onleihe: Unmatched media` and can include a cover. These titles never trigger an automatic loan, reservation or download through that category. Each category still needs at least one keyword. The first successful poll of each watch sets the baseline silently.

Set `notify_unmatched = false` in any `[[watch_categories]]` table to exclude that watch from these extra notices. The default is `true`, which only takes effect when the event is enabled globally. Overlapping watches produce one notice per product. A product watch or keyword match takes priority, even when `new_media` is disabled. A later keyword match can still trigger the usual account action.

Local automatic action diagnostics include the title, action and attempt number. When available, they include the HTTP status and a technical message ID or the transport error type. Forwarded diagnostics mask titles and message IDs.

The watcher forwards logs at or above the configured threshold. From most to least severe, use `CRITICAL` for fatal errors including failed authentication after recovery, `ERROR` for failed operations, `WARNING` for maintenance and recovery attempts, `INFO` for progress, or `DEBUG` for individual polls. `OFF` disables log forwarding. Verbose levels can report activity even with `events = []`. Console and journal logging are independent of Apprise. The CLI flag `--log-level` overrides `ONLEIHARR_LOG_LEVEL`, which overrides `general.log_level`. The default is `INFO`. Valid console levels are `DEBUG`, `INFO`, `WARNING`, `ERROR` and `CRITICAL`. At `INFO`, each successful watch logs a local summary. The first successful poll establishes the baseline. Later summaries count new items after stock filtering, including unmatched titles even when their notifications are disabled. HTTP request lines require console level `DEBUG` and may include account identifiers.

Set `attach_downloads = false` under `[notification]` to withhold downloaded files from all targets. File attachments are enabled by default. Covers, titles and links may still be sent. Local downloads continue as usual.

Forwarding starts after configuration and Apprise initialization for `watch` and `watch --once`. Manual commands stay local. Diagnostics omit tracebacks and mask nonnumeric arguments. Identical forwarded diagnostics are suppressed for 15 minutes within a run. Critical alerts bypass suppression. A service restart starts a new run.

Use `onleiharr watch --test-notification --once` or set `test_notification = true` to send one test before login, regardless of filters or available media. The watcher then continues normally.

`ONLEIHARR_NOTIFICATION_EVENTS` accepts a comma-separated list. An empty value disables all media events. New environment settings override TOML. Legacy `gourou.lendings_notify` and `ONLEIHARR_GOUROU_LENDINGS_NOTIFY` select My Media notifications only when neither new event setting is present. Remove the unused `notification.email` and `ONLEIHARR_EMAIL` settings. They never configured a mail destination.

## Systemd
- Install user unit: `onleiharr --install-as-user-systemd`
- Reload and enable: `systemctl --user daemon-reload && systemctl --user enable --now onleiharr`
- Logs: `journalctl --user -u onleiharr -f`

### Failed automatic loans and reservations

The watcher makes up to `general.max_action_attempts` attempts per new title (default 3, minimum 1). After a rejection or a failed connection or token refresh before submission, it waits at least 15 minutes before trying again, then at least one hour between further attempts. A retry requires the title to appear in a later poll. Maintenance and login recovery do not consume attempts. Restarting the watcher primes the catalogue as usual and discards pending retries.

With `new_media` enabled, the first rejection announces the retry. A later success or the final failure generates a result message. A limit of 1 produces only the result. If a timeout or server error leaves the outcome unclear, the watcher never resubmits that action. It checks My Media immediately and, for loans, on up to two more polls even if the title leaves the search results. When My Media confirms a lending request, the watcher attempts the usual download immediately, even if periodic My Media polling is disabled. For reservations it checks once for a resulting loan. If no loan can be confirmed, it asks you to check manually. These checks are tracked in memory and are independent of `max_action_attempts`. Failed notification delivery is retried separately with the latest result.

## Docker
Build the image without adding local configuration or session files to the image:

```sh
docker build -t onleiharr .
docker run --rm \
  -v "$HOME/.config/onleiharr:/config" \
  onleiharr
```

The container reads `/config/onleiharr.toml`. Keep `session.json` in the same
mounted directory when using external OpenID authentication. The configuration
directory is mounted at runtime and is deliberately excluded from the Docker
build context and image layers.

## Development
- Smoke: `python -m py_compile onleiharr/*.py onleiharr/_vendor/onleihe/*.py main.py`
- Install test and build tools in a virtual environment with `python -m pip install -e '.[test]' build twine`.
- Run the CI tests with `python -m pytest -m 'not browser and not private_live and not invasive_live'`.
- Build in a clean checkout with `python -m build` and check both distributions with `python -m twine check --strict dist/*`.

### Local browser tests

The separate browser job uses Python 3.14 and dummy credentials with a local
HTTP server. In a virtual environment, run the following commands.

```sh
python -m pip install -e '.[test,external-auth]'
python -m playwright install chromium
python -m pytest --run-browser --durations=10 -rP -m 'browser and not private_live and not invasive_live'
```

Browser tests use the Chromium version installed by Playwright. Add
`--system-browser` to the pytest command to test your installed Chromium or
Chrome instead. Onleiharr itself still prefers the system browser.

### Test a CI build

[CI runs](https://github.com/nzb-tuxxx/Onleiharr/actions/workflows/ci.yml) test
Python 3.10 through 3.14 on PRs targeting `main`, pushes to `main` and manual
runs. Sign in to GitHub and open a run's summary. Download the wheel or the
source distribution directly within 30 days. Check the test results separately,
since the build runs in parallel. Only install code you trust.

A PR wheel identifies the PR and the tested merge commit. For example, use the
actual downloaded filename in place of the sample below.

```bash
pipx install --suffix=-ci --force ./onleiharr-0.3.1.dev2+pr42.g9876543-py3-none-any.whl
onleiharr-ci --version
```

The suffix keeps the test executable separate. Use `-c` with a separate config
when testing account operations. Remove the test installation with
`pipx uninstall onleiharr-ci`.

### Publish a release

Once CI passes on `main`, open [GitHub Releases](https://github.com/nzb-tuxxx/Onleiharr/releases/new).
Create a new tag targeting `main` and generate the release notes. Use
`v0.3.0` for the first stable v3 release. For a future beta or release candidate,
use a tag such as `v0.4.0b1` or `v0.4.0rc1` and select **Set as a pre-release**.

**Publish release** triggers CI and automatically uploads the checked wheel
and source distribution to PyPI. A draft or a tag push alone does not publish.
Check the workflow result and the [PyPI files](https://pypi.org/project/onleiharr/#files).
If validation fails, the GitHub release remains visible. Retry transient errors
in Actions and use a new version for code corrections.

## Runtime Behavior
- First poll primes the in-memory cache without sending new-media notifications.
- Later polls notify on new watched media.
- Product watches are treated as explicit wanted media.
- Category watches require keyword matches for automatic loans and reservations.
- My-media polling uses the v3 API to find fulfilled loans with ACSM links.

## License
MIT
