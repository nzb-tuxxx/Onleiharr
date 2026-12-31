AGENTS GUIDE FOR THIS REPO

Scope
- Audience: agentic coding agents working in this repo.
- Goal: ship changes safely with minimal surprises.
- Language: Python 3.x; packaged CLI watcher and manual downloader.

Repository Map
- onleiharr/cli.py: argparse subcommands, logging, watcher loop, manual downloads, and lend/reserve logic.
- onleiharr/notifications.py: Apprise targets, media events, attachments, watcher log forwarding and delivery safeguards.
- onleiharr/config.py: TOML config loading, env/CLI precedence, default config generation.
- onleiharr/gourou.py: libgourou command wrappers for ACSM download, ADEPT, and optional DRM removal.
- onleiharr/_vendor/onleihe/: vendored Onleihe v3 API client based on httpx2.
- pyproject.toml: hatchling/hatch-vcs packaging metadata, console entrypoint `onleiharr`.
- requirements.txt: runtime deps (apprise, httpx2, tomli for Python < 3.11).
- tests/: pytest coverage for config, watcher/download behavior, Gourou readiness, and vendored API-facing behavior.
- onleiharr.toml: user runtime config; may contain secrets; do not commit.
- apprise.yml: legacy Apprise config; optional.

Environment Assumptions
- Linux, Python 3.10+ available; install deps via pip/pipx.
- Network access required for Onleihe API and notifications.
- Config files may contain secrets; do not commit.

Build / Run / Lint / Test Commands
- Install deps: `pipx install onleiharr` or `pip install -r requirements.txt`.
- Run watcher: `onleiharr watch` or `onleiharr -c path/to/onleiharr.toml watch`.
- Manual download: `onleiharr download PRODUCT_ID` or `onleiharr download URL`.
- Bare `onleiharr` runs the wizard only in an interactive terminal with no config, then prints example commands and exits. Otherwise it prints help. `onleiharr --help` always shows help.
- Source shim: `python main.py`.
- Quick smoke: `python -m py_compile onleiharr/*.py onleiharr/_vendor/onleihe/*.py main.py`.
- Test setup: `python -m pip install -e '.[test]' build twine`.
- CI tests: `python -m pytest -m 'not browser and not private_live and not invasive_live'`.
- Browser tests: install `python -m pip install -e '.[test,external-auth]'` and `python -m playwright install chromium`, then run `python -m pytest --run-browser --durations=10 -rP -m 'browser and not private_live and not invasive_live'` with dummy credentials only. Tests default to managed Chromium. Add `--system-browser` to check a local Chromium or Chrome installation.
- Single pytest pattern: `pytest tests/test_file.py -k name_substring`.
- Lint optional: `pip install ruff` then `ruff check .`.
- Format optional: `pip install black` then `black onleiharr tests *.py`.
- Build: `python -m build` then `python -m twine check --strict dist/*`.
- Docker build: `docker build -t onleiharr .`.

GitHub Actions and releases
- Validate workflows with `actionlint`. CI tests Python 3.10 through 3.14 and builds both distributions in parallel. The separate Chromium job runs on Python 3.14. Keep all three jobs required by `CI passed`.
- After a successful run, configure a main ruleset requiring PRs and an up-to-date `CI passed` check, blocking force pushes and deletion. No additional review is required.
- Preserve the original wheel and sdist filenames with separate unarchived uploads. PR versions include the PR number and checked-out merge commit hash. Test downloaded wheels with `pipx install --suffix=-ci --force ./<wheel>.whl` and `onleiharr-ci --version`.
- Configure the GitHub environment `pypi` for tags `v*` only, without an approval gate. Register the PyPI Trusted Publisher for `nzb-tuxxx/Onleiharr`, workflow `release.yml`, environment `pypi`. Only the publish job needs OIDC write access.
- Publish through GitHub Releases targeting main. Set the pre-release checkbox for alpha, beta and RC tags. CI validates the tag against both distributions before publishing directly to PyPI. Never publish PR or development builds.

Configuration Expectations
- `onleiharr.toml` must define:
  - [general]: poll_interval_secs, log_level (console and journal, default INFO), watch_product_ids (optional list), and keyword_match_mode (`contains` or `word_start`, optional).
  - [[watch_categories]]: category_ids/category_urls plus keywords for each category watch, optional notify_unmatched (default true).
  - [notification]: optional urls or apprise_config_path, events (new_media and my_media_download by default), log_level (CRITICAL by default), test_notification.
  - [credentials]: host, auth_type, onleihe_name or onleihe_id, and library_name or library_id; UPA also needs username/password, while OpenID uses a persisted session_path.
- Optional `[external_auth]` for Munich OpenID only. Defaults are `auto_login = false`, `headless = true`, `timeout_secs = 120.0`, and `max_login_attempts = 5`. For automated login, `ONLEIHARR_EXTERNAL_USERNAME` and `ONLEIHARR_EXTERNAL_PASSWORD` override the section's username and password individually. Never write these credentials from the wizard.
- Keep Playwright optional. Prefer system Chromium/Chrome and support managed Chromium. Auto-login attempts share a limit across an interrupted watch cycle. Preserve one recovery for UPA. Interactive `--login` must work without the service’s external credentials. Use one deadline for each automated browser attempt and validate form destinations before entering credentials.
- Env overrides: `ONLEIHARR_CONFIG`, `ONLEIHARR_USERNAME`, `ONLEIHARR_PASSWORD`, `ONLEIHARR_HOST`, `ONLEIHARR_ONLEIHE_NAME`, `ONLEIHARR_ONLEIHE_ID`, `ONLEIHARR_LIBRARY_NAME`, `ONLEIHARR_LIBRARY_ID`, `ONLEIHARR_AUTH_TYPE`, `ONLEIHARR_SESSION_PATH`, `ONLEIHARR_WATCH_PRODUCT_IDS`, `ONLEIHARR_NOTIFICATION_EVENTS`, `ONLEIHARR_NOTIFICATION_LOG_LEVEL`, `ONLEIHARR_APPRISE_URLS`, `ONLEIHARR_APPRISE_CONFIG`, `ONLEIHARR_POLL_INTERVAL`, `ONLEIHARR_LOG_LEVEL`, `ONLEIHARR_TEST_NOTIFICATION`, `ONLEIHARR_NOTIFICATION_ATTACH_DOWNLOADS`, and the `ONLEIHARR_GOUROU_*` variables.
- `watch_product_ids` are explicit product/series watches and do not use keyword checks.
- `watch_categories` use the vendored API for category tree IDs (`categories=`) or Thema hierarchy searches (`categoryId=`) in separate watches. Accept HTTP URLs with a warning and supplemental filter or sort URLs when the watch supplies a category elsewhere. Always sort descending using only the watch’s explicit `sort_field` (`licence.stockChangedTimestamp` by default or `publicationDate`). Ignore URL sorting and warn once per watch on conflicts. Keep both wizard modes and the config loader on the same validation path. Apply global keyword_match_mode to both search types.
- Do not add backward compatibility for old Onleihe v1/v2 frontend URLs unless explicitly requested.

Runtime Behaviors to Preserve
- Main loop polls configured product/category watches, caches known product ids, sends notifications on new items.
- The explicit watcher command is `onleiharr watch`; installed user systemd units must use it.
- Bound automatic lending and reservation attempts per title with `general.max_action_attempts` (default 3). Retry rejections after 15 minutes and then hourly. Reconcile uncertain outcomes without resubmitting. Track the actual action in memory and check My Media up to three times for loans or once for reservations, including fallback reservations. Keep pending delivery separate and report first failure and final outcome through `new_media`.
- Product watches auto-lend/reserve without keyword filtering.
- Category watches auto-lend/reserve only after keyword match.
- For stock-sorted categories, keep the newest valid stock timestamp from each watch's first successful page in memory before keyword filtering. Suppress older arrivals for both media events and new actions. Preserve pending retries and ID-based handling for ties, unknown dates and other sorts.
- Apprise notifications are HTML-rich strings; keep formatting intact.
- Missing notification targets must not crash the watcher; log skipped notifications instead.
- My-media/lendings polling uses the v3 API, not HTML scraping.
- libgourou is optional; without binaries, notification and auto-lend/reserve still work.
- Manual downloads reuse the normal config and UPA/OpenID login/session handling.
- Manual downloads validate `acsmdownloader`, ADEPT activation, and the output directory before login or account mutation.
- Product containers offer an interactive media choice; non-interactive callers must provide an individual product id.
- Existing lendings may be downloaded but must never be returned automatically. Only a lending created by the current download command may be returned.
- A newly created lending requires a verified `lend_id` before ACSM download; controlled failures after lending must still attempt its return.
- Automatic returns never delete the downloaded local file; preserve the user-facing legal warning.

User systemd Installer
- `--install-as-user-systemd` overwrites the existing user unit and writes an explicit `watch` command.
- The installer does not run `systemctl --user daemon-reload`, enable, or restart automatically; keep the printed follow-up commands accurate.

Vendored API Rules
- The vendored client lives under `onleiharr/_vendor/onleihe`.
- Onleiharr code imports it via `onleiharr._vendor.onleihe`, not top-level `onleihe`.
- If API behavior is missing, adjust the vendored client cleanly; do not add API payload workarounds in watcher logic.
- Keep httpx2 timeouts/retries bounded and avoid logging tokens or credentials.

Coding Style
- Follow PEP8; prefer Black-compatible formatting.
- Imports: standard library, third-party, local; one per line; no wildcard imports.
- Types: use annotations when editing/adding functions.
- Naming: snake_case for functions/vars; PascalCase for classes; constants in CAPS.
- Strings: use double quotes where existing files do; f-strings for interpolation.
- Prefer explicit `is None` checks for optionals.
- Keep I/O at top-level; avoid side effects on import beyond config parsing.

Error Handling
- Network calls go through the vendored httpx2 API client.
- Avoid swallowing unexpected exceptions silently; log meaningful context without secrets.
- Mutating API calls (`lend`, `reserve`, returns) must remain bounded and intentional.
- Do not expose usernames, passwords, tokens, ACSM URLs, or full API responses in normal logs.

Watcher logging and notifications
- Choose the level by the outcome. The watcher forwards records at or above `notification.log_level` to Apprise. `OFF` disables forwarding. Keep the console threshold independent. Resolve `--log-level` before `ONLEIHARR_LOG_LEVEL`, then `general.log_level`, then `INFO`.
- `DEBUG` for HTTP request lines and continued maintenance. Log per-watch summaries locally at `INFO`. Omit new counts on the first successful poll of each source, including recovery. Exclude retries and suppressed backfill from new counts.
- `INFO` for normal milestones such as cache priming, successful downloads, maintenance ending and successful reauthentication.
- `WARNING` when the watcher can adapt, wait or recover. Examples include entering maintenance, starting a fresh login and an unavailable optional downloader.
- `ERROR` for a failed operation while the watcher can continue or retry. Examples include one failed API request, download or automated login attempt. Use `logger.exception` only when a local traceback is useful and safe.
- `CRITICAL` for terminal watcher failures or a condition that requires user intervention. Examples include an unusable OpenID session after recovery is exhausted, rejected UPA credentials, fatal startup errors and unexpected crashes. Let auth failures reach the recovery logic before catching broader API exceptions. Emit one terminal record in `run_loop`, preserve the failure exit status and include safe recovery instructions. A successful retry, normal exit or Ctrl+C never warrants a critical alert.
- For automatic account actions log the title, action and attempt locally. Use bounded technical message IDs or transport error types. For unexpected failures include frame locations only, without exception text or source lines.
- Keep watcher log templates literal. Pass variable data as separate %-arguments. Apprise keeps numeric arguments and masks other arguments. Never embed credentials, URLs with tokens, raw responses or exceptions in templates or custom notification bodies. Keep delivery diagnostics local to prevent recursion. Review and test new logger names before allowing forwarding.
- Keep `notification.attach_downloads` enabled by default and commented out in generated configs. Disabling it suppresses downloaded files for new_media and my_media_download while preserving covers.
- `unmatched_media` is opt-in via notification.events. Respect each category’s notify_unmatched flag. Deduplicate by product, prefer product/keyword matches and keep unmatched notices independent of account actions, retries and downloads.
- Route media through `notifications.notify`. A disabled event counts as handled. Preserve lending, retries, downloads and cache state independently of the event filter. Keep deprecated notification keys read-only for migration. Test enabled, suppressed, recovered and terminal paths with mocked Apprise.

Testing Guidance
- Prefer mocked tests for API behavior; avoid live calls in default pytest.
- Live private tests must be opt-in and use environment credentials.
- Invasive live tests must require a separate explicit opt-in flag.
- If Onleihe API behavior is unclear, verify it with real live credentials/data instead of guessing payloads, status codes, or error messages.
- Achim defaults are acceptable as non-secret public examples.

Git Hygiene for Agents
- Never commit secrets.
- Check `git status` before commits.
- Avoid force pushes; do not amend unless user asks.
- Do not revert user changes unless explicitly requested.

Documentation Updates
- Keep this guide and README in sync with config, dependency, and command changes.
- Record new commands for lint/test/build when introduced.
