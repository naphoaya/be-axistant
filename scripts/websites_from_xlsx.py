"""Converts the website whitelist spreadsheet to backend/uc01_chat/config/external_websites.json.

    python scripts/websites_from_xlsx.py "../Vendor/บญญ/UC01/UC01-6/Input/Masterdata/external_website.xlsx"

Columns: LINK (URL), DETAIL (name), UC (department and scope, for example "บญญ UC01-6";
several scopes may be separated by commas). A row without a scope is open to every user of the UC.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

import openpyxl

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from backend.uc01_chat.websites import ALL_SCOPES, Website  # noqa: E402

SCOPE_RE = re.compile(r"UC-?(\d{1,2})-(\d{1,3})", re.IGNORECASE)


def parse_scopes(text: str) -> list[tuple[str, str]]:
    """'บญญ UC01-6, บบญ UC01-22' -> [('บญญ', 'UC-01-6'), ('บบญ', 'UC-01-22')]"""
    pairs = []
    for part in re.split(r"[,;\n]", text or ""):
        match = SCOPE_RE.search(part)
        if match:
            department = SCOPE_RE.sub("", part).strip()
            pairs.append((department, f"UC-{int(match.group(1)):02d}-{int(match.group(2))}"))
    return pairs


def read_sheet(path: Path) -> list[dict]:
    sheet = openpyxl.load_workbook(path, data_only=True).worksheets[0]
    rows = list(sheet.iter_rows(values_only=True))
    header = [str(h or "").strip().upper() for h in rows[0]]
    column = {name: header.index(name) for name in ("LINK", "DETAIL", "UC") if name in header}
    if "LINK" not in column:
        raise SystemExit("The first row needs a LINK column")

    websites = []
    for row in rows[1:]:
        url = str(row[column["LINK"]] or "").strip()
        if not url:
            continue
        name = str(row[column["DETAIL"]] or "").strip() if "DETAIL" in column else ""
        scopes = parse_scopes(str(row[column["UC"]] or "")) if "UC" in column else []
        for department, scope in scopes or [("", ALL_SCOPES)]:
            site = Website(url=url, name=name, scope_code=scope, department=department)  # validates and cleans
            websites.append(site.model_dump())
    return websites


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("xlsx", type=Path)
    parser.add_argument("--out", type=Path, default=ROOT / "backend" / "uc01_chat" / "config" / "external_websites.json")
    args = parser.parse_args()
    websites = read_sheet(args.xlsx)
    data = {"_note": f"สร้างจาก {args.xlsx.name} ด้วย scripts/websites_from_xlsx.py", "websites": websites}
    args.out.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"{len(websites)} website(s) written to {args.out}")


if __name__ == "__main__":
    main()
