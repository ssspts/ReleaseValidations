# Deployment Check Framework

Verifies a deployment across multiple servers by reading UNC paths
(`\\servername\...`) directly — the same access you use manually via
Windows Run. Checks files/folders/logs under any path you list, reports
existence, last-modified date, version, and (for logs) content, and
produces one combined HTML report.

**Must run on Windows** (or any machine with the shares mapped/reachable),
because `\\servername` UNC paths only resolve there. Requires Python 3.8+
— no extra packages to install.

## Config model — one JSON file per app

Each app (`AppA`, `AppB`, ...) gets its own config file, fully self
contained — nothing is shared or referenced across app files, even if two
apps happen to run a "same-named" service. See `examples/app_a.example.json`
and `examples/app_b.example.json`.

```
app
├── primary_servers   [{ name, unc_base }, ...]   any number
├── backup_servers    [{ name, unc_base }, ...]   any number
├── services
│     <service name>: { checks: [ ... ] }         one entry per service
└── overrides
      <service name>:
        <server name>: { checks: [...], field_overrides: [...] }
```

- Every check in a service's `checks` list is evaluated against **every**
  server in `primary_servers` + `backup_servers` for that app.
- `overrides` is for the exception, not the rule: a specific server that
  needs one extra check (`checks`) or a different value on an existing
  check (`field_overrides`, matched by the check's `id`).
- Give every check a stable `id` — it's how `field_overrides` targets it.

### Check types

| `type` | What it checks |
|---|---|
| `file` | A specific file — existence, modified date, version |
| `folder_latest` | A folder — existence, and the most recently modified file inside it |
| `log` | A log file — resolved by name/pattern (supports dated filenames), existence, modified date, plus optional content-date and content-pattern checks |

### Common check fields (`file`, `folder_latest`, `log`)

| Field | Meaning |
|---|---|
| `id` | Stable identifier, used by `overrides.field_overrides` |
| `label` | Friendly name shown in the report |
| `path` | Path relative to `unc_base` (file's path, or the folder for `folder_latest`/`log`) |
| `check_exists` | Fail if missing (default true) |
| `check_modified_date` | Report the modified date |
| `expected_modified_after` | **Optional.** Flags FAIL when the actual modified date is earlier. Supports relative-date tokens (below). Leave out to just report the date. |

### `file`-only fields

| Field | Meaning |
|---|---|
| `check_version` | Report a version value |
| `version_method` | `file_version` (Windows VERSIONINFO resource on an .exe/.dll) or `text_file` (regex-extracts from a text file) |
| `version_regex` | Regex for `text_file`, first capture group used. Default: `([\d]+\.[\d]+\.[\d]+)` |
| `expected_version` | **Optional.** Flags FAIL on mismatch. Leave out to just report. |

### `folder_latest`-only fields

| Field | Meaning |
|---|---|
| `file_pattern` | Glob pattern for files to consider (default `*`, e.g. `*.log`) |

### `log`-only fields

| Field | Meaning |
|---|---|
| `filename_pattern` | Exact filename or glob, resolved after token substitution. `"Auth_{date:%Y%m%d}.log"` requires that exact dated file; `"*.log"` picks the most recently modified match, like `folder_latest` |
| `check_content_date` | Scan the file's content (not just its mtime) for the latest timestamp actually printed in it |
| `content_date_regex` | Regex whose first capture group is a date, applied per line |
| `content_date_format` | `strptime` format for that capture group, e.g. `%Y-%m-%d` |
| `expected_content_date_after` | **Optional.** FAIL if the latest content date found is earlier. Supports relative-date tokens |
| `content_scan` | `tail` (default — only the last `content_scan_lines` lines, for large logs) or `full` |
| `content_scan_lines` | Line count for `tail` scan (default 500) |
| `check_content_match` | Validate specific text/patterns appear (or don't) in the log |
| `content_must_contain` | List of regexes/strings — FAIL if any is missing |
| `content_must_not_contain` | List of regexes/strings — FAIL if any is found (e.g. `FATAL`, `ERROR`) |
| `content_match_scope` | `full` (default, scans whatever `content_scan` read) or `since_expected_date` (only lines whose extracted date is ≥ `expected_content_date_after`) |

Plain phrases in `content_must_contain`/`content_must_not_contain` work as-is
(they're matched with `re.search`); escape any regex metacharacters if you
need a literal match.

### Relative-date tokens

Since checks run repeatedly (e.g. daily), dates don't need hand-editing:

| Token | Resolves to |
|---|---|
| `{today}` | Run date, `YYYY-MM-DD` |
| `{today-1}` | Run date minus 1 day (use `+N`/`-N` for other offsets) |
| `{now}` | Run timestamp, `YYYY-MM-DD HH:MM:SS` |
| `{date:FMT}` | Run date formatted with a `strftime` pattern, e.g. `{date:%Y%m%d}` → `20260722` |
| `{date-1:FMT}` | Same, offset by N days |

Usable in `expected_modified_after`, `expected_content_date_after`,
`filename_pattern`, and the `content_must_contain`/`content_must_not_contain`
entries.

**Validation is optional per field, by design:** any `expected_*` field you
omit is reported only (INFO), not validated. Fill in only what you want
enforced.

## Running it

```
python deploy_check.py --config examples/app_a.example.json --open
```

Multiple apps in one run (one combined report, grouped by app):

```
python deploy_check.py --config apps/AppA.json apps/AppB.json --open
```

- Prints pass/fail per check to the console as it runs.
- Writes a timestamped HTML report to `reports/` (or `output_dir` in the
  first config that sets it, or `--output-dir` to override).
- `--open` opens the report in your browser automatically.
- Exit code is non-zero if anything failed or a server was unreachable —
  useful for wiring into a CI/CD pipeline.

## Reading the report

Grouped as App → Server (with a PRIMARY/BACKUP badge) → table of checks,
each row labeled with the service it belongs to. Unreachable servers are
called out clearly instead of showing a table. Status badges:

- **PASS** — matched the expected value you provided
- **FAIL** — missing, didn't match, or a required content pattern
  was absent/present when it shouldn't be
- **INFO** — value found and reported, but no expected value was set
- **SKIP** — nothing to check (e.g. file doesn't exist so version/date
  can't be read)

## Notes / limitations

- `file_version` only works for Windows PE files (.exe, .dll) that embed a
  VERSIONINFO resource. For anything else, use `version_method: "text_file"`
  with a regex.
- Add as many servers, services, and checks as you want — nothing is
  hardcoded to a specific count.
- To add a new kind of check later, extend `run_check()`'s dispatch in
  `deploy_check.py`; the result/report plumbing already supports arbitrary
  PASS/FAIL/INFO/SKIP fields.
