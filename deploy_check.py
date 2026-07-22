#!/usr/bin/env python3
"""
deploy_check.py
================
Multi-app, multi-server deployment verification tool.

Config model (one JSON file per app):
  - primary_servers / backup_servers: named servers with a UNC base path.
  - services: named groups of checks (file / folder_latest / log) that must
    be found on every server in this app after deployment.
  - overrides: per (service, server) additions or field-level overrides for
    the rare server that needs something extra or different.

Connects to servers via UNC paths (\\\\servername\\share), evaluates the
effective checks for each server, and produces a combined HTML report
grouped by App > Server > Service.

Usage:
    python deploy_check.py --config apps/AppA.json apps/AppB.json --open

Requires: Python 3.8+. Run this ON WINDOWS (or a machine with access to the
UNC shares) so \\\\servername paths resolve. No third-party packages required.
"""

import argparse
import ctypes
import datetime
import fnmatch
import html
import json
import os
import re
import sys
import webbrowser
from pathlib import Path

IS_WINDOWS = sys.platform.startswith("win")

# --------------------------------------------------------------------------
# Date parsing / formatting / relative-token resolution
# --------------------------------------------------------------------------

DATE_FORMATS = [
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d",
    "%m/%d/%Y %H:%M",
    "%m/%d/%Y",
]


def parse_date(value):
    """Parse a user-supplied (or token-resolved) date string."""
    if not value:
        return None
    for fmt in DATE_FORMATS:
        try:
            return datetime.datetime.strptime(value, fmt)
        except ValueError:
            continue
    raise ValueError(
        f"Could not parse date '{value}'. Use formats like "
        f"'2026-07-20' or '2026-07-20 14:30'."
    )


def fmt_dt(dt):
    return dt.strftime("%Y-%m-%d %H:%M:%S") if dt else ""


_DATE_FMT_RE = re.compile(r"\{date([+-]\d+)?:([^}]+)\}")
_TODAY_RE = re.compile(r"\{today([+-]\d+)?\}")
_NOW_RE = re.compile(r"\{now\}")


def resolve_tokens(text, run_time):
    """Resolve relative-date tokens so configs don't need daily hand-edits.

    {today}       -> run date, YYYY-MM-DD
    {today-1}     -> run date minus 1 day
    {now}         -> run timestamp, YYYY-MM-DD HH:MM:SS
    {date:FMT}    -> run date formatted with FMT (strftime)
    {date-1:FMT}  -> run date minus 1 day, formatted with FMT
    """
    if not isinstance(text, str):
        return text

    def date_fmt_sub(m):
        offset = int(m.group(1)) if m.group(1) else 0
        d = run_time + datetime.timedelta(days=offset)
        return d.strftime(m.group(2))

    def today_sub(m):
        offset = int(m.group(1)) if m.group(1) else 0
        d = run_time + datetime.timedelta(days=offset)
        return d.strftime("%Y-%m-%d")

    text = _DATE_FMT_RE.sub(date_fmt_sub, text)
    text = _TODAY_RE.sub(today_sub, text)
    text = _NOW_RE.sub(run_time.strftime("%Y-%m-%d %H:%M:%S"), text)
    return text


# --------------------------------------------------------------------------
# Windows file-version lookup (pure ctypes, no pywin32 dependency)
# --------------------------------------------------------------------------

def get_windows_file_version(path):
    """Return 'major.minor.build.revision' from a PE file's VERSIONINFO
    resource (e.g. an .exe or .dll), or None if unavailable / not Windows."""
    if not IS_WINDOWS:
        return None
    try:
        version = ctypes.windll.version
        size = version.GetFileVersionInfoSizeW(str(path), None)
        if not size:
            return None
        res = ctypes.create_string_buffer(size)
        if not version.GetFileVersionInfoW(str(path), 0, size, res):
            return None
        r = ctypes.c_void_p()
        l = ctypes.c_uint()
        if not version.VerQueryValueW(res, "\\", ctypes.byref(r), ctypes.byref(l)):
            return None

        class VS_FIXEDFILEINFO(ctypes.Structure):
            _fields_ = [
                ("dwSignature", ctypes.c_uint32),
                ("dwStrucVersion", ctypes.c_uint32),
                ("dwFileVersionMS", ctypes.c_uint32),
                ("dwFileVersionLS", ctypes.c_uint32),
                ("dwProductVersionMS", ctypes.c_uint32),
                ("dwProductVersionLS", ctypes.c_uint32),
                ("dwFileFlagsMask", ctypes.c_uint32),
                ("dwFileFlags", ctypes.c_uint32),
                ("dwFileOS", ctypes.c_uint32),
                ("dwFileType", ctypes.c_uint32),
                ("dwFileSubtype", ctypes.c_uint32),
                ("dwFileDateMS", ctypes.c_uint32),
                ("dwFileDateLS", ctypes.c_uint32),
            ]

        info = ctypes.cast(r, ctypes.POINTER(VS_FIXEDFILEINFO)).contents
        ms, ls = info.dwFileVersionMS, info.dwFileVersionLS
        return f"{ms >> 16}.{ms & 0xFFFF}.{ls >> 16}.{ls & 0xFFFF}"
    except Exception:
        return None


def list_directory(path):
    """Return a sorted list of {name, modified_date, size} for files directly
    inside path, or None if path doesn't exist / can't be listed."""
    try:
        if not path or not os.path.isdir(path):
            return None
        items = []
        for name in os.listdir(path):
            full = os.path.join(path, name)
            if os.path.isfile(full):
                items.append({
                    "name": name,
                    "modified_date": datetime.datetime.fromtimestamp(os.path.getmtime(full)),
                    "size": os.path.getsize(full),
                })
        items.sort(key=lambda f: f["name"].lower())
        return items
    except Exception:
        return None


def fmt_size(n):
    if n is None:
        return ""
    size = float(n)
    for unit in ["B", "KB", "MB", "GB"]:
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024


def get_text_file_version(path, regex):
    try:
        text = Path(path).read_text(errors="ignore")
        m = re.search(regex, text)
        return m.group(1) if m else None
    except Exception:
        return None


def safe_join(base, *parts):
    """Join a UNC base with relative path parts.

    Plain os.path.join on Windows silently drops everything past the drive
    (e.g. \\SERVER\\C$) when a later part starts with a backslash/slash,
    treating it as "rooted" — so a stray leading slash in a config value
    quietly truncates unc_base instead of erroring. Stripping any leading
    slash from each part before joining avoids that trap.
    """
    base = str(base).strip().rstrip("\\/")
    cleaned = [str(p).strip().lstrip("\\/") for p in parts if p]
    return os.path.join(base, *cleaned) if cleaned else base


def find_matching_file(folder, resolved_pattern):
    """Resolve a (token-substituted) filename pattern to a single file.

    If the pattern has no glob metacharacters, treat it as an exact filename
    (e.g. an expected dated log name). Otherwise glob-match within the folder
    and pick the most recently modified match.
    """
    if not folder or not os.path.isdir(folder):
        return None
    has_wildcard = any(c in resolved_pattern for c in "*?[")
    if not has_wildcard:
        candidate = safe_join(folder, resolved_pattern)
        return candidate if os.path.isfile(candidate) else None
    candidates = [
        f for f in os.listdir(folder)
        if fnmatch.fnmatch(f, resolved_pattern) and os.path.isfile(os.path.join(folder, f))
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda f: os.path.getmtime(os.path.join(folder, f)), reverse=True)
    return os.path.join(folder, candidates[0])


def read_lines(path, scan_mode="tail", tail_lines=500):
    try:
        with open(path, "r", errors="ignore") as f:
            lines = f.readlines()
    except Exception:
        return []
    if scan_mode == "tail":
        return lines[-tail_lines:]
    return lines


def extract_content_dates(lines, regex, fmt):
    """Return [(datetime, line), ...] for lines whose regex capture group
    parses cleanly under fmt. Lines that don't match, or don't parse, are
    silently skipped (not every log line carries a timestamp)."""
    found = []
    pattern = re.compile(regex)
    for line in lines:
        m = pattern.search(line)
        if not m:
            continue
        try:
            found.append((datetime.datetime.strptime(m.group(1), fmt), line))
        except (ValueError, IndexError):
            continue
    return found


def check_content_patterns(lines, must_contain, must_not_contain):
    """must_contain/must_not_contain entries are treated as regexes (a plain
    phrase like 'Service started' works fine as-is; use re.escape in the
    config value if you need to match literal regex metacharacters)."""
    joined = "".join(lines)
    missing = [p for p in must_contain if not re.search(p, joined)]
    found_bad = [p for p in must_not_contain if re.search(p, joined)]
    return missing, found_bad


# --------------------------------------------------------------------------
# Core check logic
# --------------------------------------------------------------------------

STATUS_ORDER = {"FAIL": 3, "INFO": 2, "SKIP": 1, "PASS": 0}


def worst_status(statuses):
    statuses = [s for s in statuses if s]
    if not statuses:
        return "SKIP"
    return max(statuses, key=lambda s: STATUS_ORDER.get(s, 0))


def new_result(check, ctype):
    return {
        "id": check.get("id"),
        "label": check.get("label", check.get("id", check.get("path", "unnamed check"))),
        "path": check.get("path"),
        "full_path": None,
        "type": ctype,
        "exists": None,
        "exists_status": "SKIP",
        "matched_filename": None,
        "filename_pattern": None,
        "modified_date": None,
        "expected_modified_after": None,
        "modified_status": None,
        "version": None,
        "expected_version": check.get("expected_version"),
        "version_status": None,
        "file_count": None,
        "dir_listing": None,
        "dir_listing_path": None,
        "latest_content_date": None,
        "expected_content_date_after": None,
        "content_date_status": None,
        "content_missing_patterns": None,
        "content_forbidden_found": None,
        "content_match_status": None,
        "error": None,
    }


def apply_modified_date_check(result, check, run_time, exists):
    expected_raw = check.get("expected_modified_after")
    expected = resolve_tokens(expected_raw, run_time) if expected_raw else None
    result["expected_modified_after"] = expected
    if check.get("check_modified_date", bool(expected_raw)):
        if result["modified_date"] is None:
            result["modified_status"] = "SKIP" if not exists else "INFO"
        elif expected:
            expected_dt = parse_date(expected)
            result["modified_status"] = "PASS" if result["modified_date"] >= expected_dt else "FAIL"
        else:
            result["modified_status"] = "INFO"


def apply_version_check(result, check):
    if check.get("check_version"):
        if result["version"] is None:
            result["version_status"] = "INFO"
        elif check.get("expected_version"):
            result["version_status"] = "PASS" if str(result["version"]) == str(check["expected_version"]) else "FAIL"
        else:
            result["version_status"] = "INFO"


def run_file_check(server_base, check, run_time):
    result = new_result(check, "file")
    rel_path = check["path"]
    full_path = safe_join(server_base, rel_path)
    result["full_path"] = full_path
    exists = False
    try:
        listing_dir = os.path.dirname(full_path)
        result["dir_listing_path"] = listing_dir
        result["dir_listing"] = list_directory(listing_dir)

        exists = os.path.isfile(full_path)
        result["exists"] = exists
        result["matched_filename"] = os.path.basename(full_path) if exists else None
        result["exists_status"] = "PASS" if exists else ("FAIL" if check.get("check_exists", True) else "INFO")

        if exists:
            result["modified_date"] = datetime.datetime.fromtimestamp(os.path.getmtime(full_path))
            if check.get("check_version"):
                method = check.get("version_method", "file_version")
                if method == "file_version":
                    result["version"] = get_windows_file_version(full_path)
                elif method == "text_file":
                    regex = check.get("version_regex", r"([\d]+\.[\d]+\.[\d]+)")
                    result["version"] = get_text_file_version(full_path, regex)

        apply_modified_date_check(result, check, run_time, exists)
        apply_version_check(result, check)

    except Exception as e:
        result["error"] = str(e)

    result["overall_status"] = worst_status([
        result["exists_status"], result["modified_status"], result["version_status"],
        "FAIL" if result["error"] else None,
    ])
    return result


def run_folder_latest_check(server_base, check, run_time):
    result = new_result(check, "folder_latest")
    rel_path = check["path"]
    full_path = safe_join(server_base, rel_path)
    result["full_path"] = full_path
    exists = False
    try:
        result["dir_listing_path"] = full_path
        result["dir_listing"] = list_directory(full_path)

        exists = os.path.isdir(full_path)
        result["exists"] = exists
        result["exists_status"] = "PASS" if exists else ("FAIL" if check.get("check_exists", True) else "INFO")

        if exists:
            pattern = check.get("file_pattern", "*")
            entries = [
                f for f in os.listdir(full_path)
                if fnmatch.fnmatch(f, pattern) and os.path.isfile(os.path.join(full_path, f))
            ]
            result["file_count"] = len(entries)
            if entries:
                mtimes = [(f, os.path.getmtime(os.path.join(full_path, f))) for f in entries]
                latest_name, latest_mtime = max(mtimes, key=lambda x: x[1])
                result["matched_filename"] = latest_name
                result["modified_date"] = datetime.datetime.fromtimestamp(latest_mtime)

        apply_modified_date_check(result, check, run_time, exists)

    except Exception as e:
        result["error"] = str(e)

    result["overall_status"] = worst_status([
        result["exists_status"], result["modified_status"],
        "FAIL" if result["error"] else None,
    ])
    return result


def run_log_check(server_base, check, run_time):
    """file type for logs: dated/glob filename resolution, modified-date
    check, plus optional content-date and content-pattern validation."""
    result = new_result(check, "log")
    rel_folder = check["path"]
    folder = safe_join(server_base, rel_folder)
    result["full_path"] = folder
    resolved_pattern = resolve_tokens(check.get("filename_pattern", "*"), run_time)
    result["filename_pattern"] = resolved_pattern
    exists = False
    lines = []
    content_dates = []

    try:
        result["dir_listing_path"] = folder
        result["dir_listing"] = list_directory(folder)

        matched_path = find_matching_file(folder, resolved_pattern)
        exists = matched_path is not None
        result["exists"] = exists
        result["matched_filename"] = os.path.basename(matched_path) if matched_path else None
        result["exists_status"] = "PASS" if exists else ("FAIL" if check.get("check_exists", True) else "INFO")

        if exists:
            result["modified_date"] = datetime.datetime.fromtimestamp(os.path.getmtime(matched_path))

        apply_modified_date_check(result, check, run_time, exists)

        needs_dates = check.get("check_content_date") or check.get("content_match_scope") == "since_expected_date"
        if exists and (needs_dates or check.get("check_content_match")):
            scan_mode = check.get("content_scan", "tail")
            tail_lines = check.get("content_scan_lines", 500)
            lines = read_lines(matched_path, scan_mode, tail_lines)
            if needs_dates:
                regex = check.get("content_date_regex", r"(\d{4}-\d{2}-\d{2})")
                fmt = check.get("content_date_format", "%Y-%m-%d")
                content_dates = extract_content_dates(lines, regex, fmt)

        if exists and check.get("check_content_date"):
            expected_raw = check.get("expected_content_date_after")
            expected = resolve_tokens(expected_raw, run_time) if expected_raw else None
            result["expected_content_date_after"] = expected
            if content_dates:
                latest_dt, _ = max(content_dates, key=lambda x: x[0])
                result["latest_content_date"] = latest_dt
                if expected:
                    expected_dt = parse_date(expected)
                    result["content_date_status"] = "PASS" if latest_dt >= expected_dt else "FAIL"
                else:
                    result["content_date_status"] = "INFO"
            else:
                result["content_date_status"] = "FAIL" if expected else "INFO"

        if exists and check.get("check_content_match"):
            scope = check.get("content_match_scope", "full")
            if scope == "since_expected_date" and check.get("expected_content_date_after"):
                expected_dt = parse_date(resolve_tokens(check["expected_content_date_after"], run_time))
                scoped_lines = [line for dt, line in content_dates if dt >= expected_dt]
            else:
                scoped_lines = lines

            must_contain = [resolve_tokens(p, run_time) for p in check.get("content_must_contain", [])]
            must_not_contain = [resolve_tokens(p, run_time) for p in check.get("content_must_not_contain", [])]
            missing, found_bad = check_content_patterns(scoped_lines, must_contain, must_not_contain)
            result["content_missing_patterns"] = missing or None
            result["content_forbidden_found"] = found_bad or None
            if missing or found_bad:
                result["content_match_status"] = "FAIL"
            elif must_contain or must_not_contain:
                result["content_match_status"] = "PASS"

    except Exception as e:
        result["error"] = str(e)

    result["overall_status"] = worst_status([
        result["exists_status"], result["modified_status"],
        result["content_date_status"], result["content_match_status"],
        "FAIL" if result["error"] else None,
    ])
    return result


def run_check(server_base, check, run_time):
    ctype = check.get("type", "file")
    if ctype == "log":
        return run_log_check(server_base, check, run_time)
    elif ctype == "folder_latest":
        return run_folder_latest_check(server_base, check, run_time)
    else:
        return run_file_check(server_base, check, run_time)


# --------------------------------------------------------------------------
# App config resolution (servers, services, overrides)
# --------------------------------------------------------------------------

def build_server_list(app_config):
    servers = []
    for s in app_config.get("primary_servers", []):
        servers.append({"name": s["name"].strip(), "unc_base": s["unc_base"].strip(), "role": "primary"})
    for s in app_config.get("backup_servers", []):
        servers.append({"name": s["name"].strip(), "unc_base": s["unc_base"].strip(), "role": "backup"})
    return servers


def resolve_effective_checks(service_checks, overrides_for_service, server_name):
    """base checks, with matching field_overrides applied by check id,
    plus any server-specific additional checks appended."""
    override_entry = (overrides_for_service or {}).get(server_name, {})
    field_overrides = {fo["id"]: fo for fo in override_entry.get("field_overrides", []) if fo.get("id")}

    effective = []
    for chk in service_checks:
        merged = dict(chk)
        fo = field_overrides.get(chk.get("id"))
        if fo:
            merged.update({k: v for k, v in fo.items() if k != "id"})
        effective.append(merged)
    effective.extend(override_entry.get("checks", []))
    return effective


def run_app(app_config, run_time):
    app_name = app_config.get("app", "UNNAMED-APP")
    servers = build_server_list(app_config)
    services = app_config.get("services", {})
    overrides = app_config.get("overrides", {})

    server_results = []
    for server in servers:
        server_result = {
            "app": app_name,
            "name": server["name"],
            "role": server["role"],
            "unc_base": server["unc_base"],
            "reachable": False,
            "checks": [],
            "error": None,
        }
        try:
            server_result["reachable"] = os.path.isdir(server["unc_base"])
        except Exception as e:
            server_result["error"] = str(e)

        if not server_result["reachable"]:
            if not server_result["error"]:
                server_result["error"] = f"Path not reachable: {server['unc_base']}"
            server_results.append(server_result)
            continue

        for service_name, service_def in services.items():
            effective_checks = resolve_effective_checks(
                service_def.get("checks", []), overrides.get(service_name), server["name"]
            )
            for check in effective_checks:
                result = run_check(server["unc_base"], check, run_time)
                result["service"] = service_name
                server_result["checks"].append(result)

        server_results.append(server_result)

    return app_name, server_results


# --------------------------------------------------------------------------
# HTML report
# --------------------------------------------------------------------------

STATUS_COLORS = {
    "PASS": "#1e7e34",
    "FAIL": "#c0392b",
    "INFO": "#8a6d00",
    "SKIP": "#6c757d",
}


def status_badge(status):
    if not status:
        return "-"
    color = STATUS_COLORS.get(status, "#6c757d")
    return f'<span style="background:{color};color:#fff;padding:2px 8px;border-radius:10px;font-size:12px;font-weight:600;">{status}</span>'


def render_file_listing(c):
    listing = c["dir_listing"]
    if listing is None:
        return '<span style="color:#999;">n/a</span>'
    if not listing:
        return '<span style="color:#999;">empty</span>'
    items = "".join(
        f'<li><span class="mono">{html.escape(f["name"])}</span> '
        f'<span style="color:#888;">— {fmt_dt(f["modified_date"])}, {fmt_size(f["size"])}</span></li>'
        for f in listing
    )
    return (
        f'<details><summary>Show {len(listing)} file(s)</summary>'
        f'<ul style="margin:6px 0 0 0;padding-left:18px;">{items}</ul></details>'
    )


def render_modified_cell(c):
    actual = fmt_dt(c["modified_date"]) if c["modified_date"] else "-"
    if c["expected_modified_after"]:
        return f'{actual} <span style="color:#888;">(≥ {c["expected_modified_after"]})</span>'
    return actual


def render_version_cell(c):
    actual = c["version"] or "-"
    if c["expected_version"]:
        return f'{actual} <span style="color:#888;">(expect {c["expected_version"]})</span>'
    return actual


def render_content_date_cell(c):
    if c["latest_content_date"] is None and not c["expected_content_date_after"]:
        return "-"
    actual = fmt_dt(c["latest_content_date"]) if c["latest_content_date"] else "none found"
    if c["expected_content_date_after"]:
        return f'{actual} <span style="color:#888;">(≥ {c["expected_content_date_after"]})</span>'
    return actual


def render_content_match_cell(c):
    if c["content_match_status"] is None:
        return "-"
    if c["content_match_status"] == "PASS":
        return '<span style="color:#1e7e34;">OK</span>'
    parts = []
    if c["content_missing_patterns"]:
        parts.append("missing: " + ", ".join(html.escape(p) for p in c["content_missing_patterns"]))
    if c["content_forbidden_found"]:
        parts.append("found forbidden: " + ", ".join(html.escape(p) for p in c["content_forbidden_found"]))
    return f'<span style="color:#c0392b;">{"; ".join(parts)}</span>'


def build_html_report(run_time, apps_results):
    total_checks = sum(len(s["checks"]) for _, servers in apps_results for s in servers)
    total_fail = sum(1 for _, servers in apps_results for s in servers for c in s["checks"] if c["overall_status"] == "FAIL")
    unreachable = sum(1 for _, servers in apps_results for s in servers if not s["reachable"])

    parts = [f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>Deployment Check Report</title>
<style>
body {{ font-family: Segoe UI, Arial, sans-serif; background:#f5f6f8; color:#222; margin:0; padding:24px; }}
h1 {{ font-size: 20px; margin-bottom:4px; }}
h2 {{ font-size: 18px; margin:28px 0 8px 0; }}
.summary {{ color:#555; margin-bottom:20px; font-size:14px; }}
.server {{ background:#fff; border:1px solid #ddd; border-radius:8px; margin-bottom:16px; overflow:hidden; }}
.server-header {{ padding:12px 16px; background:#eef1f5; display:flex; justify-content:space-between; align-items:center; }}
.server-header h3 {{ margin:0; font-size:15px; }}
table {{ width:100%; border-collapse:collapse; font-size:13px; }}
th, td {{ padding:8px 12px; border-bottom:1px solid #eee; text-align:left; vertical-align:top; }}
th {{ background:#fafafa; color:#444; font-weight:600; }}
.unreachable {{ padding:16px; color:#c0392b; font-weight:600; }}
.mono {{ font-family: Consolas, monospace; font-size:12px; color:#555; }}
details summary {{ cursor:pointer; color:#2a5db0; font-size:12px; }}
details ul {{ list-style:none; font-size:12px; }}
details li {{ padding:2px 0; }}
.role {{ font-size:11px; font-weight:700; padding:2px 8px; border-radius:10px; margin-left:8px; }}
.role-primary {{ background:#2a5db0; color:#fff; }}
.role-backup {{ background:#8a6d00; color:#fff; }}
</style></head><body>
<h1>Deployment Check Report</h1>
<div class="summary">Run at {run_time} &nbsp;|&nbsp; {len(apps_results)} app(s) &nbsp;|&nbsp; {total_checks} check(s) &nbsp;|&nbsp; {total_fail} failure(s) &nbsp;|&nbsp; {unreachable} unreachable server(s)</div>
"""]

    for app_name, server_results in apps_results:
        parts.append(f'<h2>{html.escape(app_name)}</h2>')
        for s in server_results:
            role_badge = f'<span class="role role-{s["role"]}">{s["role"].upper()}</span>'
            parts.append(
                f'<div class="server"><div class="server-header">'
                f'<h3>{html.escape(s["name"])}{role_badge}</h3>'
                f'<span class="mono">{html.escape(s["unc_base"])}</span></div>'
            )
            if not s["reachable"]:
                parts.append(f'<div class="unreachable">UNREACHABLE — {s["error"]}</div></div>')
                continue

            parts.append("""<table><tr>
<th>Service</th><th>Check</th><th>Path / Pattern</th><th>Exists</th>
<th>Modified</th><th>Version</th><th>Content Date</th><th>Content Match</th>
<th>Status</th><th>Files</th>
</tr>""")
            for c in s["checks"]:
                parts.append("<tr>")
                parts.append(f'<td>{html.escape(c.get("service", ""))}</td>')
                parts.append(f'<td>{html.escape(c["label"])}</td>')
                shown_path = c.get("filename_pattern") or c.get("path") or "-"
                path_cell = html.escape(str(shown_path))
                if c.get("full_path"):
                    path_cell += f'<br><span style="color:#888;">→ {html.escape(c["full_path"])}</span>'
                parts.append(f'<td class="mono">{path_cell}</td>')
                exists_txt = "Yes" if c["exists"] else ("No" if c["exists"] is False else "-")
                if c.get("matched_filename"):
                    exists_txt += f' <span class="mono" style="color:#888;">({html.escape(c["matched_filename"])})</span>'
                parts.append(f'<td>{exists_txt}</td>')
                parts.append(f'<td>{render_modified_cell(c)}</td>')
                parts.append(f'<td>{render_version_cell(c)}</td>')
                parts.append(f'<td>{render_content_date_cell(c)}</td>')
                parts.append(f'<td>{render_content_match_cell(c)}</td>')
                parts.append(f'<td>{status_badge(c["overall_status"])}</td>')
                parts.append(f'<td>{render_file_listing(c)}</td>')
                if c["error"]:
                    parts.append(f'</tr><tr><td colspan="10" style="color:#c0392b;">Error: {c["error"]}</td>')
                parts.append("</tr>")
            parts.append("</table></div>")

    parts.append("</body></html>")
    return "\n".join(parts)


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description="Multi-app deployment verification tool")
    ap.add_argument("--config", nargs="+", required=True, help="Path(s) to app config JSON file(s)")
    ap.add_argument("--output-dir", default=None, help="Override output_dir from config")
    ap.add_argument("--open", action="store_true", help="Open the HTML report in a browser when done")
    args = ap.parse_args()

    run_time = datetime.datetime.now()
    apps_results = []
    output_dir = args.output_dir

    for config_path in args.config:
        with open(config_path, "r") as f:
            app_config = json.load(f)

        if output_dir is None:
            output_dir = app_config.get("output_dir", "reports")

        print(f"Checking app: {app_config.get('app', config_path)} ...")
        app_name, server_results = run_app(app_config, run_time)
        for s in server_results:
            if not s["reachable"]:
                print(f"  [{s['role']:>7}] {s['name']}: UNREACHABLE — {s['error']}")
            else:
                for c in s["checks"]:
                    print(f"  [{c['overall_status']:>4}] [{s['role']:>7}] {s['name']} :: {c['service']} :: {c['label']}")
        apps_results.append((app_name, server_results))

    output_dir = output_dir or "reports"
    os.makedirs(output_dir, exist_ok=True)

    report_html = build_html_report(fmt_dt(run_time), apps_results)
    report_name = f"deploy_check_{run_time.strftime('%Y%m%d_%H%M%S')}.html"
    report_path = os.path.join(output_dir, report_name)
    with open(report_path, "w") as f:
        f.write(report_html)

    print(f"\nReport written to: {report_path}")

    if args.open:
        webbrowser.open(f"file://{os.path.abspath(report_path)}")

    any_fail = any(c["overall_status"] == "FAIL" for _, servers in apps_results for s in servers for c in s["checks"])
    any_unreachable = any(not s["reachable"] for _, servers in apps_results for s in servers)
    sys.exit(1 if (any_fail or any_unreachable) else 0)


if __name__ == "__main__":
    main()
