# Notification integration with [OIDC autologin, PR #11](https://github.com/nzb-tuxxx/Onleiharr/pull/11)

Reviewed against `pr-11-ci` at `f79bde1`. The notification feature works independently on `main` at `eb416de`. The combined implementation is on the local branch `integration/pr-11-notifications`.

## Recovery and logging

Keep PR #11's `recover_authentication` and shared attempt counter across startup, polling, media actions and My Media. A completed cycle resets the counter. Maintenance consumes no attempts. UPA retains its single retry.

| Outcome | Level and action |
| --- | --- |
| Starting a fresh UPA or automated OIDC login | Keep `WARNING` |
| An automated login failed and another attempt remains | Keep `ERROR` and the attempt numbers |
| Authentication recovered | Keep `INFO` and retry the interrupted operation |
| Final OIDC attempt failed or the budget was already spent | Raise the limit error directly. Skip the redundant attempt message and any announcement of a retry that cannot run. |
| UPA failed again within one cycle | Return `None` without a second error message so the caller re-raises |
| Recovery unavailable or exhausted | Emit one `CRITICAL` in `run_loop`. OpenID includes the manual login and restart commands. |

Keep the explicit `except OnleiheAuthError` before the broader API catch during My Media initialization. Remove PR #11's now unreachable conditional re-raise inside the API catch. Keep authentication failures from ACSM retrieval visible to the same recovery path.

## Merge and verification

Retain the external authentication instructions and example from PR #11 in README and AGENTS. Use the centralized notification example and environment variables from the feature branch. Remove the old `lendings_notify` example. The renewal message requires configured targets and a log level other than `OFF`.

Use mocked login failures to check successful recovery, exhausted attempts, suppressed alerts and one terminal alert with no credential data. Retain the PR tests for maintenance, bounded retries and avoiding duplicate account actions. With the optional browser dependencies and system Chromium installed, run the combined suite locally.

```sh
python -m pytest -m 'not private_live and not invasive_live' --run-browser --system-browser
```
