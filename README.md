# Deployment Check Framework

Verifies a deployment across multiple servers by reading UNC paths
(`\\servername\...`) directly — the same access you use manually via
Windows Run. Checks files/folders under any path you list (e.g. `Apps`,
`Logs`), reports existence, last-modified date, and version, and produces
an HTML report.

**Must run on Windows** (or any machine with the shares mapped/reachable),
because `\\servername` UNC paths only resolve there. Requires Python 3.8+
— no extra packages to install.

## 1. Set up your config

Copy `config.example.json` to `config.json` and edit it:

```json
{
  "name": "PROD-APP01",
  "unc_base": "\\\\PROD-APP01\\C$\\Deployments",
  "checks": [ ... ]
}
```

- `servers`: one entry per server. `unc_base` is the root UNC path for that
  server — the same one you'd type into Windows Run.
- `checks`: one entry per file or folder you want to verify, evaluated
  relative to `unc_base`.

### Check types

| `type` | What it checks |
|---|---|
| `file` | A specific file — existence, modified date, version |
| `folder_latest` | A folder — existence, and the most recently modified file inside it (use for `Logs`) |

### Check fields

| Field | Meaning |
|---|---|
| `label` | Friendly name shown in the report |
| `path` | Path relative to `unc_base`, e.g. `Apps\MyApp\MyApp.exe` |
| `check_exists` | Fail if missing (default true) |
| `check_modified_date` | Report the modified date |
| `expected_modified_after` | **Optional.** If set, flags FAIL when the actual modified date is earlier. Leave out to just report the date with no pass/fail. |
| `check_version` | Report a version value |
| `version_method` | `file_version` (reads the Windows version resource of an .exe/.dll) or `text_file` (regex-extracts a version string from a text file) |
| `version_regex` | Regex for `text_file` method, first capture group is used. Default: `([\d]+\.[\d]+\.[\d]+)` |
| `expected_version` | **Optional.** If set, flags FAIL on mismatch. Leave out to just report the version found. |
| `file_pattern` | For `folder_latest`, glob pattern for files to consider (default `*`, use `*.log` for logs) |

**Validation is optional per field, by design:** any `expected_*` field
you omit is simply reported (marked INFO), not validated. Fill in only the
fields you actually want enforced.

## 2. Run it

```
python deploy_check.py --config config.json --open
```

- Prints pass/fail per check to the console as it runs.
- Writes a timestamped HTML report to `reports/` (configurable via
  `output_dir`).
- `--open` opens the report in your browser automatically.
- Exit code is non-zero if anything failed or a server was unreachable —
  useful if you want to wire this into a CI/CD pipeline later.

## 3. Reading the report

Each server gets its own section. Unreachable servers (share not
accessible from this machine) are called out clearly instead of showing a
table. Each check row shows: exists, modified date, expected date (if
you set one), version, expected version (if you set one), and an overall
status badge:

- **PASS** — matched the expected value you provided
- **FAIL** — missing, or didn't match the expected value
- **INFO** — value found and reported, but no expected value was set (not validated)
- **SKIP** — nothing to check (e.g. file doesn't exist so version/date can't be read)

## Notes / limitations

- `file_version` only works for Windows PE files (.exe, .dll) that embed a
  VERSIONINFO resource. For anything else (a JAR, a plain script, a
  deployment manifest), use `version_method: "text_file"` with a regex
  matching whatever version string appears in a companion file.
- Add as many servers and checks as you want — the config and report both
  scale to any number of servers.
- To add a new kind of check later (checksum, file count threshold, etc.)
  extend `run_check()` in `deploy_check.py`; the report/status plumbing
  already supports arbitrary PASS/FAIL/INFO fields.
