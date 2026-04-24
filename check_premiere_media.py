"""
Premiere Pro Media Checker
======================================
Double-click to run. The script will walk you through everything.
"""

import gzip
import os
import pathlib
import re
import sys
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime
from collections import defaultdict


# ---------------------------------------------------------------------------
# 1. PARSE THE .PRPROJ FILE
# ---------------------------------------------------------------------------

# All XML tag names Premiere Pro uses to store media file paths
PATH_TAGS = {
    "ActualMediaFilePath",   # Primary path (most versions)
    "FilePath",
    "importerPath",
    "MediaFilePath",
    "clipPath",
    "videoPath",
    "audioPath",
    "ImageFilePath",
    "fontFilePath",
}

# File extensions considered "media" (ignore Premiere's own internal refs)
MEDIA_EXTENSIONS = {
    # Video
    ".mp4", ".mov", ".avi", ".mkv", ".mxf", ".r3d", ".braw", ".mts", ".m2ts",
    ".wmv", ".mpg", ".mpeg", ".m4v", ".webm", ".flv", ".f4v", ".3gp",
    # Audio
    ".mp3", ".wav", ".aac", ".aif", ".aiff", ".flac", ".ogg", ".m4a", ".wma",
    # Image / Graphic
    ".jpg", ".jpeg", ".png", ".tif", ".tiff", ".bmp", ".psd", ".ai", ".eps",
    ".gif", ".dpx", ".exr", ".cr2", ".nef", ".arw", ".dng",
    # After Effects / Motion Graphics
    ".aep", ".mogrt",
    # Other assets
    ".srt", ".xml",
}

# Paths that are clearly internal Premiere placeholders — skip them
SKIP_PATTERNS = [
    r"^\s*$",                         # empty
    r"^Offline$",                     # explicit offline marker
    r"Premiere Pro$",                 # app path
    r"Adobe Media Encoder",
    r"\\MediaCore\\",                 # plugin paths
    r"\\PlugIns\\",
    r"\\Lumetri\\",
]

def _is_internal_path(path_str: str) -> bool:
    for pattern in SKIP_PATTERNS:
        if re.search(pattern, path_str, re.IGNORECASE):
            return True
    return False


def _normalise_path(raw: str) -> str | None:
    """
    Convert whatever format Premiere stored the path in to a plain
    Windows-style absolute path string (no trailing slash).
    Returns None if it cannot be parsed as a real file path.
    """
    s = raw.strip()
    if not s or _is_internal_path(s):
        return None

    # URL-encoded: file:///C:/Users/...  or  file://localhost/C:/...
    if s.lower().startswith("file://"):
        s = urllib.parse.unquote(s)
        s = re.sub(r"^file://(?:localhost)?/", "", s, flags=re.IGNORECASE)

    # Forward slashes → backslashes (Windows)
    s = s.replace("/", "\\")

    # Must look like a rooted Windows path (e.g.  C:\... or \\server\share\...)
    if not re.match(r"^([A-Za-z]:\\|\\\\)", s):
        return None

    # Filter by extension
    ext = pathlib.PurePath(s).suffix.lower()
    if ext not in MEDIA_EXTENSIONS:
        return None

    return s


def extract_media_paths(prproj_path: str) -> list[str]:
    """
    Decompress and parse the .prproj XML, returning a deduplicated list
    of absolute media paths the project references.
    """
    prproj_path = os.path.abspath(prproj_path)

    # .prproj files are gzip-compressed XML
    try:
        with gzip.open(prproj_path, "rb") as fh:
            raw_xml = fh.read()
    except gzip.BadGzipFile:
        # Some older versions are plain XML
        with open(prproj_path, "rb") as fh:
            raw_xml = fh.read()

    # Premiere sometimes writes invalid XML chars — strip them
    raw_xml = re.sub(rb"[\x00-\x08\x0b\x0c\x0e-\x1f]", b"", raw_xml)

    try:
        root = ET.fromstring(raw_xml)
    except ET.ParseError as exc:
        sys.exit(f"[ERROR] Could not parse XML inside {prproj_path}:\n  {exc}")

    found: set[str] = set()

    for elem in root.iter():
        # Check tag-name matches
        if elem.tag in PATH_TAGS and elem.text:
            normalised = _normalise_path(elem.text)
            if normalised:
                found.add(normalised)

        # Also sweep all attributes (some Premiere versions store paths there)
        for attr_val in elem.attrib.values():
            if attr_val and (":\\" in attr_val or attr_val.lower().startswith("file://")):
                normalised = _normalise_path(attr_val)
                if normalised:
                    found.add(normalised)

    return sorted(found)


# ---------------------------------------------------------------------------
# 2. ROOT DETECTION & CLASSIFICATION
# ---------------------------------------------------------------------------

# Subfolder names we recognise as "known media homes" — used for display only
KNOWN_MEDIA_FOLDERS = {"raw", "assets", "audio", "music", "sfx", "graphics",
                        "photos", "images", "footage", "video", "b-roll", "broll",
                        "motion", "ae", "after effects", "vfx", "exports", "export"}

# Premiere's own internal subfolders — never count files here as "project media"
PREMIERE_INTERNAL = {
    "adobe premiere pro audio previews",
    "adobe premiere pro auto-save",
    "adobe premiere pro captured audio",
    "adobe premiere pro captured video",
    "adobe premiere pro preview files",
    "peak files",
    "caches",
    "media cache",
    "media cache files",
}


def detect_project_root(prproj_path: str) -> pathlib.Path:
    """
    Walk up from the .prproj file to find the project root.

    Strategy:
      - The .prproj typically lives inside a subfolder called 'Project'
        (or 'project', 'Premiere', 'PP', etc.) one level below the root.
      - We walk up at most 3 levels and stop at the first directory that
        contains at least one of the known media folder names (RAW, Assets…)
        OR whose immediate parent looks like a projects collection.
      - Fallback: parent of the .prproj's parent (i.e. two levels up).
    """
    prproj = pathlib.Path(prproj_path).resolve()
    search_start = prproj.parent  # e.g. …/Blackmagic Test/Project

    # Walk up up to 4 levels
    candidate = search_start
    for _ in range(4):
        child_names = {p.name.lower() for p in candidate.iterdir() if p.is_dir()}
        # If this folder contains any known media subfolders, it's the root
        if child_names & KNOWN_MEDIA_FOLDERS:
            return candidate
        parent = candidate.parent
        if parent == candidate:
            break
        candidate = parent

    # Fallback: one level above the .prproj's containing folder
    return search_start.parent


def build_index(root: pathlib.Path) -> dict[str, list[pathlib.Path]]:
    """
    Recursively index every media file under root, skipping Premiere's own
    internal cache/preview folders.
    Returns filename.lower() → [list of Path objects] (there can be duplicates).
    """
    index: dict[str, list[pathlib.Path]] = defaultdict(list)
    for p in root.rglob("*"):
        if not p.is_file():
            continue
        # Skip Premiere internal folders
        parts_lower = {part.lower() for part in p.parts}
        if parts_lower & PREMIERE_INTERNAL:
            continue
        if p.suffix.lower() in MEDIA_EXTENSIONS:
            index[p.name.lower()].append(p)
    return index


def _subfolder_label(file_path: pathlib.Path, root: pathlib.Path) -> str:
    """Return the top-level subfolder name relative to root, e.g. 'RAW' or 'Assets'."""
    try:
        rel = file_path.relative_to(root)
        parts = rel.parts
        return parts[0] if len(parts) > 1 else "(root)"
    except ValueError:
        return "?"


def classify_paths(
    media_paths: list[str],
    root: pathlib.Path,
) -> dict:
    """
    Classify every path the project references against the project root.

    Categories:
        present     – exact path exists AND is inside root  ✅
        external    – exact path exists but is OUTSIDE root ⚠️
        wrong_place – file not at stored path, but a file with the same name
                      WAS found inside root (path is stale / moved)         🔄
        missing     – file not found anywhere on disk                       ❌
    """
    file_index = build_index(root)

    result: dict[str, list] = {
        "present": [],
        "external": [],
        "wrong_place": [],
        "missing": [],
    }

    for raw_path in media_paths:
        p = pathlib.Path(raw_path)
        key = p.name.lower()

        if p.exists():
            try:
                p.resolve().relative_to(root)
                result["present"].append({
                    "path": raw_path,
                    "subfolder": _subfolder_label(p.resolve(), root),
                })
            except ValueError:
                result["external"].append(raw_path)
        else:
            matches = file_index.get(key, [])
            if matches:
                result["wrong_place"].append({
                    "original": raw_path,
                    "found_at": str(matches[0]),
                    "subfolder": _subfolder_label(matches[0], root),
                })
            else:
                result["missing"].append(raw_path)

    return result


# ---------------------------------------------------------------------------
# 3. GENERATE REPORTS
# ---------------------------------------------------------------------------

def _fmt_path(p: str) -> str:
    """Truncate very long paths for readability."""
    return p if len(p) <= 100 else "…" + p[-97:]


def generate_txt_report(
    prproj_path: str,
    project_folder: str,
    classification: dict,
    out_path: str,
) -> None:
    total = sum(
        len(v) for v in classification.values()
    )
    lines = [
        "=" * 70,
        "  PREMIERE PRO MEDIA CHECKER — REPORT",
        "=" * 70,
        f"  Generated : {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"  Project   : {prproj_path}",
        f"  Folder    : {project_folder}",
        f"  Total refs: {total}",
        "=" * 70,
        "",
    ]

    def section(title, items, item_fn=None):
        lines.append(f"{'─' * 70}")
        lines.append(f"  {title}  ({len(items)})")
        lines.append(f"{'─' * 70}")
        if not items:
            lines.append("  (none)")
        else:
            for item in items:
                lines.append(f"  • {item_fn(item) if item_fn else _fmt_path(item)}")
        lines.append("")

    section("✅  PRESENT — inside project root",
            classification["present"],
            item_fn=lambda x: f"[{x['subfolder']}]  {_fmt_path(x['path'])}")
    section("⚠️   EXTERNAL — exists on disk but outside project root",
            classification["external"])
    section("🔄  WRONG PLACE — file found inside root but stored path is stale",
            classification["wrong_place"],
            item_fn=lambda x: (
                f"{_fmt_path(x['original'])}\n"
                f"      → found at [{x['subfolder']}]: {_fmt_path(x['found_at'])}"
            ))
    section("❌  MISSING — cannot be found anywhere",
            classification["missing"])

    lines += [
        "=" * 70,
        "  SUMMARY",
        "=" * 70,
        f"  ✅  Present (good)     : {len(classification['present'])}",
        f"  ⚠️   External (copy in) : {len(classification['external'])}",
        f"  🔄  Wrong place        : {len(classification['wrong_place'])}",
        f"  ❌  Missing (lost)     : {len(classification['missing'])}",
        "=" * 70,
    ]

    with open(out_path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines))
    print(f"[TXT]  Saved → {out_path}")


def generate_html_report(
    prproj_path: str,
    project_folder: str,
    classification: dict,
    out_path: str,
) -> None:
    total = sum(len(v) for v in classification.values())
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    proj_name = pathlib.Path(prproj_path).stem

    def rows(items, kind):
        if not items:
            return '<tr><td colspan="3" class="empty">— none —</td></tr>'
        html_rows = []
        for item in items:
            if kind == "present":
                name = pathlib.Path(item["path"]).name
                badge = f'<span class="badge">{item["subfolder"]}</span>'
                html_rows.append(
                    f'<tr>'
                    f'<td><span class="fname">{name}</span> {badge}</td>'
                    f'<td class="path" colspan="2">{item["path"]}</td>'
                    f'</tr>'
                )
            elif kind == "wrong_place":
                orig = item["original"]
                found = item["found_at"]
                badge = f'<span class="badge">{item["subfolder"]}</span>'
                html_rows.append(
                    f'<tr>'
                    f'<td><span class="fname">{pathlib.Path(orig).name}</span> {badge}</td>'
                    f'<td class="path old">{orig}</td>'
                    f'<td class="path new">Found at:<br>{found}</td>'
                    f'</tr>'
                )
            else:
                name = pathlib.Path(item).name
                html_rows.append(
                    f'<tr>'
                    f'<td><span class="fname">{name}</span></td>'
                    f'<td class="path" colspan="2">{item}</td>'
                    f'</tr>'
                )
        return "\n".join(html_rows)

    n_present  = len(classification["present"])
    n_external = len(classification["external"])
    n_wrong    = len(classification["wrong_place"])
    n_missing  = len(classification["missing"])
    n_action   = n_external + n_wrong + n_missing  # files needing attention

    status_color = "#22c55e" if n_action == 0 else ("#f59e0b" if n_missing == 0 else "#ef4444")
    status_label = "All Good ✅" if n_action == 0 else (
        "Needs Attention ⚠️" if n_missing == 0 else "Files Missing ❌"
    )

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Media Check — {proj_name}</title>
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background: #0f0f13;
    color: #e2e8f0;
    padding: 32px 24px;
    min-height: 100vh;
  }}
  h1 {{ font-size: 1.6rem; font-weight: 700; color: #f8fafc; margin-bottom: 4px; }}
  .subtitle {{ color: #94a3b8; font-size: 0.85rem; margin-bottom: 24px; }}
  .meta-grid {{
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(280px, 1fr));
    gap: 12px;
    margin-bottom: 28px;
  }}
  .meta-card {{
    background: #1e1e2e;
    border: 1px solid #2d2d3f;
    border-radius: 10px;
    padding: 14px 16px;
  }}
  .meta-card .label {{ font-size: 0.7rem; text-transform: uppercase;
                        letter-spacing: .08em; color: #64748b; margin-bottom: 4px; }}
  .meta-card .value {{ font-size: 0.88rem; color: #cbd5e1;
                        word-break: break-all; line-height: 1.4; }}
  .status-badge {{
    display: inline-block;
    background: {status_color}22;
    color: {status_color};
    border: 1px solid {status_color}55;
    border-radius: 99px;
    padding: 3px 14px;
    font-size: 0.82rem;
    font-weight: 600;
    margin-bottom: 28px;
  }}
  .summary-row {{
    display: grid;
    grid-template-columns: repeat(4, 1fr);
    gap: 12px;
    margin-bottom: 36px;
  }}
  .stat {{
    background: #1e1e2e;
    border: 1px solid #2d2d3f;
    border-radius: 10px;
    padding: 18px;
    text-align: center;
  }}
  .stat .num {{ font-size: 2rem; font-weight: 800; line-height: 1; }}
  .stat .lbl {{ font-size: 0.72rem; text-transform: uppercase;
                 letter-spacing: .07em; color: #64748b; margin-top: 5px; }}
  .green  {{ color: #22c55e; }}
  .orange {{ color: #f59e0b; }}
  .blue   {{ color: #60a5fa; }}
  .red    {{ color: #f87171; }}
  section {{ margin-bottom: 32px; }}
  section h2 {{
    font-size: 1rem;
    font-weight: 600;
    margin-bottom: 12px;
    padding-bottom: 8px;
    border-bottom: 1px solid #2d2d3f;
  }}
  table {{
    width: 100%;
    border-collapse: collapse;
    font-size: 0.82rem;
    background: #1a1a2e;
    border-radius: 10px;
    overflow: hidden;
    border: 1px solid #2d2d3f;
  }}
  th {{
    background: #2d2d3f;
    color: #94a3b8;
    text-align: left;
    padding: 10px 14px;
    font-weight: 500;
    font-size: 0.75rem;
    text-transform: uppercase;
    letter-spacing: .06em;
  }}
  td {{
    padding: 10px 14px;
    border-top: 1px solid #2d2d3f;
    vertical-align: top;
  }}
  tr:hover td {{ background: #1e1e2e; }}
  .fname {{ font-weight: 600; color: #f1f5f9; }}
  .badge {{
    display: inline-block;
    background: #2d2d3f;
    color: #94a3b8;
    border-radius: 4px;
    padding: 1px 7px;
    font-size: 0.7rem;
    font-family: "Cascadia Code", "Consolas", monospace;
    vertical-align: middle;
    margin-left: 4px;
  }}
  .path {{ color: #94a3b8; font-family: "Cascadia Code", "Consolas", monospace;
            font-size: 0.75rem; word-break: break-all; }}
  .path.old {{ color: #fca5a5; }}
  .path.new {{ color: #86efac; }}
  .empty {{ color: #4b5563; text-align: center; padding: 20px; font-style: italic; }}
  @media print {{
    body {{ background: white; color: black; padding: 16px; }}
    .meta-card, .stat, table {{ border-color: #ccc; background: #f9f9f9; }}
    .fname {{ color: black; }}
    .path {{ color: #444; }}
    .path.old {{ color: #c00; }}
    .path.new {{ color: #060; }}
    .green {{ color: #166534; }}
    .orange {{ color: #92400e; }}
    .red {{ color: #991b1b; }}
    .blue {{ color: #1e40af; }}
  }}
</style>
</head>
<body>

<h1>🎬 Premiere Pro — Media Checker Report</h1>
<p class="subtitle">Generated {ts}</p>
<div class="status-badge">{status_label}</div>

<div class="meta-grid">
  <div class="meta-card">
    <div class="label">Project File</div>
    <div class="value">{prproj_path}</div>
  </div>
  <div class="meta-card">
    <div class="label">Project Root (auto-detected)</div>
    <div class="value">{project_folder}</div>
  </div>
  <div class="meta-card">
    <div class="label">Total Media References</div>
    <div class="value">{total}</div>
  </div>
</div>

<div class="summary-row">
  <div class="stat"><div class="num green">{n_present}</div><div class="lbl">Present ✅</div></div>
  <div class="stat"><div class="num orange">{n_external}</div><div class="lbl">External ⚠️</div></div>
  <div class="stat"><div class="num blue">{n_wrong}</div><div class="lbl">Wrong Place 🔄</div></div>
  <div class="stat"><div class="num red">{n_missing}</div><div class="lbl">Missing ❌</div></div>
</div>

<section>
  <h2 class="green">✅ Present — inside project root ({n_present})</h2>
  <table>
    <tr><th>File name</th><th>Full path</th></tr>
    {rows(classification['present'], 'present')}
  </table>
</section>

<section>
  <h2 class="orange">⚠️ External — on disk but outside project root ({n_external})</h2>
  <p style="font-size:0.8rem;color:#94a3b8;margin-bottom:10px;">
    These files exist on your machine but live outside the project root.
    Copy them in and relink in Premiere.
  </p>
  <table>
    <tr><th>File name</th><th>Current location</th></tr>
    {rows(classification['external'], 'external')}
  </table>
</section>

<section>
  <h2 class="blue">🔄 Wrong Place — found inside root but stored path is stale ({n_wrong})</h2>
  <p style="font-size:0.8rem;color:#94a3b8;margin-bottom:10px;">
    The file exists somewhere inside your project root, but Premiere still
    points to the old path. Use Premiere's <strong>Link Media</strong> to repoint.
  </p>
  <table>
    <tr><th>File name</th><th>Stored path (stale)</th><th>Actual location found</th></tr>
    {rows(classification['wrong_place'], 'wrong_place')}
  </table>
</section>

<section>
  <h2 class="red">❌ Missing — cannot be found anywhere ({n_missing})</h2>
  <p style="font-size:0.8rem;color:#94a3b8;margin-bottom:10px;">
    These files are not on disk at all. They may have been deleted or were
    never copied into the project. Recover from backups or re-download.
  </p>
  <table>
    <tr><th>File name</th><th>Last known path</th></tr>
    {rows(classification['missing'], 'missing')}
  </table>
</section>

</body>
</html>"""

    with open(out_path, "w", encoding="utf-8") as fh:
        fh.write(html)
    print(f"[HTML] Saved → {out_path}")


# ---------------------------------------------------------------------------
# 4. INTERACTIVE HELPERS
# ---------------------------------------------------------------------------

DIVIDER = "─" * 60

def _banner():
    print()
    print("=" * 60)
    print("   🎬  Premiere Pro Media Checker")
    print("=" * 60)
    print()

def _pause_and_exit(message: str = ""):
    """Print a message, wait for Enter, then exit — so the terminal
    doesn't vanish immediately on double-click."""
    if message:
        print(f"\n  {message}")
    print()
    input("  Press Enter to close … ")
    sys.exit(0)

def _ask(prompt: str, default: str = "") -> str:
    """Print a prompt and return stripped input. Re-prompts on empty."""
    hint = f"  [default: {default}]" if default else ""
    while True:
        try:
            value = input(f"  {prompt}{hint}\n  > ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            _pause_and_exit("Cancelled.")
        if value:
            return value
        if default:
            return default
        print("  (cannot be empty — please try again)\n")

def _ask_yn(prompt: str, default: bool = False) -> bool:
    hint = "Y/n" if default else "y/N"
    while True:
        try:
            raw = input(f"  {prompt} [{hint}]: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            _pause_and_exit("Cancelled.")
        if raw == "":
            return default
        if raw in ("y", "yes"):
            return True
        if raw in ("n", "no"):
            return False
        print("  Please type y or n.\n")

def _ask_choice(prompt: str, choices: list[tuple[str, str]], default: str) -> str:
    """
    choices = [("1", "html  — open in browser, printable"),  ...]
    Returns the key of the chosen option.
    """
    print(f"  {prompt}")
    for key, label in choices:
        marker = " (default)" if key == default else ""
        print(f"    {key}) {label}{marker}")
    while True:
        try:
            raw = input("  > ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            _pause_and_exit("Cancelled.")
        if raw == "":
            return default
        if raw in {k for k, _ in choices}:
            return raw
        print(f"  Please enter one of: {', '.join(k for k, _ in choices)}\n")


# ---------------------------------------------------------------------------
# 5. INTERACTIVE ENTRY POINT
# ---------------------------------------------------------------------------

def main():
    _banner()

    # ── Step 1: .prproj path ─────────────────────────────────────────────────
    print(DIVIDER)
    print("  STEP 1 of 3 — Premiere Pro project file")
    print(DIVIDER)
    print("  Drag your .prproj file onto this window and press Enter,")
    print("  or type the full path manually.\n")

    while True:
        raw_prproj = _ask("Path to .prproj file")
        # Windows drag-and-drop wraps paths in quotes — strip them
        prproj = os.path.abspath(raw_prproj.strip('"').strip("'"))
        if not os.path.isfile(prproj):
            print(f"\n  ✗  File not found:\n     {prproj}\n  Please try again.\n")
            continue
        if not prproj.lower().endswith(".prproj"):
            if not _ask_yn("  File doesn't end in .prproj — continue anyway?", default=False):
                continue
        break

    proj_stem = pathlib.Path(prproj).stem
    print(f"\n  ✓  Found: {prproj}\n")

    # ── Auto-detect project root ─────────────────────────────────────────────
    auto_root = detect_project_root(prproj)
    print(f"  📁  Auto-detected project root: {auto_root}")

    # Show what subfolders were found there
    try:
        subfolders = sorted(
            p.name for p in auto_root.iterdir()
            if p.is_dir() and p.name.lower() not in {
                "adobe premiere pro audio previews",
                "adobe premiere pro auto-save",
                "adobe premiere pro captured audio",
            }
        )
        if subfolders:
            print(f"      Subfolders found: {', '.join(subfolders)}")
    except PermissionError:
        pass

    print()
    if not _ask_yn("  Is this the correct root folder?", default=True):
        print()
        print("  Enter the correct root folder (the top-level project folder")
        print("  that contains RAW, Assets, Project, etc.).\n")
        while True:
            raw_folder = _ask("Project root folder")
            project_root = pathlib.Path(raw_folder.strip('"').strip("'")).resolve()
            if project_root.is_dir():
                break
            print(f"\n  ✗  Folder not found:\n     {project_root}\n  Please try again.\n")
    else:
        project_root = auto_root

    print(f"\n  ✓  Root: {project_root}\n")

    # ── Step 2: Options ───────────────────────────────────────────────────────
    print(DIVIDER)
    print("  STEP 2 of 3 — Options")
    print(DIVIDER)

    fmt = _ask_choice(
        "Report format?",
        choices=[
            ("1", "HTML  — opens in browser, great for printing"),
            ("2", "TXT   — plain text, works everywhere"),
            ("3", "Both"),
        ],
        default="1",
    )
    fmt_map = {"1": "html", "2": "txt", "3": "both"}
    report_format = fmt_map[fmt]
    print()

    default_out = str(pathlib.Path(prproj).parent.parent)
    print(f"  Where to save the report?")
    print(f"  Default: {default_out}\n")
    raw_out = _ask("Report output folder", default=default_out)
    out_dir = os.path.abspath(raw_out.strip('"').strip("'"))
    os.makedirs(out_dir, exist_ok=True)
    print(f"\n  ✓  Report will be saved to: {out_dir}\n")

    # ── Step 3: Run ───────────────────────────────────────────────────────────
    print(DIVIDER)
    print("  STEP 3 of 3 — Running checks")
    print(DIVIDER)
    print()
    print(f"  Project   : {prproj}")
    print(f"  Root      : {project_root}")
    print(f"  Format    : {report_format}")
    print()

    print("  Parsing .prproj …")
    media_paths = extract_media_paths(prproj)
    print(f"  Found {len(media_paths)} media reference(s).")

    if not media_paths:
        _pause_and_exit(
            "No media paths found in the project file.\n"
            "  The project may be empty or use an unsupported format."
        )

    print("  Indexing project root …")
    print("  Classifying files …\n")
    classification = classify_paths(media_paths, project_root)

    n_p = len(classification["present"])
    n_e = len(classification["external"])
    n_w = len(classification["wrong_place"])
    n_m = len(classification["missing"])

    print(f"  ✅  Present      : {n_p}  (found inside project root)")
    print(f"  ⚠️   External     : {n_e}  (on disk but outside project root)")
    print(f"  🔄  Wrong place  : {n_w}  (inside root but path is stale)")
    print(f"  ❌  Missing      : {n_m}  (cannot be found anywhere)")
    print()

    ts_tag = datetime.now().strftime("%Y%m%d_%H%M%S")
    base_name = f"Premiere_Media_Checker_{proj_stem}_{ts_tag}"

    if report_format in ("html", "both"):
        generate_html_report(
            prproj, str(project_root), classification,
            os.path.join(out_dir, base_name + ".html"),
        )
    if report_format in ("txt", "both"):
        generate_txt_report(
            prproj, str(project_root), classification,
            os.path.join(out_dir, base_name + ".txt"),
        )

    n_issues = n_e + n_w + n_m
    if n_issues == 0:
        summary = "All media is inside the project root. You're good to go! ✅"
    else:
        summary = f"{n_issues} file(s) need attention — see the report for details."

    _pause_and_exit(f"Done.  {summary}")


if __name__ == "__main__":
    main()