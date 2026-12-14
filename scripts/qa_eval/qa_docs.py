"""Checks the reference documents of a Q&A workbook against the files in the system.

For every question it reads the documents the business user named (ชื่อเอกสาร, Link เอกสาร and the
links of those cells and of แหล่งข้อมูล), finds files with those names in the search index and in the
source folder, and says whether a file is in the index for the question's scope and whether the
answer cited it. Names are compared without case, spaces, punctuation, file extensions and " - Copy",
so "FD บผญ." finds "FD บผญ..pdf". A standard such as "TFRS 16" finds a file named only "TFRS16".
When a name finds nothing but a passed answer with a matching source cited files, those files are
taken as the document, for that question and for other questions that name the same document.
"""

from __future__ import annotations

import difflib
import re
import unicodedata
from pathlib import PurePosixPath
from urllib.parse import unquote, urlsplit

URL = re.compile(r"https?://[^\s<>\"']+")
SHAREPOINT_ID = re.compile(r"[?&]id=([^&]+)")
SHARING_LINK = re.compile(r"/:([a-z]):/")  # SharePoint sharing links (/:b:/p/<user>/<token>) carry no file name
STANDARD = re.compile(r"\b(TFRS|TAS|TFRIC|TSIC|IFRS|IAS|IFRIC)\s*-?\s*(\d{1,3})\b", re.IGNORECASE)
NUMBERING = re.compile(r"^\s*\d+\s*[.)]\s*")
NO_DOCUMENT = re.compile(r"^(ไม่มี|ไม่ระบุ|ไม่ทราบ|n/?a$|-$)", re.IGNORECASE)
EXTENSION = re.compile(r"\.(pdf|xlsx|xlsm|xlsb|xls|csv|docx|doc|pptx|ppt|odp|odt|ods|rtf|msg|txt|png|jpe?g|url)$", re.I)
CONVERTED = re.compile(r"\.(docx?|pptx?|odp|odt|rtf)\.pdf$", re.IGNORECASE)  # Office files are indexed as <name>.pdf
COPY = re.compile(r"\s*-\s*copy(\s*\(\d+\))?$", re.IGNORECASE)
ONEDRIVE = re.compile(r"\s*-\s*onedrive$", re.IGNORECASE)
NAME_RATIO = 0.88  # similar names: typos such as นิยาม / นิยาย
CONTAINED = 0.6  # one name inside the other, when the shorter is at least this share of the longer

STATUS = {
    "in_scope": "อยู่ใน index ของ scope นี้",
    "other_scope": "อยู่ใน index แต่คนละ scope",
    "not_indexed": "มีในโฟลเดอร์ต้นทาง แต่ไม่อยู่ใน index",
    "not_found": "ไม่พบไฟล์ชื่อนี้",
    "website_allowed": "เว็บไซต์อยู่ใน whitelist",
    "website_blocked": "เว็บไซต์ไม่อยู่ใน whitelist",
    "sharepoint": "ลิงก์ SharePoint ไม่มีชื่อไฟล์",
    "none": "ไม่ได้ระบุเอกสาร",
}
SUMMARY = {
    "found_cited": "พบไฟล์ในระบบ AI อ้างอิงไฟล์นี้",
    "found_not_cited": "พบไฟล์ในระบบ แต่ AI ไม่ได้อ้างอิง",
    "found": "พบไฟล์ในระบบ ยังไม่ได้ถาม",
    "partly_found": "พบบางไฟล์ ที่เหลือไม่อยู่ใน scope นี้",
    "other_scope": "ไฟล์อยู่ใน index แต่คนละ scope",
    "not_indexed": "มีไฟล์ในโฟลเดอร์ต้นทาง แต่ไม่อยู่ใน index",
    "not_found": "ไม่พบไฟล์ทั้งใน index และโฟลเดอร์ต้นทาง",
    "website_allowed": "เว็บไซต์ภายนอก อยู่ใน whitelist",
    "website_blocked": "เว็บไซต์ภายนอก ไม่อยู่ใน whitelist",
    "sharepoint": "ลิงก์ SharePoint ไม่มีชื่อไฟล์ ต้องเปิดลิงก์ดูเอง",
    "none": "ไม่ได้ระบุเอกสาร",
}
HOW = {"name": "ชื่อตรงกัน", "similar": "ชื่อใกล้เคียง", "standard": "รหัสมาตรฐาน", "alias": "config.json",
       "cited": "ไฟล์ที่ข้อซึ่งผ่านอ้างอิง"}


def norm(text: str) -> str:
    """A name without case, spaces, punctuation, symbols, file extensions and ' - Copy'."""
    text = unicodedata.normalize("NFC", text or "").strip().lower()
    for _ in range(2):  # Slide.odp.pdf
        text = EXTENSION.sub("", text).strip()
    text = COPY.sub("", ONEDRIVE.sub("", text))
    return "".join(ch for ch in text if unicodedata.category(ch)[0] not in "PZSC")


def standards(text: str) -> set[str]:
    return {f"{m.group(1).lower()}{int(m.group(2))}" for m in STANDARD.finditer(text or "")}


def source_path(index_path: str) -> str:
    """The path of the original file: 'a/Slide.odp.pdf' -> 'a/Slide.odp'."""
    return index_path[:-4] if CONVERTED.search(index_path) else index_path


# ---------------------------------------------------------------- reference documents of a question


def _name(text: str) -> str:
    return ONEDRIVE.sub("", NUMBERING.sub("", text).strip(" \u00a0\t-")).strip()


def _from_link(link: str) -> dict | None:
    link = unquote(link).strip()
    found = SHAREPOINT_ID.search(link)
    if found:
        path = found.group(1)
        name = path.rstrip("/").rsplit("/", 1)[-1]
        # a folder or a page (no extension) names no file
        return {"kind": "file", "text": name, "sharepoint_path": path} if EXTENSION.search(name) else None
    host = (urlsplit(link).hostname or "").lower()
    if SHARING_LINK.search(link) or host.endswith("sharepoint.com") or not host:
        kind = SHARING_LINK.search(link)
        return {"kind": "sharepoint", "text": link, "folder": bool(kind and kind.group(1) == "f")}
    return {"kind": "website", "text": link, "url": link, "host": host}


def reference_items(q: dict) -> list[dict]:
    """The documents a question names: files (by name), websites and SharePoint links without a name."""
    files, websites, sharepoint = [], [], []
    seen = set()

    def identity(item):
        if item["kind"] == "file":
            return norm(item["text"])
        if item["kind"] == "sharepoint":  # the same link written in full and as a relative hyperlink
            found = SHARING_LINK.search(item["text"])
            return item["text"][found.start():].split("?")[0] if found else item["text"]
        return item["text"]

    def add(item):
        k = (item["kind"], identity(item))
        if k[1] and k not in seen:
            seen.add(k)
            {"file": files, "website": websites, "sharepoint": sharepoint}[item["kind"]].append(item)

    no_document = False
    for field in ("doc", "link"):
        for line in re.split(r"[\r\n]+", q.get(field) or ""):
            for url in URL.findall(line):
                item = _from_link(url)
                if item:
                    add(item)
            text = _name(URL.sub("", line))
            if not norm(text):
                continue
            if NO_DOCUMENT.match(text):
                no_document = True
                continue
            add({"kind": "file", "text": text})
    for link in q.get("links") or []:
        item = _from_link(link)
        if item:
            add(item)
    for url in URL.findall(q.get("source") or ""):
        item = _from_link(url)
        if item and item["kind"] == "website":
            add(item)
    if files:
        sharepoint = []  # the names already say which files the links point to
    items = files + sharepoint + websites
    if not items and no_document:
        items = [{"kind": "none", "text": _name(q.get("doc") or "")}]
    return items


# ---------------------------------------------------------------- files in the system


class Catalog:
    """Files of the search index (with the scopes that may see them) and of the source folder."""

    def __init__(self, index_files: dict[str, list[str]], source_files: list[str]):
        self.files: dict[str, dict] = {}
        for index_path, scopes in index_files.items():
            entry = self._entry(source_path(index_path))
            entry["index_path"] = index_path
            entry["scopes"] = sorted(set(entry["scopes"]) | set(scopes))
        for path in source_files:
            self._entry(path)["in_source"] = True
        self.by_name: dict[str, list[dict]] = {}
        for entry in self.files.values():
            self.by_name.setdefault(norm(PurePosixPath(entry["path"]).name), []).append(entry)
        self.by_name.pop("", None)
        self._matchers = {name: difflib.SequenceMatcher(None, "", name, autojunk=False) for name in self.by_name}

    def _entry(self, path: str) -> dict:
        return self.files.setdefault(path, {"path": path, "index_path": None, "scopes": [], "in_source": False})

    def by_index_path(self, index_path: str) -> dict | None:
        entry = self.files.get(source_path(index_path))
        return entry if entry and entry["index_path"] == index_path else None

    def find(self, text: str, aliases: list[dict] | None = None) -> tuple[list[dict], str | None]:
        """Files whose name is the document's name, and how they were found."""
        for alias in aliases or []:
            if alias["name"] and norm(alias["name"]) in norm(text):
                wanted = {norm(f) for f in alias["files"]}
                found = [e for e in self.files.values()
                         if norm(PurePosixPath(e["path"]).name) in wanted or norm(e["path"]) in wanted]
                if found:
                    return found, "alias"
        variants = {norm(text), norm(re.sub(r"\s*\(.*\)\s*$", "", text))} - {""}
        if not variants:
            return [], None
        codes = standards(text)
        best, how, found = 0.0, None, []
        for name, entries in self.by_name.items():
            for t in variants:
                if t == name:
                    score, kind = 1.0, "name"
                elif name in codes:
                    score, kind = 0.95, "standard"
                elif (name in t or t in name) and min(len(t), len(name)) / max(len(t), len(name)) >= CONTAINED:
                    score, kind = 0.9, "similar"
                else:
                    matcher = self._matchers[name]
                    matcher.set_seq1(t)
                    if matcher.real_quick_ratio() < NAME_RATIO or matcher.quick_ratio() < NAME_RATIO:
                        continue
                    score, kind = matcher.ratio(), "similar"
                    if score < NAME_RATIO:
                        continue
                if score > best:
                    best, how, found = score, kind, list(entries)
                elif score == best and score > 0:
                    found += [e for e in entries if e not in found]
        return found, how


def _status(files: list[dict], scope: str) -> str:
    if any(scope in f["scopes"] for f in files):
        return "in_scope"
    if any(f["scopes"] for f in files):
        return "other_scope"
    if files:
        return "not_indexed"
    return "not_found"


def _website_status(item: dict, websites: list[dict], scope: str) -> str:
    def same(host, allowed):
        return host == allowed or host == "www." + allowed or "www." + host == allowed

    for site in websites:
        allowed = (urlsplit(site["url"]).hostname or "").lower()
        if same(item["host"], allowed) and site.get("scope_code", "All") in ("All", "", scope):
            return "website_allowed"
    return "website_blocked"


def _summary(items: list[dict], asked: bool) -> str:
    named = [i for i in items if i["kind"] in ("file", "sharepoint")]
    if named:
        files = [i for i in named if i["kind"] == "file"]
        in_scope = [i for i in files if i["status"] == "in_scope"]
        if in_scope and len(in_scope) == len(named):
            if not asked:
                return "found"
            return "found_cited" if any(i["cited"] for i in in_scope) else "found_not_cited"
        if in_scope:
            return "partly_found"
        for code in ("other_scope", "not_indexed", "not_found"):
            if any(i["status"] == code for i in files):
                return code
        return "sharepoint"
    websites = [i for i in items if i["kind"] == "website"]
    if websites:
        return "website_allowed" if any(i["status"] == "website_allowed" for i in websites) else "website_blocked"
    return "none"


def check_question(q: dict, answer: dict | None, catalog: Catalog, websites: list[dict], aliases: list[dict],
                   learned: dict[str, list[str]] | None = None) -> dict:
    scope = q["scope"]
    cited = sorted({c["filepath"] for c in (answer or {}).get("citations") or [] if c.get("filepath")})
    asked = bool(answer and (answer.get("answer") or answer.get("citations")))
    items = []
    for item in reference_items(q):
        item = dict(item)
        if item["kind"] == "file":
            files, how = catalog.find(item["text"], aliases)
            if not files and learned and norm(item["text"]) in learned:
                files = [f for f in (catalog.by_index_path(p) for p in learned[norm(item["text"])]) if f]
                how = "cited" if files else None
            item["files"] = [
                {"path": f["path"], "index_path": f["index_path"], "scopes": f["scopes"], "in_source": f["in_source"]}
                for f in sorted(files, key=lambda f: f["path"])
            ]
            item["how"] = how
            item["status"] = _status(files, scope)
            item["cited"] = any(f["index_path"] in cited for f in files)
            item["asked"] = asked
        elif item["kind"] == "website":
            item["status"] = _website_status(item, websites, scope)
        else:
            item["status"] = item["kind"] if item["kind"] in ("sharepoint", "none") else "not_found"
        item["label"] = STATUS[item["status"]]
        same = next((i for i in items if i["kind"] == "file" and item["kind"] == "file" and item["files"]
                     and [f["path"] for f in i["files"]] == [f["path"] for f in item["files"]]), None)
        if same is None:  # the same file named twice, as in ชื่อเอกสาร and Link เอกสาร, is one document
            items.append(item)
    code = _summary(items, asked)
    return {"code": code, "label": SUMMARY[code], "items": items, "cited_files": cited}


def learn_from_passed(questions: list[dict], answers: dict, grades: dict, catalog: Catalog, websites, aliases,
                      key) -> dict[str, list[str]]:
    """Document name -> files cited by a passed answer whose source matched, for names that find no file."""
    learned: dict[str, list[str]] = {}
    for q in questions:
        k = key(q["sheet"], q["row"])
        grade = grades.get(k) or {}
        if grade.get("verdict") != "Passed" or grade.get("source") != "match":
            continue
        result = check_question(q, answers.get(k), catalog, websites, aliases)
        files = [i for i in result["items"] if i["kind"] == "file"]
        if len(files) == 1 and files[0]["status"] == "not_found" and result["cited_files"]:
            learned.setdefault(norm(files[0]["text"]), result["cited_files"])
    return learned


def check_all(questions: list[dict], answers: dict, grades: dict, catalog: Catalog, websites: list[dict],
              aliases: list[dict], key) -> dict:
    learned = learn_from_passed(questions, answers, grades, catalog, websites, aliases, key)
    return {
        key(q["sheet"], q["row"]): check_question(q, answers.get(key(q["sheet"], q["row"])), catalog, websites,
                                                  aliases, learned)
        for q in questions
    }


def item_lines(item: dict) -> str:
    """One reference document for the report: its name, what was found and where."""
    head = item["text"] if item["kind"] != "none" else (item["text"] or "-")
    status = item["label"]
    if item["kind"] == "file" and item["status"] == "in_scope" and item.get("asked", True):
        status += ", AI อ้างอิง" if item["cited"] else ", AI ไม่ได้อ้างอิง"
    if item.get("how") and item["how"] != "name":
        status += f" (จับคู่จาก{HOW[item['how']]})"
    lines = [head, status]
    for f in item.get("files") or []:
        where = f["index_path"] or f["path"]
        scopes = ", ".join(f["scopes"]) if f["scopes"] else "ไม่อยู่ใน index"
        lines.append(f"{where} [{scopes}]")
    return "\n".join(lines)
