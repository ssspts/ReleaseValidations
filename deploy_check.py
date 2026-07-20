#!/usr/bin/env python3
"""
deploy_check.py
================
Multi-server deployment verification tool.

Connects to one or more Windows servers via UNC paths (\\\\servername\\share),
checks specified files/folders (e.g. under "Apps" and "Logs"), and reports:
  - existence
  - last-modified date
  - version (from a Windows file-version resource, or a text file via regex)

Any "expected_*" value in the config is optional. If you leave it out (or set
it to null), that field is reported but NOT validated (marked INFO/SKIP).
If you fill it in, the script compares the actual value against it and marks
PASS/FAIL. This is the "optional, manual input" validation model.

Usage:
    python deploy_check.py --config config.json
    python deploy_check.py --config config.json --open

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
import sys
import webbrowser
from pathlib import Path

IS_WINDOWS = sys.platform.startswith("win")

# --------------------------------------------------------------------------
# Date parsing / formatting helpers
# --------------------------------------------------------------------------

DATE_FORMATS = [
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d",
    "%m/%d/%Y %H:%M",
    "%m/%d/%Y",
]


def parse_date(value):
    """Parse a user-supplied date string using several common formats."""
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
    """Return a sorted list of {name, modified_date, size, is_dir} for
    entries directly inside path (files and subfolders), or None if path
    doesn't exist / can't be listed. Subfolders get size=None."""
    try:
        if not path or not os.path.isdir(path):
            return None
        items = []
        for name in os.listdir(path):
            full = os.path.join(path, name)
            is_dir = os.path.isdir(full)
            if not is_dir and not os.path.isfile(full):
                continue  # skip anything that's neither (broken links, etc.)
            items.append({
                "name": name,
                "modified_date": datetime.datetime.fromtimestamp(os.path.getmtime(full)),
                "size": None if is_dir else os.path.getsize(full),
                "is_dir": is_dir,
            })
        items.sort(key=lambda f: (not f["is_dir"], f["name"].lower()))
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
    import re
    try:
        text = Path(path).read_text(errors="ignore")
        m = re.search(regex, text)
        return m.group(1) if m else None
    except Exception:
        return None


# --------------------------------------------------------------------------
# Core check logic
# --------------------------------------------------------------------------

STATUS_ORDER = {"FAIL": 3, "INFO": 2, "SKIP": 1, "PASS": 0}


def worst_status(statuses):
    statuses = [s for s in statuses if s]
    if not statuses:
        return "SKIP"
    return max(statuses, key=lambda s: STATUS_ORDER.get(s, 0))


def run_check(server_base, check):
    """Evaluate a single check item against a server's UNC base path."""
    label = check.get("label", check.get("path", "unnamed check"))
    rel_path = check["path"]
    ctype = check.get("type", "file")  # "file" | "folder_latest"
    full_path = os.path.join(server_base, rel_path)

    result = {
        "label": label,
        "path": rel_path,
        "full_path": full_path,
        "type": ctype,
        "exists": None,
        "exists_status": "SKIP",
        "modified_date": None,
        "expected_modified_after": check.get("expected_modified_after"),
        "modified_status": None,
        "version": None,
        "expected_version": check.get("expected_version"),
        "version_status": None,
        "file_count": None,
        "dir_listing": None,
        "dir_listing_path": None,
        "error": None,
    }

    try:
        listing_dir = full_path if ctype == "folder_latest" else os.path.dirname(full_path)
        result["dir_listing_path"] = listing_dir
        result["dir_listing"] = list_directory(listing_dir)

        if ctype == "folder_latest":
            exists = os.path.isdir(full_path)
            result["exists"] = exists
            result["exists_status"] = "PASS" if exists else (
                "FAIL" if check.get("check_exists", True) else "INFO"
            )
            if exists:
                pattern = check.get("file_pattern", "*")
                entries = [
                    f for f in os.listdir(full_path)
                    if fnmatch.fnmatch(f, pattern) and os.path.isfile(os.path.join(full_path, f))
                ]
                result["file_count"] = len(entries)
                if entries:
                    mtimes = [os.path.getmtime(os.path.join(full_path, f)) for f in entries]
                    result["modified_date"] = datetime.datetime.fromtimestamp(max(mtimes))
        else:  # "file"
            exists = os.path.isfile(full_path)
            result["exists"] = exists
            result["exists_status"] = "PASS" if exists else (
                "FAIL" if check.get("check_exists", True) else "INFO"
            )
            if exists:
                result["modified_date"] = datetime.datetime.fromtimestamp(os.path.getmtime(full_path))

                if check.get("check_version"):
                    method = check.get("version_method", "file_version")
                    if method == "file_version":
                        result["version"] = get_windows_file_version(full_path)
                    elif method == "text_file":
                        regex = check.get("version_regex", r"([\d]+\.[\d]+\.[\d]+)")
                        result["version"] = get_text_file_version(full_path, regex)

        # --- modified date validation ---
        if check.get("check_modified_date", bool(check.get("expected_modified_after"))):
            if result["modified_date"] is None:
                result["modified_status"] = "SKIP" if not exists_or_false(result) else "INFO"
            elif check.get("expected_modified_after"):
                expected = parse_date(check["expected_modified_after"])
                result["modified_status"] = "PASS" if result["modified_date"] >= expected else "FAIL"
            else:
                result["modified_status"] = "INFO"

        # --- version validation ---
        if check.get("check_version"):
            if result["version"] is None:
                result["version_status"] = "INFO"
            elif check.get("expected_version"):
                result["version_status"] = "PASS" if str(result["version"]) == str(check["expected_version"]) else "FAIL"
            else:
                result["version_status"] = "INFO"

    except Exception as e:
        result["error"] = str(e)

    result["overall_status"] = worst_status([
        result["exists_status"], result["modified_status"], result["version_status"],
        "FAIL" if result["error"] else None,
    ])
    return result


def exists_or_false(result):
    return bool(result.get("exists"))


def run_server(server):
    name = server["name"]
    base = server["unc_base"]
    server_result = {"name": name, "unc_base": base, "reachable": False, "checks": [], "error": None}

    try:
        server_result["reachable"] = os.path.isdir(base)
    except Exception as e:
        server_result["error"] = str(e)

    if not server_result["reachable"]:
        if not server_result["error"]:
            server_result["error"] = f"Path not reachable: {base}"
        return server_result

    for check in server.get("checks", []):
        server_result["checks"].append(run_check(base, check))

    return server_result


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
    color = STATUS_COLORS.get(status, "#6c757d")
    return f'<span style="background:{color};color:#fff;padding:2px 8px;border-radius:10px;font-size:12px;font-weight:600;">{status}</span>'


def render_listing_item(f):
    prefix = "[dir] " if f["is_dir"] else ""
    detail = fmt_dt(f["modified_date"]) if f["is_dir"] else f'{fmt_dt(f["modified_date"])}, {fmt_size(f["size"])}'
    return (
        f'<li>{prefix}<span class="mono">{html.escape(f["name"])}</span> '
        f'<span style="color:#888;">— {detail}</span></li>'
    )


def render_file_listing(c):
    listing = c["dir_listing"]
    if listing is None:
        return f'<span style="color:#999;">n/a</span>'
    if not listing:
        return f'<span style="color:#999;">empty</span>'
    items = "".join(render_listing_item(f) for f in listing)
    return (
        f'<details><summary>Show {len(listing)} item(s)</summary>'
        f'<ul style="margin:6px 0 0 0;padding-left:18px;">{items}</ul></details>'
    )


def build_html_report(run_time, server_results):
    total_checks = sum(len(s["checks"]) for s in server_results)
    total_fail = sum(1 for s in server_results for c in s["checks"] if c["overall_status"] == "FAIL")
    unreachable = sum(1 for s in server_results if not s["reachable"])

    parts = []
    parts.append(f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>Deployment Check Report</title>
<style>
body {{ font-family: Segoe UI, Arial, sans-serif; background:#f5f6f8; color:#222; margin:0; padding:24px; }}
h1 {{ font-size: 20px; margin-bottom:4px; }}
.summary {{ color:#555; margin-bottom:20px; font-size:14px; }}
.server {{ background:#fff; border:1px solid #ddd; border-radius:8px; margin-bottom:20px; overflow:hidden; }}
.server-header {{ padding:12px 16px; background:#eef1f5; display:flex; justify-content:space-between; align-items:center; }}
.server-header h2 {{ margin:0; font-size:16px; }}
table {{ width:100%; border-collapse:collapse; font-size:13px; }}
th, td {{ padding:8px 12px; border-bottom:1px solid #eee; text-align:left; vertical-align:top; }}
th {{ background:#fafafa; color:#444; font-weight:600; }}
.unreachable {{ padding:16px; color:#c0392b; font-weight:600; }}
.mono {{ font-family: Consolas, monospace; font-size:12px; color:#555; }}
details summary {{ cursor:pointer; color:#2a5db0; font-size:12px; }}
details ul {{ list-style:none; font-size:12px; }}
details li {{ padding:2px 0; }}
</style></head><body>
<h1>Deployment Check Report</h1>
<div class="summary">Run at {run_time} &nbsp;|&nbsp; {len(server_results)} server(s) &nbsp;|&nbsp; {total_checks} check(s) &nbsp;|&nbsp; {total_fail} failure(s) &nbsp;|&nbsp; {unreachable} unreachable server(s)</div>
""")

    for s in server_results:
        parts.append(f'<div class="server"><div class="server-header"><h2>{s["name"]}</h2><span class="mono">{s["unc_base"]}</span></div>')
        if not s["reachable"]:
            parts.append(f'<div class="unreachable">UNREACHABLE — {s["error"]}</div></div>')
            continue

        parts.append("""<table><tr>
<th>Check</th><th>Path</th><th>Exists</th>
<th>Modified Date</th><th>Expected (after)</th>
<th>Version</th><th>Expected Version</th><th>Status</th><th>Files</th>
</tr>""")
        for c in s["checks"]:
            parts.append("<tr>")
            parts.append(f'<td>{c["label"]}</td>')
            parts.append(f'<td class="mono">{c["path"]}</td>')
            exists_txt = "Yes" if c["exists"] else ("No" if c["exists"] is False else "-")
            parts.append(f'<td>{exists_txt}</td>')
            parts.append(f'<td>{fmt_dt(c["modified_date"]) or "-"}</td>')
            parts.append(f'<td>{c["expected_modified_after"] or "<em>not set</em>"}</td>')
            parts.append(f'<td>{c["version"] or "-"}</td>')
            parts.append(f'<td>{c["expected_version"] or "<em>not set</em>"}</td>')
            parts.append(f'<td>{status_badge(c["overall_status"])}</td>')
            parts.append(f'<td>{render_file_listing(c)}</td>')
            if c["error"]:
                parts.append(f'</tr><tr><td colspan="9" style="color:#c0392b;">Error: {c["error"]}</td>')
            parts.append("</tr>")
        parts.append("</table></div>")

    parts.append("</body></html>")
    return "\n".join(parts)


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description="Multi-server deployment verification tool")
    ap.add_argument("--config", default="config.json", help="Path to config JSON file")
    ap.add_argument("--open", action="store_true", help="Open the HTML report in a browser when done")
    args = ap.parse_args()

    with open(args.config, "r") as f:
        config = json.load(f)

    output_dir = config.get("output_dir", "reports")
    os.makedirs(output_dir, exist_ok=True)

    run_time = datetime.datetime.now()
    server_results = []

    for server in config.get("servers", []):
        print(f"Checking {server['name']} ({server['unc_base']}) ...")
        result = run_server(server)
        if not result["reachable"]:
            print(f"  UNREACHABLE: {result['error']}")
        else:
            for c in result["checks"]:
                print(f"  [{c['overall_status']:>4}] {c['label']}")
        server_results.append(result)

    html = build_html_report(fmt_dt(run_time), server_results)
    report_name = f"deploy_check_{run_time.strftime('%Y%m%d_%H%M%S')}.html"
    report_path = os.path.join(output_dir, report_name)
    with open(report_path, "w") as f:
        f.write(html)

    print(f"\nReport written to: {report_path}")

    if args.open:
        webbrowser.open(f"file://{os.path.abspath(report_path)}")

    any_fail = any(c["overall_status"] == "FAIL" for s in server_results for c in s["checks"])
    any_unreachable = any(not s["reachable"] for s in server_results)
    sys.exit(1 if (any_fail or any_unreachable) else 0)


if __name__ == "__main__":
    main()
