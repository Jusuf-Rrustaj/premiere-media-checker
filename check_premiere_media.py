"""
Premiere Pro Media Checker
===========================
Scans a .prproj file and reports which media files are missing
from the project folder — so you can consolidate everything before
archiving or cleaning up.

Usage:
    python check_premiere_media.py "C:\\Projects\\MyFilm\\project\\MyFilm.prproj"

    Optional flags:
    --folder "C:\\Projects\\MyFilm"   Override the folder to check against
                                      (default: parent folder of the .prproj file)
    --out "C:\\Reports"               Where to save the HTML/TXT report
                                      (default: same folder as .prproj)
    --format html|txt|both            Report format (default: html)
    --deep                            Also search subfolders of the project folder
                                      for files that exist but are in the wrong place
"""

import argparse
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
# 2. CHECK WHICH FILES ARE PRESENT / MISSING
# ---------------------------------------------------------------------------

def build_index(project_folder: str, deep: bool) -> dict[str, str]:
    """
    Build a filename → full_path index of every media file inside
    project_folder (optionally recursive).
    """
    index: dict[str, str] = {}
    folder = pathlib.Path(project_folder)
    walker = folder.rglob("*") if deep else folder.glob("*")
    for p in walker:
        if p.is_file() and p.suffix.lower() in MEDIA_EXTENSIONS:
            # Store by lowercase filename for case-insensitive matching
            key = p.name.lower()
            if key not in index:
                index[key] = str(p)
    return index


def classify_paths(
    media_paths: list[str],
    project_folder: str,
    deep: bool,
) -> dict:
    """
    Returns a dict with:
        present  – file is inside project_folder (correct)
        external – file exists on disk but outside project_folder
        missing  – file not found anywhere on disk
        wrong_place – file exists somewhere inside project_folder
                       but the path stored in the project is different
    """
    pf = pathlib.Path(project_folder).resolve()
    file_index = build_index(project_folder, deep)

    result = {
        "present": [],
        "external": [],
        "missing": [],
        "wrong_place": [],   # exists in folder but stored path is stale
    }

    for raw_path in media_paths:
        p = pathlib.Path(raw_path)
        filename_key = p.name.lower()

        # Does the exact path exist?
        if p.exists():
            try:
                p.resolve().relative_to(pf)
                result["present"].append(raw_path)
            except ValueError:
                result["external"].append(raw_path)
        else:
            # File doesn't exist at the stored path — is it somewhere in the folder?
            if filename_key in file_index:
                result["wrong_place"].append({
                    "original": raw_path,
                    "found_at": file_index[filename_key],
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

    section("✅  PRESENT — inside project folder", classification["present"])
    section("⚠️   EXTERNAL — exists on disk but outside project folder",
            classification["external"])
    section("🔄  WRONG PLACE — file found inside folder but path is stale",
            classification["wrong_place"],
            item_fn=lambda x: f"{_fmt_path(x['original'])}\n      → found at: {_fmt_path(x['found_at'])}")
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
            if kind == "wrong_place":
                orig = item["original"]
                found = item["found_at"]
                html_rows.append(
                    f'<tr>'
                    f'<td><span class="fname">{pathlib.Path(orig).name}</span></td>'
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
    <div class="label">Checked Against Folder</div>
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
  <h2 class="green">✅ Present — inside project folder ({n_present})</h2>
  <table>
    <tr><th>File name</th><th>Full path</th></tr>
    {rows(classification['present'], 'present')}
  </table>
</section>

<section>
  <h2 class="orange">⚠️ External — exists on disk but outside project folder ({n_external})</h2>
  <p style="font-size:0.8rem;color:#94a3b8;margin-bottom:10px;">
    These files exist but are stored elsewhere on your machine.
    Copy them into the project folder and relink in Premiere.
  </p>
  <table>
    <tr><th>File name</th><th>Current location</th></tr>
    {rows(classification['external'], 'external')}
  </table>
</section>

<section>
  <h2 class="blue">🔄 Wrong Place — found inside folder but path is stale ({n_wrong})</h2>
  <p style="font-size:0.8rem;color:#94a3b8;margin-bottom:10px;">
    Premiere still points to the old path.
    Use Premiere's "Link Media" to repoint to the found location.
  </p>
  <table>
    <tr><th>File name</th><th>Stored path (stale)</th><th>Actual location found</th></tr>
    {rows(classification['wrong_place'], 'wrong_place')}
  </table>
</section>

<section>
  <h2 class="red">❌ Missing — cannot be found anywhere ({n_missing})</h2>
  <p style="font-size:0.8rem;color:#94a3b8;margin-bottom:10px;">
    These files are not on disk. They may have been deleted or were
    never copied in. You'll need to recover them from backups or re-download.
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
# 4. CLI ENTRY POINT
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Check which media files referenced by a Premiere Pro project "
                    "are missing from the project folder.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("prproj", help="Path to the .prproj file")
    parser.add_argument(
        "--folder", "-f",
        default=None,
        help="Project folder to check against (default: parent of .prproj)",
    )
    parser.add_argument(
        "--out", "-o",
        default=None,
        help="Directory to save the report (default: same as .prproj)",
    )
    parser.add_argument(
        "--format",
        choices=["html", "txt", "both"],
        default="html",
        help="Report format (default: html)",
    )
    parser.add_argument(
        "--deep",
        action="store_true",
        help="Search all subfolders when looking for misplaced files",
    )
    args = parser.parse_args()

    # --- Validate input ---
    prproj = os.path.abspath(args.prproj)
    if not os.path.isfile(prproj):
        sys.exit(f"[ERROR] File not found: {prproj}")
    if not prproj.lower().endswith(".prproj"):
        print(f"[WARN]  File does not end in .prproj — proceeding anyway.")

    project_folder = os.path.abspath(args.folder) if args.folder else os.path.dirname(prproj)
    if not os.path.isdir(project_folder):
        sys.exit(f"[ERROR] Folder not found: {project_folder}")

    out_dir = os.path.abspath(args.out) if args.out else os.path.dirname(prproj)
    os.makedirs(out_dir, exist_ok=True)

    proj_stem = pathlib.Path(prproj).stem
    ts_tag = datetime.now().strftime("%Y%m%d_%H%M%S")
    base_name = f"media_check_{proj_stem}_{ts_tag}"

    # --- Run checks ---
    print(f"\n  Project : {prproj}")
    print(f"  Folder  : {project_folder}")
    print(f"  Deep    : {args.deep}\n")

    print("  Parsing .prproj …")
    media_paths = extract_media_paths(prproj)
    print(f"  Found {len(media_paths)} media reference(s).\n")

    if not media_paths:
        print("  No media paths found in the project file.")
        print("  This can happen if the project is empty or uses an unsupported format.")
        sys.exit(0)

    print("  Classifying files …")
    classification = classify_paths(media_paths, project_folder, args.deep)

    n_p = len(classification["present"])
    n_e = len(classification["external"])
    n_w = len(classification["wrong_place"])
    n_m = len(classification["missing"])

    print(f"\n  ✅  Present      : {n_p}")
    print(f"  ⚠️   External     : {n_e}")
    print(f"  🔄  Wrong place  : {n_w}")
    print(f"  ❌  Missing      : {n_m}")
    print()

    # --- Generate report(s) ---
    if args.format in ("html", "both"):
        generate_html_report(
            prproj, project_folder, classification,
            os.path.join(out_dir, base_name + ".html"),
        )
    if args.format in ("txt", "both"):
        generate_txt_report(
            prproj, project_folder, classification,
            os.path.join(out_dir, base_name + ".txt"),
        )

    print("\n  Done.\n")


if __name__ == "__main__":
    main()
