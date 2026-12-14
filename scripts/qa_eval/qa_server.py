"""Web page for the Q&A test: start a run, ask, grade, check documents, write the report, see the results.

    .venv\\Scripts\\python scripts\\qa_eval\\qa_eval.py serve        then open http://127.0.0.1:50610

Listens on 127.0.0.1 by default: the page has no sign-in and shows answers quoted from internal
documents. Each step runs as `qa_eval.py <step>` in a child process, one job at a time; its output is
shown on the page and appended to log.txt in the run folder.

create_app(read_only=True, password=...) is the copy the backend serves at /qa for readers: no step
can run, and every page and API call needs the shared password first.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import os
import sys
import time
from datetime import datetime
from html import escape
from pathlib import Path

from quart import Quart, jsonify, redirect, request, send_file

import qa_eval

HERE = Path(__file__).resolve().parent
PAGE = HERE / "page.html"
STEPS = ("extract", "ask", "grade", "docs", "report")
ASK_MODES = {
    "new": [],  # questions without an answer
    "failed": ["--again", "--verdict", "Partial,Not Pass"],
    "all": ["--again"],
}
MAX_LOG = 5000
READ_ONLY = "หน้านี้เปิดให้อ่านผลอย่างเดียว"
SESSION_COOKIE = "qa_session"
SESSION_SECONDS = 12 * 3600
LOGIN_DELAY = 1.0  # seconds after a wrong password, to slow down guessing
LOGIN_PAGE = """<!doctype html>
<html lang="th"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>ผลทดสอบถามตอบจากไฟล์ Q&amp;A</title>
<style>
  body { font-family: "Segoe UI", Tahoma, sans-serif; background: #f6f7f9; color: #1f2328; margin: 0;
         display: flex; align-items: center; justify-content: center; min-height: 100vh; }
  form { background: #fff; border: 1px solid #d8dde3; border-radius: 10px; padding: 24px; width: 300px; }
  h1 { font-size: 17px; margin: 0 0 16px; }
  label { display: block; font-size: 13px; margin-bottom: 6px; }
  input { width: 100%; box-sizing: border-box; padding: 8px; border: 1px solid #d8dde3; border-radius: 6px; }
  button { margin-top: 14px; width: 100%; padding: 9px; border: 0; border-radius: 6px; background: #1f6feb;
           color: #fff; font-size: 14px; cursor: pointer; }
  .err { color: #cf222e; font-size: 13px; margin-top: 10px; min-height: 1em; }
</style></head>
<body><form method="post" action="login">
  <h1>ผลทดสอบถามตอบจากไฟล์ Q&amp;A</h1>
  <label for="password">รหัสผ่าน</label>
  <input type="password" id="password" name="password" autocomplete="current-password" autofocus required>
  <button type="submit">เข้าดูผล</button>
  <div class="err">{error}</div>
</form></body></html>
"""


def session_value(password: str, expires: int) -> str:
    """Cookie value: when it expires and an HMAC of that time keyed by the password."""
    key = hashlib.sha256(f"qa-dashboard:{password}".encode()).digest()
    return f"{expires}.{hmac.new(key, str(expires).encode(), hashlib.sha256).hexdigest()}"


def valid_session(password: str, value: str | None, now: float) -> bool:
    try:
        expires = int((value or "").split(".", 1)[0])
    except ValueError:
        return False
    return now < expires <= now + SESSION_SECONDS and hmac.compare_digest(session_value(password, expires), value)


def login_page(error: str = "") -> str:
    return LOGIN_PAGE.replace("{error}", escape(error))


class Job:
    def __init__(self, run: str, steps: list[tuple[str, list[str]]]):
        self.run = run
        self.steps = steps
        self.step: str | None = None
        self.status = "running"
        self.started = datetime.now().isoformat(timespec="seconds")
        self.ended: str | None = None
        self.log: list[str] = []
        self.first = 0  # number of lines dropped from the start of log
        self.process: asyncio.subprocess.Process | None = None
        self.stopped = False

    def add(self, line: str) -> None:
        self.log.append(line)
        if len(self.log) > MAX_LOG:
            drop = len(self.log) - MAX_LOG
            del self.log[:drop]
            self.first += drop

    def state(self, since: int = 0) -> dict:
        start = max(since - self.first, 0)
        return {
            "run": self.run,
            "steps": [s for s, _ in self.steps],
            "step": self.step,
            "status": self.status,
            "started": self.started,
            "ended": self.ended,
            "log": self.log[start:],
            "next": self.first + len(self.log),
        }


def run_summary(folder: Path) -> dict:
    data = qa_eval.read_json(folder / "questions.json", {})
    answers = qa_eval.read_json(folder / "answers.json", {})
    grades = qa_eval.read_json(folder / "grades.json", {})
    documents = qa_eval.read_json(folder / "documents.json", {})
    verdicts = {v: 0 for v in qa_eval.VERDICTS}
    for g in grades.values():
        verdict = qa_eval.final_grade(g)["verdict"]
        if verdict in verdicts:
            verdicts[verdict] += 1
    return {
        "name": folder.name,
        "source": data.get("source"),
        "prefix": data.get("prefix"),
        "extracted_at": data.get("extracted_at"),
        "questions": len(data.get("questions", [])),
        "answered": sum(1 for a in answers.values() if a.get("answer")),
        "graded": len(grades),
        "verdicts": verdicts,
        "documents_checked_at": documents.get("checked_at"),
        "reports": sorted(p.name for p in folder.glob("*.xlsx")),
    }


def run_detail(folder: Path) -> dict:
    data = qa_eval.read_json(folder / "questions.json", {})
    answers = qa_eval.read_json(folder / "answers.json", {})
    grades = qa_eval.read_json(folder / "grades.json", {})
    documents = qa_eval.read_json(folder / "documents.json", {})
    checked = documents.get("questions", {})
    rows = []
    for q in data.get("questions", []):
        k = qa_eval.key(q["sheet"], q["row"])
        a, g = answers.get(k) or {}, grades.get(k) or {}
        final = qa_eval.final_grade(g)
        rows.append({
            "key": k, "sheet": q["sheet"], "row": q["row"], "no": q["no"], "scope": q["scope"], "topic": q["topic"],
            "question": q["question"], "expected": q["expected"], "doc": q["doc"], "page": q["page"],
            "remark": q["remark"],
            "answer": a.get("answer"), "error": a.get("error"), "seconds": a.get("seconds"),
            "tested_at": a.get("tested_at"), "history_from_row": a.get("history_from_row"),
            "agent": a.get("agent"),
            "citations": [
                {f: c.get(f) for f in ("title", "filepath", "page", "sheet", "cell", "url")}
                for c in a.get("citations") or []
            ],
            "verdict": final["verdict"], "partial_kind": final["partial_kind"], "grader_verdict": g.get("verdict"),
            "correctness": g.get("correctness"), "source": g.get("source"),
            "issue": final["issue"], "reason": g.get("reason"),
            "graded_current": bool(g) and g.get("answer_tested_at") == a.get("tested_at"),
            "documents": checked.get(k),
        })
    sheets: dict[str, dict] = {}
    for r in rows:
        sheets.setdefault(r["sheet"], {"sheet": r["sheet"], "scope": r["scope"], "count": 0})["count"] += 1
    return {
        **run_summary(folder),
        "sheets": list(sheets.values()),
        "rows": rows,
        "documents": {k: v for k, v in documents.items() if k != "questions"},
        "document_labels": qa_docs_labels(),
        "partial_kinds": qa_eval.PARTIAL_KINDS,
    }


def qa_docs_labels() -> dict:
    # summary is a list: JSON objects lose their key order in jsonify, which sorts keys
    return {"summary": list(qa_eval.qa_docs.SUMMARY.items()), "how": qa_eval.qa_docs.HOW}


def create_app(out: Path, config_path: Path, read_only: bool = False, password: str | None = None) -> Quart:
    app = Quart(__name__)
    app.config["MAX_CONTENT_LENGTH"] = 64 * 1024 * 1024
    state: dict = {"job": None}

    def folder_of(run: str) -> Path:
        folder = qa_eval.run_dir(out, run)
        if not (folder / "questions.json").is_file():
            raise FileNotFoundError(run)
        return folder

    def error(message: str, status: int = 400):
        return jsonify({"error": message}), status

    def html(body: str, status: int = 200):
        return body, status, {"Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store"}

    if password:

        @app.before_request
        async def require_password():
            if request.path == "/login" or valid_session(password, request.cookies.get(SESSION_COOKIE), time.time()):
                return None
            if request.path.startswith("/api/"):
                return error("ต้องใส่รหัสผ่านก่อน", 401)
            return html(login_page())

        @app.get("/login")
        async def login_form():
            return html(login_page())

        @app.post("/login")
        async def login():
            form = await request.form
            if not hmac.compare_digest((form.get("password") or "").encode(), password.encode()):
                await asyncio.sleep(LOGIN_DELAY)
                return html(login_page("รหัสผ่านไม่ถูกต้อง"), 401)
            expires = int(time.time()) + SESSION_SECONDS
            https = request.scheme == "https" or request.headers.get("X-Forwarded-Proto", "").startswith("https")
            response = redirect("./")
            response.set_cookie(SESSION_COOKIE, session_value(password, expires), max_age=SESSION_SECONDS,
                                path=(request.root_path or "") + "/", httponly=True, secure=https, samesite="Lax")
            return response

    if read_only:

        @app.before_request
        async def block_changes():
            if request.method not in ("GET", "HEAD") and request.path != "/login":
                return error(READ_ONLY, 403)

    async def run_job(job: Job) -> None:
        log_file = out / job.run / "log.txt"
        env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"}
        with log_file.open("a", encoding="utf-8") as log:
            for step, options in job.steps:
                job.step = step
                command = [sys.executable, "-u", str(HERE / "qa_eval.py"), "--out", str(out), "--run", job.run,
                           "--config", str(config_path), step, *options]
                header = f"--- {datetime.now():%Y-%m-%d %H:%M:%S} {step} {' '.join(options)}".rstrip()
                job.add(header)
                log.write(header + "\n")
                try:
                    job.process = await asyncio.create_subprocess_exec(
                        *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                        cwd=str(qa_eval.ROOT), env=env, limit=1 << 20,
                    )
                    async for raw in job.process.stdout:
                        line = raw.decode("utf-8", "replace").rstrip()
                        job.add(line)
                        log.write(line + "\n")
                        log.flush()
                    code = await job.process.wait()
                except Exception as exc:  # noqa: BLE001  (shown on the page)
                    job.add(f"{type(exc).__name__}: {exc}")
                    code = -1
                if job.stopped:
                    job.status = "stopped"
                    break
                if code != 0:
                    job.add(f"{step} ended with exit code {code}")
                    job.status = "failed"
                    break
            else:
                job.status = "done"
        job.step, job.process = None, None
        job.ended = datetime.now().isoformat(timespec="seconds")

    def start(run: str, steps: list[tuple[str, list[str]]]):
        job = state["job"]
        if job and job.status == "running":
            return error(f"A job is running for {job.run}; wait for it or stop it", 409)
        job = state["job"] = Job(run, steps)
        app.add_background_task(run_job, job)
        return jsonify(job.state())

    @app.get("/")
    async def page():
        response = await send_file(PAGE, mimetype="text/html")
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/api/state")
    async def get_state():
        config = qa_eval.load_config(config_path)
        runs = []
        if out.is_dir():
            folders = [f for f in out.iterdir() if (f / "questions.json").is_file()]
            # A deployed copy loses the file times; run names start with the date
            folders.sort(key=(lambda f: f.name) if read_only else (lambda f: (f / "questions.json").stat().st_mtime),
                         reverse=True)
            runs = [run_summary(f) for f in folders]
        workbook = qa_eval.ROOT / config["workbook"] if config.get("workbook") and not read_only else None
        return jsonify({
            "runs": runs,
            "read_only": read_only,
            "job": state["job"].state(int(request.args.get("since", 0))) if state["job"] else None,
            "defaults": {
                "workbook": str(workbook.resolve()) if workbook else "",
                "prefix": config.get("sheet_prefix", "MVP"),
                "run": datetime.now().strftime("%Y-%m-%d %H.%M"),
            },
        })

    @app.get("/api/runs/<run>")
    async def get_run(run: str):
        try:
            return jsonify(run_detail(folder_of(run)))
        except (ValueError, FileNotFoundError):
            return error(f"No run {run}", 404)

    @app.post("/api/runs")
    async def new_run():
        form = await request.form
        files = await request.files
        run = (form.get("name") or "").strip()
        try:
            folder = qa_eval.run_dir(out, run)
        except ValueError:
            return error("ชื่อรอบใช้ตัวอักษร \\ / : * ? \" < > | ไม่ได้")
        if (folder / "questions.json").exists():
            return error(f"มีรอบชื่อ {run} อยู่แล้ว")
        upload = files.get("file")
        if upload and upload.filename:
            name = Path(upload.filename).name
            if not name.lower().endswith((".xlsx", ".xlsm")):
                return error("ไฟล์ Q&A ต้องเป็น .xlsx")
            folder.mkdir(parents=True, exist_ok=True)
            workbook = folder / name
            await upload.save(workbook)
        else:
            workbook = Path((form.get("workbook") or "").strip().strip('"'))
            if not workbook.is_file():
                return error(f"ไม่พบไฟล์ {workbook}")
            folder.mkdir(parents=True, exist_ok=True)
        options = [str(workbook)]
        if form.get("prefix"):
            options += ["--prefix", form["prefix"].strip()]
        return start(run, [("extract", options)])

    @app.post("/api/runs/<run>/jobs")
    async def new_job(run: str):
        try:
            folder_of(run)
        except (ValueError, FileNotFoundError):
            return error(f"No run {run}", 404)
        body = await request.get_json(force=True, silent=True) or {}
        names = [s for s in body.get("steps", []) if s in STEPS and s != "extract"]
        if not names:
            return error("No step to run")
        ask = list(ASK_MODES.get(body.get("mode"), []))
        for sheet in body.get("only") or []:
            ask += ["--only", str(sheet)]
        if body.get("entra", True):
            ask.append("--entra")
        steps = [(s, ask if s == "ask" else []) for s in names]
        return start(run, steps)

    @app.get("/api/job")
    async def get_job():
        job = state["job"]
        return jsonify(job.state(int(request.args.get("since", 0))) if job else None)

    @app.post("/api/job/stop")
    async def stop_job():
        job = state["job"]
        if not job or job.status != "running":
            return error("No job is running")
        job.stopped = True
        if job.process and job.process.returncode is None:
            job.process.terminate()
        return jsonify(job.state())

    @app.get("/api/runs/<run>/files/<name>")
    async def get_file(run: str, name: str):
        try:
            folder = folder_of(run)
        except (ValueError, FileNotFoundError):
            return error(f"No run {run}", 404)
        path = folder / Path(name).name
        if path.suffix.lower() != ".xlsx" or not path.is_file():
            return error(f"No file {name}", 404)
        return await send_file(path, as_attachment=True, attachment_filename=path.name)

    return app


def serve(out: Path, config_path: Path, host: str, port: int) -> None:
    out.mkdir(parents=True, exist_ok=True)
    print(f"Q&A test page: http://{host}:{port}  (runs in {out})", flush=True)
    create_app(out, config_path).run(host=host, port=port, use_reloader=False)
