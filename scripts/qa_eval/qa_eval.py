"""Tests the chat with the questions of a Q&A workbook, grades the answers and writes a result workbook.

    .venv\\Scripts\\python scripts\\qa_eval\\qa_eval.py serve      (web page with every step below)
    .venv\\Scripts\\python scripts\\qa_eval\\qa_eval.py extract "..\\Q&A for UC01_Accounting_Template.xlsx"
    .venv\\Scripts\\python scripts\\qa_eval\\qa_eval.py ask
    .venv\\Scripts\\python scripts\\qa_eval\\qa_eval.py grade
    .venv\\Scripts\\python scripts\\qa_eval\\qa_eval.py docs
    .venv\\Scripts\\python scripts\\qa_eval\\qa_eval.py report

Each test run is a folder of JSON files, --out/--run (default qa_results/default). ask and grade skip
what is already done, so a step that stops part way can be run again. Each question is asked through
/conversation as a user who holds only the scope of its sheet: "MVP UC01-1 ทส.บญญ." is department บญญ,
scope UC-01-1. docs looks up the documents each question names in the index and the source folder.
config.json lists questions that continue an earlier one and documents stored under another name.
"""

from __future__ import annotations

import argparse
import asyncio
import contextvars
import json
import logging
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE))

import qa_docs  # noqa: E402

SHEET_SCOPE = re.compile(r"UC-?(\d{1,2})-(\d{1,3})\s*(.*)$", re.IGNORECASE)
VERDICTS = ["Passed", "Partial", "Not Pass", "Need Discussion"]
ISSUES = ["Wrong Answer", "Incomplete Answer", "Wrong Source", "Not Found Source", "OCR Error", "Other (Please specify)"]
SOURCE_TH = {"match": "ตรง", "partial": "ตรงบางส่วน", "mismatch": "ไม่ตรง", "none": "ไม่มีอ้างอิง", "n/a": "ไม่ได้ระบุเอกสาร"}
# The citation counts as right when it is the reference document, on any of its pages or as one of several
# reference documents, or when the Q&A file names no document.
CITATION_OK = ("match", "partial", "n/a")
PARTIAL_KINDS = {"source": "ตอบถูก citation ผิด", "answer": "citation ถูก ตอบไม่ตรง"}
# Template columns of the Q&A workbook (row 2 of each sheet)
COLUMNS = {
    "no": "NO",
    "req": "Requirement ID",
    "topic": "หัวข้อ",
    "question": "คำถาม",
    "expected": "คำตอบ",
    "doc": "ชื่อเอกสาร",
    "page": "Page",
    "link": "Link เอกสาร",
    "source": "แหล่งข้อมูล / MCP Citation",
    "remark": "User Remark 1",
}
LINKED = ("doc", "link", "source")  # cells whose hyperlinks may point to the reference document
RUN_NAME = re.compile(r"^[^\\/:*?\"<>|]{1,80}$")


def load_config(path: Path) -> dict:
    config = json.loads(path.read_text(encoding="utf-8"))
    config.setdefault("sheets", {})
    config.setdefault("follow_ups", [])
    config.setdefault("document_aliases", [])
    return config


def run_dir(out: Path, run: str) -> Path:
    """The folder of one test run inside out."""
    if not RUN_NAME.match(run) or run.strip(" .") != run or run in (".", ".."):
        raise ValueError(f"Invalid run name {run!r}")
    return out / run


def read_json(path: Path, default):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def write_json(path: Path, data) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def key(sheet: str, row: int) -> str:
    return f"{sheet}|{row}"


# ---------------------------------------------------------------- extract


def sheet_scope(sheet: str, overrides: dict | None = None) -> tuple[str, str]:
    """'MVP UC01-1 ทส.บญญ.' -> ('บญญ', 'UC-01-1'). The department is the last unit of the name."""
    if overrides and sheet in overrides:
        return overrides[sheet]["department"], overrides[sheet]["scope"]
    match = SHEET_SCOPE.search(sheet)
    if not match:
        raise ValueError(f"No UC scope in sheet name {sheet!r}; add it to config.json sheets")
    units = [u for u in re.split(r"[.\s]+", match.group(3)) if u]
    if not units:
        raise ValueError(f"No department in sheet name {sheet!r}; add it to config.json sheets")
    return units[-1], f"UC-{int(match.group(1)):02d}-{int(match.group(2))}"


def clean(value) -> str:
    return "" if value is None else str(value).replace("\xa0", " ").strip()


def read_questions(workbook_path: Path, prefix: str, overrides: dict | None = None) -> list[dict]:
    """Questions of the sheets whose name starts with prefix, without Example rows and empty questions."""
    import warnings

    import openpyxl

    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Data Validation extension is not supported")  # not needed here
        workbook = openpyxl.load_workbook(workbook_path, data_only=True)
    questions = []
    for sheet in workbook.worksheets:
        if not sheet.title.upper().startswith(prefix.upper()):
            continue
        department, scope = sheet_scope(sheet.title, overrides)
        header = [clean(c) for c in next(sheet.iter_rows(min_row=2, max_row=2, values_only=True))]
        position = {name: i for i, name in reversed(list(enumerate(header)))}
        for number, cells in enumerate(sheet.iter_rows(min_row=3), start=3):
            values = dict(zip(header, (clean(c.value) for c in cells)))
            item = {field: values.get(column, "") for field, column in COLUMNS.items()}
            if not item["question"] or item["req"].lower() == "example":
                continue
            links = []
            for field in LINKED:
                i = position.get(COLUMNS[field])
                link = getattr(cells[i], "hyperlink", None) if i is not None and i < len(cells) else None
                target = clean(unquote(link.target)) if link is not None and link.target else ""
                if target and target not in links:
                    links.append(target)
            questions.append(
                {"sheet": sheet.title, "row": number, "department": department, "scope": scope, **item, "links": links}
            )
    return questions


def cmd_extract(args, config) -> None:
    workbook = Path(args.workbook or ROOT / config.get("workbook", ""))
    if not workbook.is_file():
        raise SystemExit(f"Workbook not found: {workbook}")
    prefix = args.prefix or config.get("sheet_prefix", "MVP")
    questions = read_questions(workbook, prefix, config["sheets"])
    write_json(
        args.dir / "questions.json",
        {
            "source": workbook.name,
            "prefix": prefix,
            "extracted_at": datetime.now().isoformat(timespec="seconds"),
            "questions": questions,
        },
    )
    sheets = {}
    for q in questions:
        sheets[q["sheet"]] = sheets.get(q["sheet"], 0) + 1
    for sheet, count in sheets.items():
        print(f"{count:4}  {sheet}")
    print(f"{len(questions)} questions -> {args.dir / 'questions.json'}")


# ---------------------------------------------------------------- ask


def chains(questions: list[dict], follow_ups: list[dict]) -> list[list[str]]:
    """Questions in asking order. A question that continues an earlier one is asked after it, in the
    same conversation; every other question starts a conversation of its own."""
    known = {key(q["sheet"], q["row"]) for q in questions}
    after = {key(f["sheet"], f["row"]): key(f["sheet"], f["after_row"]) for f in follow_ups}
    after = {k: v for k, v in after.items() if k in known and v in known}
    nxt = {v: k for k, v in after.items()}
    result = []
    for q in questions:
        k = key(q["sheet"], q["row"])
        if k in after:
            continue
        chain = [k]
        while chain[-1] in nxt:
            chain.append(nxt[chain[-1]])
        result.append(chain)
    return result


def final_grade(grade: dict) -> dict:
    """The verdict on the page and in the report. The grader judges the answer (right only when its verdict
    is Passed) and, separately, the citation. Both right is Passed, only the answer right is Partial
    "ตอบถูก citation ผิด", only the citation right is Partial "citation ถูก ตอบไม่ตรง", neither is Not Pass.
    Need Discussion stays as it is."""
    verdict, cited = grade.get("verdict"), grade.get("source") in CITATION_OK
    issue = grade.get("issue_category") or ""
    if verdict == "Passed" and not cited:
        return {"verdict": "Partial", "partial_kind": "source", "issue": issue or "Wrong Source"}
    if verdict in ("Partial", "Not Pass"):
        if cited:
            return {"verdict": "Partial", "partial_kind": "answer", "issue": issue}
        return {"verdict": "Not Pass", "partial_kind": "", "issue": issue or "Wrong Source"}
    return {"verdict": verdict, "partial_kind": "", "issue": issue}


def select(questions: list[dict], only: list[str] | None = None, verdicts: list[str] | None = None,
           grades: dict | None = None) -> list[dict]:
    """Questions of the sheets (or sheet|row keys) in only, whose grade is one of verdicts."""

    def chosen(q):
        k = key(q["sheet"], q["row"])
        if only and not any(o == k or o in q["sheet"] for o in only):
            return False
        return not verdicts or final_grade((grades or {}).get(k, {}))["verdict"] in verdicts

    return [q for q in questions if chosen(q)]


def cmd_ask(args, config) -> None:
    data = read_json(args.dir / "questions.json", None)
    if data is None:
        raise SystemExit(f"Run extract first: {args.dir / 'questions.json'} not found")
    out_path = args.dir / "answers.json"
    answers = read_json(out_path, {})
    verdicts = [v.strip() for v in args.verdict.split(",")] if args.verdict else None
    chosen = select(data["questions"], args.only, verdicts, read_json(args.dir / "grades.json", {}))
    if not args.again:
        chosen = [q for q in chosen if not answers.get(key(q["sheet"], q["row"]), {}).get("answer")]
    if args.limit:
        chosen = chosen[: args.limit]
    to_ask = {key(q["sheet"], q["row"]) for q in chosen}
    if not to_ask:
        print("Nothing to ask: the chosen questions are answered (use --again to ask them again)")
        return
    if args.entra:
        os.environ["AZURE_OPENAI_API_KEY"] = ""  # call Azure OpenAI with the developer's Entra identity
    # Only warnings and errors of the backend: its INFO lines (requests, answer traces) bury the progress
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    os.chdir(ROOT)
    import app as appmod  # loads settings and, when configured, the system trust store

    import backend.uc01_chat.routes as chat_routes
    from backend.shared.models import UserContext
    from backend.shared.settings import get_settings

    for name in ("azure", "httpx", "openai", "semantic_kernel"):
        logging.getLogger(name).setLevel(logging.WARNING)
    uc_code = get_settings().uc_code
    by_key = {key(q["sheet"], q["row"]): q for q in data["questions"]}
    follows = {key(f["sheet"], f["row"]): f["after_row"] for f in config["follow_ups"]}
    asking = contextvars.ContextVar("asking")  # the question being asked; copied into the request task

    async def as_tester():
        q = asking.get()
        return UserContext(
            user_id="qa-test",
            display_name="QA test",
            department=q["department"],
            uc_code=uc_code,
            visible_scopes=[q["scope"]],
            scope_roles={q["scope"]: ["viewer"]},
        )

    chat_routes.current_user = as_tester
    lock = asyncio.Lock()

    async def ask(client, k, history):
        q = by_key[k]
        asking.set(q)
        started = time.time()
        try:
            messages = [*history, {"role": "user", "content": q["question"]}]
            response = await asyncio.wait_for(
                client.post("/conversation", json={"messages": messages}), timeout=args.timeout
            )
            body, status = await response.get_json(), response.status_code
        except Exception as exc:  # noqa: BLE001  (one failed question must not stop the run)
            body, status = {"error": f"{type(exc).__name__}: {exc}"}, 0
        choice = ((body or {}).get("choices") or [{}])[0]
        answer, citations = "", []
        for message in choice.get("messages", []):
            if message.get("role") == "tool":
                try:
                    citations = json.loads(message["content"]).get("citations", [])
                except (ValueError, TypeError):
                    citations = []
            elif message.get("role") == "assistant":
                answer = message.get("content", "")
        for c in citations:
            c["content"] = (c.get("content") or "")[:600]
        result = {
            "sheet": q["sheet"],
            "row": q["row"],
            "scope": q["scope"],
            "question": q["question"],
            "history_from_row": follows.get(k) if history else None,
            "status": status,
            "seconds": round(time.time() - started, 1),
            "answer": answer,
            "citations": citations,
            "agent": (body or {}).get("agent"),
            "error": None if answer else json.dumps(body, ensure_ascii=False)[:1500],
            "tested_at": datetime.now().isoformat(timespec="seconds"),
        }
        async with lock:
            answers[k] = result
            write_json(out_path, answers)
            asked.add(k)
        print(f"[{len(asked)}/{len(to_ask)}] {status} {result['seconds']:6.1f}s cites={len(citations):2} {k}", flush=True)
        return result

    async def run_chain(client, semaphore, chain):
        # Ask the chosen questions of a chain in order. An earlier question that is not chosen gives its
        # answer as history, and is asked too if it has none, because the follow-up refers to it.
        last = max(i for i, k in enumerate(chain) if k in to_ask)
        async with semaphore:
            history = []
            for k in chain[: last + 1]:
                done = answers.get(k)
                if k in to_ask or not (done and done.get("answer")):
                    done = await ask(client, k, history)
                history += [
                    {"role": "user", "content": by_key[k]["question"]},
                    {"role": "assistant", "content": done.get("answer", "")},
                ]

    asked: set[str] = set()
    todo = [c for c in chains(data["questions"], config["follow_ups"]) if any(k in to_ask for k in c)]

    async def main():
        application = appmod.create_app()
        async with application.test_app() as test_app:
            client = test_app.test_client()
            semaphore = asyncio.Semaphore(args.concurrency)
            await asyncio.gather(*(run_chain(client, semaphore, c) for c in todo))

    print(f"Asking {len(to_ask)} questions", flush=True)
    asyncio.run(main())
    answered = sum(1 for k in by_key if answers.get(k, {}).get("answer"))
    print(f"{answered} of {len(by_key)} answered -> {out_path}")


# ---------------------------------------------------------------- grade

GRADER = """You grade answers of an accounting knowledge assistant for PTT against a reference written by the business user.

Inputs: the question, the reference answer, the reference document and page, the user's remark, the assistant's answer and the assistant's citations (title, page or sheet and cell range, or URL).

Key facts are numbers, percentages, amounts, units, dates and deadlines, names of departments and units, T-codes, document names, and the conclusion (for example asset or expense, lease or not a lease).
Key facts are only what the question asks for. When the question asks for several things (for example which unit is responsible and what it does), each one is a key fact. Details of the reference that the question does not ask for, such as background, the purpose of a unit, its place in the organization chart or the date of the data, are supporting details: leaving them out does not make an answer Partial.
The user remark, when present, states what the business user expects beyond the reference (for example that the answer must use the company's minimum value); treat it as part of the reference.
An answer that leans to the right conclusion but says it cannot confirm it is Partial. An answer that says it cannot conclude, or reaches another conclusion, while the reference has a firm conclusion is Not Pass.

verdict:
- "Passed": the conclusion and every key fact of the reference are in the answer. Different wording, more detail or a different order is fine. Numbers that differ only by rounding are equal.
- "Partial": the conclusion is right but some key facts are missing, or some key facts are right and others missing.
- "Not Pass": a wrong conclusion, a wrong key number or unit, the answer says the information is not available while the reference has it, or it answers a different question.
- "Need Discussion": the reference answer is empty, a placeholder or template (for example "ปี xxxx" or "1. ชื่อ tax advisory ..."), or it needs data that the reference itself says is missing. Then judge whether the answer is reasonable and grounded, and say what the business user must confirm.

correctness: 2 = all key facts right, 1 = partly right, 0 = wrong or missing. For "Need Discussion" give your best estimate.

source:
- "match": a citation is the reference document (same document, allowing small differences in the name, such as a file extension, "Slide KM" or a revision), and the page or sheet fits when the reference gives one.
- "partial": the reference document is cited but on other pages, or only some of several reference documents are cited.
- "mismatch": citations exist but none is the reference document.
- "none": the answer has no citation.
- "n/a": the reference names no document.

issue_category: "" when Passed. Otherwise exactly one of "Wrong Answer", "Incomplete Answer", "Wrong Source", "Not Found Source", "Other (Please specify)". Use "Wrong Answer" for wrong facts or conclusions, "Incomplete Answer" for missing key facts, "Wrong Source" when the facts are fine but the cited document is not the reference, "Not Found Source" when the assistant found nothing.

reason: Thai, one to three short sentences. Name the specific facts that are missing or wrong, and what is right. No praise.

Reply with JSON only: {"verdict": "...", "correctness": 0, "source": "...", "issue_category": "...", "reason": "..."}"""


def citation_text(c: dict) -> str:
    if c.get("url") and not c.get("filepath"):
        return f"{c.get('title') or ''} {c['url']}".strip()
    where = []
    file = (c.get("filepath") or "").replace("\\", "/").rsplit("/", 1)[-1]
    title = str(c.get("title") or "")
    if file and title not in file and file.rsplit(".", 1)[0] not in title:
        where.append(f"file {file}")  # a table answer is titled by its query, not by the file
    if c.get("page"):
        where.append(f"page {c['page']}")
    if c.get("sheet"):
        where.append(f"sheet {c['sheet']} {c.get('cell') or ''}".strip())
    return f"{c.get('title')} ({', '.join(where)})" if where else str(c.get("title"))


def document_name(doc: str, aliases: list[dict]) -> str:
    """The reference document as the grader should look for it, with the files it is stored as."""
    for alias in aliases:
        if alias["name"] in doc:
            files = ", ".join(alias["files"])
            return doc.replace(alias["name"], f"{alias['name']} (stored in the system as {files})")
    return doc


def grading_prompt(q: dict, a: dict, aliases: list[dict]) -> str:
    cites = "\n".join(f"[doc{i}] {citation_text(c)}" for i, c in enumerate(a.get("citations") or [], 1))
    return f"""Question:
{q['question']}

Reference answer:
{q['expected'][:6000] or '(empty)'}

Reference document: {document_name(q['doc'], aliases) or '(none)'}
Reference page: {q['page'] or '-'}
Reference source note: {q['source'] or '-'}
User remark: {q['remark'] or '-'}

Assistant answer:
{(a.get('answer') or '(no answer)')[:9000]}

Assistant citations:
{cites or '(none)'}"""


def valid_grade(grade: dict) -> bool:
    return (
        grade.get("verdict") in VERDICTS
        and grade.get("source") in SOURCE_TH
        and grade.get("issue_category", "") in ("", *ISSUES)
    )


def cmd_grade(args, config) -> None:
    from backend.shared.settings import get_settings

    settings = get_settings()
    if settings.use_system_truststore:
        import truststore

        truststore.inject_into_ssl()
    from azure.identity import DefaultAzureCredential, get_bearer_token_provider
    from openai import AsyncAzureOpenAI

    questions = {key(q["sheet"], q["row"]): q for q in read_json(args.dir / "questions.json", {}).get("questions", [])}
    answers = read_json(args.dir / "answers.json", {})
    out_path = args.dir / "grades.json"
    grades = {} if args.again else read_json(out_path, {})
    model = args.deployment or settings.main_deployment
    client = AsyncAzureOpenAI(
        azure_endpoint=settings.azure_openai_endpoint,
        api_version=settings.azure_openai_api_version,
        azure_ad_token_provider=get_bearer_token_provider(
            DefaultAzureCredential(), "https://cognitiveservices.azure.com/.default"
        ),
        max_retries=6,
    )

    async def main():
        semaphore, lock = asyncio.Semaphore(args.concurrency), asyncio.Lock()

        async def grade(k, a):
            async with semaphore:
                try:
                    response = await client.chat.completions.create(
                        model=model,
                        messages=[
                            {"role": "system", "content": GRADER},
                            {"role": "user", "content": grading_prompt(questions[k], a, config["document_aliases"])},
                        ],
                        response_format={"type": "json_object"},
                        reasoning_effort=args.reasoning_effort,
                    )
                    result = json.loads(response.choices[0].message.content)
                except Exception as exc:  # noqa: BLE001  (left ungraded; run grade again)
                    print(f"failed {k}: {type(exc).__name__}: {str(exc)[:200]}", flush=True)
                    return
                if not valid_grade(result):
                    print(f"unexpected grade {k}: {result}", flush=True)
                    return
                async with lock:
                    grades[k] = {**result, "grader": model, "answer_tested_at": a.get("tested_at")}
                    write_json(out_path, grades)
                    done.append(k)
                print(f"[{len(done)}/{len(todo)}] {result['verdict']:15} {result['source']:8} {k}", flush=True)

        # an answer asked again after it was graded is graded again
        todo = [
            (k, a) for k, a in answers.items()
            if k in questions and grades.get(k, {}).get("answer_tested_at") != a.get("tested_at")
        ]
        done: list[str] = []
        print(f"Grading {len(todo)} answers", flush=True)
        await asyncio.gather(*(grade(k, a) for k, a in todo))

    asyncio.run(main())
    print(f"{len(grades)} of {len(answers)} graded -> {out_path}")


# ---------------------------------------------------------------- docs


def source_files(folder: Path) -> list[str]:
    """Paths of the files in folder, relative to it with forward slashes, as the index stores them."""
    base = str(folder.resolve())
    walk_root = "\\\\?\\" + base if os.name == "nt" else base  # some source folders exceed MAX_PATH
    files = []
    for dirpath, _, names in os.walk(walk_root):
        for name in names:
            files.append(os.path.relpath(os.path.join(dirpath, name), walk_root).replace("\\", "/"))
    return sorted(files)


def cmd_docs(args, config) -> None:
    data = read_json(args.dir / "questions.json", None)
    if data is None:
        raise SystemExit(f"Run extract first: {args.dir / 'questions.json'} not found")
    if any("links" not in q for q in data["questions"]):
        raise SystemExit("questions.json comes from an older version without document links; run extract again")
    os.chdir(ROOT)
    from backend.shared.settings import get_settings

    settings = get_settings()
    if settings.use_system_truststore:
        import truststore

        truststore.inject_into_ssl()
    from azure.identity import DefaultAzureCredential
    from azure.search.documents import SearchClient

    for name in ("azure", "httpx"):
        logging.getLogger(name).setLevel(logging.WARNING)
    client = SearchClient(settings.search_endpoint, settings.search_index_documents, DefaultAzureCredential())
    path_field, scope_field = settings.search_field_filepath, settings.search_field_share_with
    index_files: dict[str, set] = {}
    for doc in client.search(search_text="*", select=[path_field, scope_field], top=100000):
        scopes = doc.get(scope_field) or []
        index_files.setdefault(doc[path_field], set()).update([scopes] if isinstance(scopes, str) else scopes)
    print(f"{len(index_files)} files in index {settings.search_index_documents}", flush=True)

    folder = Path(args.source) if args.source else (ROOT / config["source_folder"] if config.get("source_folder") else None)
    folder = folder.resolve() if folder else None
    found = source_files(folder) if folder and folder.is_dir() else []
    print(f"{len(found)} files in source folder {folder}" if found else f"No source folder checked ({folder})", flush=True)

    websites = []
    if settings.external_websites_path and Path(settings.external_websites_path).is_file():
        websites = read_json(Path(settings.external_websites_path), {}).get("websites", [])
    catalog = qa_docs.Catalog({p: sorted(s) for p, s in index_files.items()}, found)
    results = qa_docs.check_all(
        data["questions"], read_json(args.dir / "answers.json", {}), read_json(args.dir / "grades.json", {}),
        catalog, websites, config["document_aliases"], key,
    )
    write_json(
        args.dir / "documents.json",
        {
            "checked_at": datetime.now().isoformat(timespec="seconds"),
            "index": settings.search_index_documents,
            "index_files": len(index_files),
            "source_folder": str(folder) if found else None,
            "source_files": len(found),
            "questions": results,
        },
    )
    counts: dict[str, int] = {}
    for r in results.values():
        counts[r["label"]] = counts.get(r["label"], 0) + 1
    for label, count in sorted(counts.items(), key=lambda x: -x[1]):
        print(f"{count:4}  {label}")
    print(f"{len(results)} questions -> {args.dir / 'documents.json'}")


# ---------------------------------------------------------------- report


def citation_lines(citations: list[dict]) -> str:
    lines = []
    for i, c in enumerate(citations or [], 1):
        if c.get("url") and not c.get("filepath"):
            lines.append(f"[doc{i}] {c.get('title') or ''} {c['url']}".strip())
            continue
        where = []
        if c.get("page"):
            where.append(f"หน้า {c['page']}")
        if c.get("sheet"):
            where.append(f"sheet {c['sheet']} {c.get('cell') or ''}".strip())
        lines.append(f"[doc{i}] {c.get('title')}" + (f" ({', '.join(where)})" if where else ""))
    return "\n".join(lines)


def cmd_report(args, config) -> None:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.datavalidation import DataValidation

    data = read_json(args.dir / "questions.json", {})
    answers = read_json(args.dir / "answers.json", {})
    grades = read_json(args.dir / "grades.json", {})
    documents = read_json(args.dir / "documents.json", {})
    checked = documents.get("questions", {})
    rows = [q for q in data.get("questions", []) if key(q["sheet"], q["row"]) in answers]
    if not rows:
        raise SystemExit("No answers to report; run ask first")
    sheets = list(dict.fromkeys(q["sheet"] for q in rows))
    tested = [datetime.fromisoformat(answers[key(q["sheet"], q["row"])]["tested_at"]) for q in rows]
    output = Path(args.output) if args.output else args.dir / f"Q&A test result {min(tested):%Y-%m-%d}.xlsx"

    font = "Tahoma"
    side = Side(style="thin", color="BFBFBF")
    border = Border(left=side, right=side, top=side, bottom=side)
    head_fill, head_font = PatternFill("solid", fgColor="1F4E78"), Font(name=font, size=10, bold=True, color="FFFFFF")
    body_font = Font(name=font, size=10)
    verdict_fill = {
        "Passed": PatternFill("solid", fgColor="E2EFDA"),
        "Partial": PatternFill("solid", fgColor="FFF2CC"),
        "Not Pass": PatternFill("solid", fgColor="FCE4D6"),
        "Need Discussion": PatternFill("solid", fgColor="DDEBF7"),
    }

    def header(sheet, row, names_widths, height):
        for col, (name, width) in enumerate(names_widths, 1):
            cell = sheet.cell(row=row, column=col, value=name)
            cell.font, cell.fill, cell.border = head_font, head_fill, border
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            if width:
                sheet.column_dimensions[get_column_letter(col)].width = width
        sheet.row_dimensions[row].height = height

    def body(cell, value):
        cell.value = value if value != "" else None
        cell.font, cell.border = body_font, border
        cell.alignment = Alignment(vertical="top", wrap_text=True)

    workbook = Workbook()
    summary = workbook.active
    summary.title = "สรุป"
    detail = workbook.create_sheet("ผลรายข้อ")

    columns = [
        ("Sheet", 22), ("แถว", 6), ("NO", 6), ("Scope", 10), ("หัวข้อ", 26), ("คำถาม", 40), ("คำตอบ", 50),
        ("ชื่อเอกสาร", 28), ("Page", 10), ("AI Answer", 70), ("AI Citation", 40), ("ผลประเมิน", 14),
        ("ประเภท Partial", 16), ("คะแนน (0-2)", 9), ("แหล่งอ้างอิง", 13), ("Issue Category (If Open)", 18), ("เหตุผล", 50),
        ("ตรวจเอกสาร", 24), ("ไฟล์ในระบบ", 60),
        ("ถามต่อจากแถว", 9), ("เวลาตอบ (วินาที)", 10), ("Intent / Skills", 18), ("Test date", 17),
    ]
    letter = {name: get_column_letter(i) for i, (name, _) in enumerate(columns, 1)}
    header(detail, 1, columns, 32)
    last = 1
    for q in rows:
        k = key(q["sheet"], q["row"])
        a, g, d = answers[k], grades.get(k, {}), checked.get(k)
        f = final_grade(g)
        agent = a.get("agent") or {}
        last += 1
        values = {
            "Sheet": q["sheet"], "แถว": q["row"], "NO": q["no"], "Scope": q["scope"], "หัวข้อ": q["topic"],
            "คำถาม": q["question"], "คำตอบ": q["expected"], "ชื่อเอกสาร": q["doc"], "Page": q["page"],
            "AI Answer": (a.get("answer") or a.get("error") or "")[:32000],
            "AI Citation": citation_lines(a.get("citations")),
            "ผลประเมิน": f["verdict"], "ประเภท Partial": PARTIAL_KINDS.get(f["partial_kind"]),
            "คะแนน (0-2)": g.get("correctness"),
            "แหล่งอ้างอิง": SOURCE_TH.get(g.get("source"), g.get("source")),
            "Issue Category (If Open)": f["issue"], "เหตุผล": g.get("reason"),
            "ตรวจเอกสาร": d["label"] if d else None,
            "ไฟล์ในระบบ": "\n\n".join(qa_docs.item_lines(i) for i in d["items"]) if d else None,
            "ถามต่อจากแถว": a.get("history_from_row"), "เวลาตอบ (วินาที)": a.get("seconds"),
            "Intent / Skills": f"{agent.get('intent', '')} / {', '.join(agent.get('skills') or [])}".strip(" /"),
            "Test date": datetime.fromisoformat(a["tested_at"]) if a.get("tested_at") else None,
        }
        for col, (name, _) in enumerate(columns, 1):
            body(detail.cell(row=last, column=col), values[name])
        detail[f"{letter['Test date']}{last}"].number_format = "yyyy-mm-dd hh:mm"
        if f["verdict"] in verdict_fill:
            detail[f"{letter['ผลประเมิน']}{last}"].fill = verdict_fill[f["verdict"]]
    detail.freeze_panes = "G2"
    detail.auto_filter.ref = f"A1:{get_column_letter(len(columns))}{last}"
    lists = ((f'"{",".join(VERDICTS)}"', "ผลประเมิน"), (f'"{",".join(ISSUES)}"', "Issue Category (If Open)"))
    for formula, column in lists:
        validation = DataValidation(type="list", formula1=formula, allow_blank=True)
        detail.add_data_validation(validation)
        validation.add(f"{letter[column]}2:{letter[column]}{last}")

    def span(name):
        return f"'ผลรายข้อ'!${letter[name]}$2:${letter[name]}${last}"

    summary["A1"] = f"ผลทดสอบถามตอบ ชุด {data.get('prefix', '')}".strip()
    summary["A1"].font = Font(name=font, size=14, bold=True)
    summary["A2"] = (
        f"ทดสอบวันที่ {min(tested):%d/%m/%Y} จากไฟล์ {data.get('source', '')} เฉพาะ sheet ที่ขึ้นต้นด้วย "
        f"{data.get('prefix', '')} ({len(rows)} คำถาม ไม่รวมแถว Example และแถวที่ไม่มีคำถาม)"
    )
    summary["A2"].font = body_font
    heads = [
        ("Sheet", 24), ("Scope", 10), ("จำนวนคำถาม", 11), ("Passed", 9), ("Partial", 9),
        *[(f"Partial: {label}", 13) for label in PARTIAL_KINDS.values()], ("Not Pass", 9),
        ("Need Discussion", 12), ("% Passed", 10), ("% Passed ไม่นับ Need Discussion", 14),
        ("อ้างอิงเอกสารตรง", 12), ("เวลาตอบเฉลี่ย (วินาที)", 13),
    ]
    col_of = {name: i for i, (name, _) in enumerate(heads, 1)}
    verdict_col = {v: col_of[v] for v in VERDICTS}
    top = 4
    header(summary, top, heads, 45)
    scope_of = {q["sheet"]: q["scope"] for q in rows}
    row = top
    for sheet in sheets:
        row += 1
        summary.cell(row=row, column=1, value=sheet)
        summary.cell(row=row, column=2, value=scope_of[sheet])
        summary.cell(row=row, column=3, value=f"=COUNTIFS({span('Sheet')},$A{row})")
        for verdict, col in verdict_col.items():
            summary.cell(row=row, column=col, value=f'=COUNTIFS({span("Sheet")},$A{row},{span("ผลประเมิน")},"{verdict}")')
        for label in PARTIAL_KINDS.values():
            summary.cell(
                row=row, column=col_of[f"Partial: {label}"],
                value=f'=COUNTIFS({span("Sheet")},$A{row},{span("ประเภท Partial")},"{label}")',
            )
        summary.cell(row=row, column=col_of["อ้างอิงเอกสารตรง"],
                     value=f'=COUNTIFS({span("Sheet")},$A{row},{span("แหล่งอ้างอิง")},"ตรง")')
        summary.cell(
            row=row, column=col_of["เวลาตอบเฉลี่ย (วินาที)"],
            value=f"=IFERROR(AVERAGEIFS({span('เวลาตอบ (วินาที)')},{span('Sheet')},$A{row}),0)",
        )
    first, end = top + 1, row
    row += 1
    summary.cell(row=row, column=1, value="รวม")
    time_col, pct_col, pct_nd_col = col_of["เวลาตอบเฉลี่ย (วินาที)"], col_of["% Passed"], col_of["% Passed ไม่นับ Need Discussion"]
    for col in range(3, len(heads) + 1):
        if col not in (pct_col, pct_nd_col, time_col):
            column = get_column_letter(col)
            summary.cell(row=row, column=col, value=f"=SUM({column}{first}:{column}{end})")
    summary.cell(row=row, column=time_col, value=f"=IFERROR(AVERAGE({span('เวลาตอบ (วินาที)')}),0)")
    total = row
    passed_l, discuss_l = get_column_letter(verdict_col["Passed"]), get_column_letter(verdict_col["Need Discussion"])
    for r in range(first, total + 1):
        summary.cell(row=r, column=pct_col, value=f"=IF(C{r}=0,0,{passed_l}{r}/C{r})").number_format = "0%"
        summary.cell(
            row=r, column=pct_nd_col, value=f"=IF(C{r}-{discuss_l}{r}=0,0,{passed_l}{r}/(C{r}-{discuss_l}{r}))"
        ).number_format = "0%"
        summary.cell(row=r, column=time_col).number_format = "0.0"
        for col in range(1, len(heads) + 1):
            cell = summary.cell(row=r, column=col)
            cell.font = Font(name=font, size=10, bold=r == total)
            cell.border = border
            cell.alignment = Alignment(vertical="center", horizontal="left" if col <= 2 else "center")
    row = total

    if checked:
        # What the document check found, by verdict: shows which failures come from files the system lacks
        row += 2
        summary.cell(row=row, column=1, value="ผลตรวจเอกสารอ้างอิง แยกตามผลประเมิน").font = Font(name=font, size=11, bold=True)
        row += 1
        header(summary, row, [("ผลตรวจเอกสาร", None), ("", None), ("จำนวนคำถาม", None), *[(v, None) for v in VERDICTS]], 30)
        summary.merge_cells(start_row=row, start_column=1, end_row=row, end_column=2)
        for code, label in qa_docs.SUMMARY.items():
            if not any(d["code"] == code for d in checked.values()):
                continue
            row += 1
            summary.cell(row=row, column=1, value=label)
            summary.cell(row=row, column=3, value=f"=COUNTIFS({span('ตรวจเอกสาร')},$A{row})")
            for col, verdict in enumerate(VERDICTS, 4):
                summary.cell(
                    row=row, column=col,
                    value=f'=COUNTIFS({span("ตรวจเอกสาร")},$A{row},{span("ผลประเมิน")},"{verdict}")',
                )
            for col in range(1, 8):
                cell = summary.cell(row=row, column=col)
                cell.font, cell.border = body_font, border
                cell.alignment = Alignment(vertical="center", horizontal="left" if col <= 2 else "center")
            summary.merge_cells(start_row=row, start_column=1, end_row=row, end_column=2)

        # One row per document named in the Q&A workbook, with the files it was matched to
        doc_sheet = workbook.create_sheet("เอกสาร")
        doc_columns = [
            ("Sheet", 22), ("Scope", 10), ("เอกสารตามไฟล์ Q&A", 40), ("แถว", 16), ("จำนวนคำถาม", 9), ("Passed", 8),
            ("Partial / Not Pass", 10), ("ผลตรวจ", 28), ("วิธีจับคู่", 16), ("ไฟล์ในระบบ (path ใน index)", 70),
            ("Scope ที่เห็นไฟล์", 16), ("ข้อที่ AI อ้างอิงไฟล์นี้", 12),
        ]
        header(doc_sheet, 1, doc_columns, 32)
        grouped: dict = {}
        for q in rows:
            k = key(q["sheet"], q["row"])
            for item in (checked.get(k) or {}).get("items", []):
                if item["kind"] == "none":
                    continue
                group = grouped.setdefault(
                    (q["sheet"], item["kind"], qa_docs.norm(item["text"]) or item["text"]),
                    {"sheet": q["sheet"], "scope": q["scope"], "item": item, "rows": [], "passed": 0, "failed": 0,
                     "cited": 0},
                )
                verdict = final_grade(grades.get(k, {}))["verdict"]
                group["rows"].append(q["row"])
                group["passed"] += verdict == "Passed"
                group["failed"] += verdict in ("Partial", "Not Pass")
                group["cited"] += bool(item.get("cited"))
        r = 1
        for group in grouped.values():
            item, files, r = group["item"], group["item"].get("files") or [], r + 1
            values = [
                group["sheet"], group["scope"], item["text"], ", ".join(map(str, group["rows"])), len(group["rows"]),
                group["passed"], group["failed"], item["label"], qa_docs.HOW.get(item.get("how"), "") if files else "",
                "\n".join(f["index_path"] or f"{f['path']} (ไม่อยู่ใน index)" for f in files),
                "\n".join(", ".join(f["scopes"]) or "-" for f in files),
                group["cited"] if item["kind"] == "file" else None,
            ]
            for col, value in enumerate(values, 1):
                body(doc_sheet.cell(row=r, column=col), value)
        doc_sheet.freeze_panes = "D2"
        doc_sheet.auto_filter.ref = f"A1:{get_column_letter(len(doc_columns))}{r}"

    graders = sorted({g.get("grader") for g in grades.values() if g.get("grader")})
    aliases = [f"ถือว่าไฟล์ {', '.join(a['files'])} คือ {a['name']}" for a in config["document_aliases"]]
    notes = [
        ("เกณฑ์ผลประเมิน", True),
        ("Passed: ข้อสรุปและข้อเท็จจริงสำคัญครบตามคำตอบในไฟล์ Q&A (ตัวเลข หน่วย หน่วยงาน T-Code กำหนดเวลา) ถ้อยคำต่างกันได้ "
         "และอ้างอิงเอกสารตามไฟล์ Q&A (ตรง หรือตรงบางส่วน เช่น คนละหน้า หรืออ้างเอกสารหนึ่งในหลายฉบับ) หรือไฟล์ Q&A ไม่ได้ระบุเอกสาร", False),
        ("ข้อเท็จจริงสำคัญนับเฉพาะสิ่งที่คำถามถาม รายละเอียดอื่นในคำตอบอ้างอิงที่คำถามไม่ได้ถาม เช่น วัตถุประสงค์ของหน่วยงาน หรือวันที่ของข้อมูล ไม่นำมาหักคะแนน", False),
        ("Partial แยกเป็น 2 แบบในคอลัมน์ ประเภท Partial: ตอบถูก citation ผิด คือเนื้อหาครบแต่ไม่ได้อ้างเอกสารตามไฟล์ Q&A "
         "(Wrong Source) และ citation ถูก ตอบไม่ตรง คืออ้างเอกสารตามไฟล์ Q&A แต่ขาดข้อเท็จจริงสำคัญหรือตอบผิด "
         "ดูว่าเป็นแบบไหนจาก Issue Category และคะแนน หากต้องเลือกสถานะตาม template ให้นับ Partial เป็น Not Pass ตาม Issue Category", False),
        ("Not Pass: ตอบไม่ถูกและอ้างเอกสารไม่ตรงกับไฟล์ Q&A ด้วย ตอบไม่ถูกคือขาดข้อเท็จจริงสำคัญ ข้อสรุปหรือตัวเลขผิด "
         "ตอบว่าไม่พบข้อมูลทั้งที่มีคำตอบอ้างอิง หรือตอบไม่ตรงคำถาม", False),
        ("Need Discussion: คำตอบอ้างอิงว่าง เป็นแบบฟอร์ม (เช่น ปี xxxx) หรือต้องใช้ข้อมูลที่ยังไม่มีในระบบ ผู้ใช้ต้องยืนยันคำตอบที่คาดหวัง", False),
        ("คะแนน 0-2: 2 ถูกครบ, 1 ถูกบางส่วน, 0 ผิดหรือไม่มีคำตอบ", False),
        (" ".join(["แหล่งอ้างอิง: เทียบเอกสารที่ระบบอ้างอิงกับคอลัมน์ ชื่อเอกสาร และ Page ในไฟล์ Q&A", *aliases]), False),
        ("", False),
        ("วิธีทดสอบ", True),
        ("ถามผ่าน API /conversation ในฐานะผู้ใช้ที่มีสิทธิ์เฉพาะ scope ของ sheet นั้น ระบบจึงค้นได้เฉพาะเอกสารของ scope นั้น", False),
        ("คำถามที่อ้างถึงคำตอบก่อนหน้า (คอลัมน์ ถามต่อจากแถว) ถามต่อในบทสนทนาเดียวกัน คำถามอื่นถามแยกทีละข้อ", False),
        (
            f"ผลประเมินให้คะแนนอัตโนมัติด้วยโมเดล {', '.join(graders) or '-'} เทียบกับคำตอบในไฟล์ Q&A "
            "ควรให้ผู้ใช้ตรวจทานก่อนบันทึกเป็น User Test Status",
            False,
        ),
        ("คอลัมน์ Sheet และ แถว ในแผ่น ผลรายข้อ ตรงกับแถวในไฟล์ต้นฉบับ ใช้คัดลอก AI Answer และ AI Citation กลับไปที่ template ได้", False),
    ]
    if checked:
        source = (
            f"และในโฟลเดอร์ต้นทาง ({documents.get('source_files', 0)} ไฟล์)" if documents.get("source_folder")
            else "(ไม่ได้ตรวจโฟลเดอร์ต้นทาง)"
        )
        notes += [
            ("", False),
            ("วิธีตรวจเอกสาร", True),
            (
                "อ่านชื่อเอกสารจากคอลัมน์ ชื่อเอกสาร, Link เอกสาร และลิงก์ในคอลัมน์ แหล่งข้อมูล แล้วหาไฟล์ชื่อเดียวกันใน index "
                f"{documents.get('index', '')} ({documents.get('index_files', 0)} ไฟล์) {source} "
                f"เมื่อ {documents.get('checked_at', '')[:16].replace('T', ' ')}",
                False,
            ),
            ("เทียบชื่อโดยไม่สนตัวพิมพ์ ช่องว่าง เครื่องหมาย นามสกุลไฟล์ และคำว่า - Copy ชื่อที่สะกดต่างกันเล็กน้อยถือว่าตรงกัน "
             "มาตรฐานเช่น TFRS 16 จับคู่กับไฟล์ที่ชื่อ TFRS16", False),
            ("ลิงก์ SharePoint แบบแชร์ (เช่น /:b:/p/...) ไม่มีชื่อไฟล์ในลิงก์ จึงใช้ชื่อในคอลัมน์ ชื่อเอกสาร แทน "
             "ถ้าไม่มีชื่อเลยต้องเปิดลิงก์ดูเอง", False),
            ("ถ้าชื่อในไฟล์ Q&A หาไฟล์ไม่พบ แต่ข้อที่ Passed และอ้างอิงเอกสารตรงอ้างอิงไฟล์ใดไว้ จะถือว่าไฟล์นั้นคือเอกสารที่ระบุ "
             "(วิธีจับคู่: ไฟล์ที่ข้อซึ่งผ่านอ้างอิง)", False),
            ("แผ่น เอกสาร รวมเอกสารที่แต่ละ sheet อ้างถึง พร้อม path ของไฟล์ใน index ใช้ดูว่าเอกสารของข้อที่ไม่ผ่านมีอยู่ในระบบหรือไม่", False),
        ]
    row += 2
    for text, bold in notes:
        cell = summary.cell(row=row, column=1, value=text or None)
        cell.font = Font(name=font, size=10, bold=bold)
        row += 1
    summary.freeze_panes = f"A{top + 1}"

    workbook.calculation.fullCalcOnLoad = True  # openpyxl stores no results; Excel computes them on open
    workbook.properties.creator = "Metro Systems"
    workbook.properties.lastModifiedBy = "Metro Systems"
    workbook.properties.title = summary["A1"].value
    workbook.save(output)
    print(f"{len(rows)} questions, {len(grades)} graded, {len(checked)} documents checked -> {output}")


# ---------------------------------------------------------------- main


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--out", type=Path, default=ROOT / "qa_results", help="folder of the test runs")
    parser.add_argument("--run", default="default", help="test run: a folder in --out")
    parser.add_argument("--config", type=Path, default=HERE / "config.json")
    steps = parser.add_subparsers(dest="step", required=True)

    serve = steps.add_parser("serve", help="web page that runs the steps and shows the results")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=50610)

    extract = steps.add_parser("extract", help="read the questions of a Q&A workbook")
    extract.add_argument("workbook", nargs="?", help="xlsx path (config.json workbook by default)")
    extract.add_argument("--prefix", help="sheet name prefix (config.json sheet_prefix by default)")

    ask = steps.add_parser("ask", help="ask the questions through /conversation")
    ask.add_argument("--only", action="append", help="a sheet name, part of one, or sheet|row; may be repeated")
    ask.add_argument("--verdict", help="only questions graded with these verdicts, comma separated")
    ask.add_argument("--again", action="store_true", help="ask the chosen questions again even if answered")
    ask.add_argument("--limit", type=int, help="ask at most this many questions")
    ask.add_argument("--concurrency", type=int, default=4)
    ask.add_argument("--timeout", type=int, default=420, help="seconds per question")
    ask.add_argument("--entra", action="store_true", help="ignore AZURE_OPENAI_API_KEY and use Entra ID")

    grade = steps.add_parser("grade", help="grade the answers against the reference answers")
    grade.add_argument("--deployment", help="grader deployment (MAIN_DEPLOYMENT by default)")
    grade.add_argument("--reasoning-effort", default="medium")
    grade.add_argument("--concurrency", type=int, default=4)
    grade.add_argument("--again", action="store_true", help="grade every answer again")

    docs = steps.add_parser("docs", help="look up the documents each question names in the index and source folder")
    docs.add_argument("--source", help="source folder (config.json source_folder by default)")

    report = steps.add_parser("report", help="write the result workbook")
    report.add_argument("--output", help="xlsx path (in the run folder by default)")

    args = parser.parse_args(argv)
    args.out = args.out.resolve()
    config = load_config(args.config)
    if args.step == "serve":
        import qa_server

        qa_server.serve(args.out, args.config.resolve(), args.host, args.port)
        return
    args.dir = run_dir(args.out, args.run)
    args.dir.mkdir(parents=True, exist_ok=True)
    steps_by_name = {"extract": cmd_extract, "ask": cmd_ask, "grade": cmd_grade, "docs": cmd_docs, "report": cmd_report}
    steps_by_name[args.step](args, config)


if __name__ == "__main__":
    main()
