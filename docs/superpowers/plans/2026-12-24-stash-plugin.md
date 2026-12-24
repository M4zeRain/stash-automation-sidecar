# Stash plugin 4.8 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Show the sidecar's health, subtitle queue, and per-file subtitle state inside Stash, without being able to change anything.

**Architecture:** The sidecar gains an opt-in, read-only HTTP API. A Stash plugin script calls it from the Stash container, and a JavaScript file shows the results in the top bar, on a queue page, and in the File Info tab.

**Tech Stack:** Python 3.12 standard library, SQLite, Stash 0.32 `PluginApi` (React, React Bootstrap), no build step.

**Spec:** `docs/superpowers/specs/2026-12-24-stash-plugin-design.md`

## Global Constraints

- No new dependency, database change, host port, or second credential.
- The API is off unless `AUTOMATION_API_PORT` is set. Documentation uses `9998`.
- An API failure never stops scans, subtitle work, or the Docker health check.
- The API key never reaches the browser, a log, or a plugin setting.
- Existing command-line output stays the same.
- Tests use temporary files, fake servers, and disposable databases only.
- New Python modules go in the Dockerfile `COPY` list and `.dockerignore`.

## Verified in a disposable Stash 0.32.1

- With a login enabled, a plugin's session can read `configuration.general.apiKey`. The key is an empty string if none was created.
- `findFiles(ids:)` returns scenes for video files, but one deleted ID makes the whole query fail.
- `runPluginOperation` returns the script's `output` value directly.

## Review Focus

1. A queued video was just deleted from Stash: the page still links the others (Task 4).
2. A file name with quotes, HTML, or non-ASCII characters is shown literally (Tasks 1 and 4).
3. The state database is busy or missing: the API answers with an error and the sidecar carries on (Task 2).
4. Two scene pages are opened quickly: a late answer for the first never shows on the second (Task 4).
5. The sidecar address setting has a trailing slash or is empty (Task 3).

---

### Task 1: Shared queue queries

**Files:** Create `subtitle_status.py`, `tests/test_subtitle_status.py`. Modify `subtitle_maintenance.py`, `Dockerfile`, `.dockerignore`.

**Interfaces, produced:**
- `STATES = ('pending', 'running', 'failed', 'skipped', 'finished', 'not_scheduled')`
- `initialized(db) -> bool`
- `summary(db, now) -> dict` with `pause`, `state`, `active`, `active_backfill`, `staged`, `hold_until` (epoch or `None`)
- `overview(db, now) -> dict`: `summary` plus `initialized`, `counts` (every state, zero included), and `current` (`{'file_id', 'path'}` or `None`)
- `jobs(db, state, *, limit, offset) -> dict` with `total` and `jobs`
- `files(db, media, file_ids) -> list[dict]`

A job has `file_id, path, state, origin, attempts, skip_reason, last_error, language, retry_at, caption_written_at`. `origin` is `new_imports` or `backfill`. Times are UTC ISO strings or `None`. A file has the job fields plus `captions` (`language, written_at, state`) and `saved_copy`. An unlisted ID gives `{'file_id': ID, 'state': 'not_monitored'}`.

- [ ] Write failing tests:
  - `test_older_videos_are_not_scheduled_while_backfill_is_off`: a pending backfill job counts as `not_scheduled` with `subtitle_backfill='0'` and as `pending` with `'1'`; a pending new import is always `pending`.
  - `test_jobs_are_paged_newest_import_first`: three jobs, `limit=2`, `total == 3`, and `offset=2` returns the oldest.
  - `test_caption_date_comes_from_the_written_file`: `written_at` matches the file's modification time.
  - `test_every_caption_of_a_file_is_listed`: an `en` and an `es` output give two entries.
  - `test_captions_are_checked_on_disk`: untouched is `present`; edited and deleted are `changed_or_missing`; without the sentinel, `unavailable`.
  - `test_unknown_files_and_missing_tables`: `not_monitored`, `initialized` false, and all counts zero.
- [ ] Run them and see them fail on the missing module.
- [ ] Implement. Captions are rows with `published=1` for the job's path, checked with `Media.directory` and `subtitle_files.owned`. Make `report` in `subtitle_maintenance.py` print from `summary`.
- [ ] Run the new tests and the existing maintenance tests. Commit.

### Task 2: Sidecar API

**Files:** Create `status_api.py`, `tests/test_status_api.py`. Modify `automation.py`, `Dockerfile`, `.dockerignore`, `docs/configuration.md`.

**Interfaces:**
- Consumes: Task 1.
- Produces: `status_api.start(port_text, db_path, media, info, *, key_path=Path('/run/secrets/stash_api_key'), host='') -> ThreadingHTTPServer | None`. `info` holds `version`, `mode` (`apply` or `dry-run`) and `subtitles_enabled`.
- `GET /v1/status` returns `{"api": 1, "version", "mode", "health", "subtitles": {"enabled", **overview}}`.
- `GET /v1/jobs?state=&limit=&offset=` defaults to 50 and allows 1 to 100. `GET /v1/files?id=` allows 1 to 20 numeric IDs and returns `{"files": [...]}`.
- Errors are `{"error": CODE}`: 401 `unauthorized`, 503 `no_api_key`, 400 `bad_request`, 404 `not_found`, 405 `method_not_allowed`, 503 `unavailable`.

- [ ] Write failing tests against a real server on `127.0.0.1`, port 0:
  - `test_requests_need_the_current_key`: missing and wrong keys get 401, a rewritten key file works at once, and an empty or missing file gives 503 `no_api_key`.
  - `test_status_jobs_and_files`: each path returns its Task 1 data.
  - `test_bad_requests_are_rejected`: unknown state, `limit=0`, `limit=101`, negative offset, no ID, 21 IDs, a non-numeric ID, an unknown path, and `POST`.
  - `test_a_missing_database_does_not_stop_the_server`: 503 `unavailable`, then a normal answer once it exists.
  - `test_the_api_cannot_write`: the connection rejects an `INSERT`.
  - `test_invalid_or_busy_port_is_logged`: `start` returns `None` for `''`, `'abc'`, `'0'`, `'70000'` and a port in use. `''` logs nothing.
  - `test_main_runs_without_the_api`: `main` still reaches its loop when `start` returns `None`.
- [ ] Run them and see them fail.
- [ ] Implement with `ThreadingHTTPServer`, daemon threads, a 10-second socket timeout, `hmac.compare_digest`, `mode=ro` connections, and no request logging. Tests need port 0, so validation of `port_text` and creation of the server are separate functions.
- [ ] Set the version to 4.8 in one `VERSION` constant in `automation.py`, start the API after the watcher, and close it on shutdown.
- [ ] Run the whole suite. Commit.

### Task 3: Plugin script

**Files:** Create `plugin/stash-automation/stash-automation.yml`, `plugin/stash-automation/stash_automation.py`, `tests/test_stash_plugin.py`. Modify `.github/workflows/container-checks.yml` to mount `plugin/` at `/app/plugin` for the tests.

**Interfaces:**
- Consumes: Task 2's paths and errors.
- Produces: `runPluginOperation(plugin_id: "stash-automation", args)` with `operation` set to `status`, `jobs` (`state`, `offset`), or `files` (`ids`). It returns `{"ok": true, "data": ...}` or `{"ok": false, "error": CODE, "detail": TEXT}`, where `CODE` is `unreachable`, `rejected`, `no_api_key`, `mismatch`, `bad_request`, or `sidecar_error`.
- The setting `address` is a string, and empty means `http://stash-automation:9998`.

- [ ] Write failing tests that run the script as a process with JSON on its input, against fake Stash and sidecar servers:
  - `test_operations_reach_the_matching_path`, including the `ApiKey` header and the session cookie sent to Stash.
  - `test_problems_have_their_own_code`: closed port, 401, 503 `no_api_key` from the sidecar as `rejected`, empty key in Stash as `no_api_key`, 404 and `"api": 2` as `mismatch`, invalid JSON as `sidecar_error`.
  - `test_unknown_operations_and_arguments_are_refused` without contacting the sidecar.
  - `test_redirects_are_not_followed` and `test_proxy_settings_are_ignored`.
  - `test_address_with_a_trailing_slash_or_empty`.
  - `test_the_key_is_never_printed` in output or errors, for every case above.
- [ ] Run them and see them fail.
- [ ] Implement with `urllib`. Replace a Stash host of `0.0.0.0`, `::`, or empty with `localhost`. Use 10-second timeouts, and always exit 0 with one JSON object.
- [ ] Run the tests, then the script in the disposable Stash. Commit.

### Task 4: Interface, packaging, and documentation

**Files:** Create `plugin/stash-automation/stash-automation.js`, `plugin/stash-automation/stash-automation.css`, `docs/plugin.md`. Modify `stash-automation.yml`, `scripts/package-release-source.sh`, `scripts/test-rollout.sh`, `.github/workflows/container-checks.yml`, `README.md`, `docs/operations.md`.

**Interfaces:** Consumes Task 3's operation results.

- [ ] Add the packaging check to `scripts/test-rollout.sh`: the bundle has `plugin/stash-automation/` with all four files, and `SHA256SUMS` covers them. See it fail in CI's terms by running the packaging script locally, then export the folder with `git archive`.
- [ ] Add `node --check` for the JavaScript file to the existing "Rehearse the rollout script" job, so the required check names stay the same.
- [ ] Write the interface: one shared status store for both copies of the top bar icon; a panel that opens on click, and closes on Escape or an outside click; the page at `/stash-automation`; and a section appended with `patch.after("SceneFileInfoPanel")` that loads when a `ResizeObserver` sees the tab open. Text goes through React, never `innerHTML`. Each part is registered separately, so one failure leaves the others working.
- [ ] Look up scenes with `findFiles(ids:)`. If that fails, look the files up one by one and show the missing ones without a link.
- [ ] Use the messages from the spec's table word for word.
- [ ] Check in the disposable Stash with a disposable sidecar API, at 1280 and 390 pixels wide: icon and dot, panel, every filter, paging, a deleted file, a file name containing `<b>"ž"`, a scene with two files, fast switching between scenes, the sidecar stopped, the wrong key, and no console errors. Confirm that other pages send one status call per load.
- [ ] Write `docs/plugin.md` (install, update, remove, pin the Stash version, messages) and link it from the README. Commit.

### Finish

- [ ] Run the whole suite, `shellcheck`, and one review of the full branch by a fresh reviewer. Fix confirmed problems.
- [ ] Open a pull request, merge after the required checks pass, build and verify the release bundle, and hand over the rollout and install steps.
