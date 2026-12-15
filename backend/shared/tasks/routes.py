"""Scheduled task API (งานตั้งเวลา). Every route works on the signed-in user's own tasks only."""

from __future__ import annotations

import hmac
from datetime import UTC, datetime, timedelta
from typing import Literal

from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator
from quart import Blueprint, jsonify, request

from backend.shared.acl import AccessDenied
from backend.shared.export import ExportDocument, ExportSection, build
from backend.shared.routes import (
    DEV_DEPARTMENT_HEADER,
    DEV_SCOPE_HEADER,
    BadRequest,
    current_user,
    dev_access_switch,
    dev_header,
    file_response,
    services,
)
from backend.shared.tasks.runner import FAILURES, Scheduler, TaskRunner, add_audit, new_id, parse
from backend.shared.tasks.schedule import BANGKOK, Schedule, describe, thai_date
from backend.shared.tasks.store import public

bp = Blueprint("tasks", __name__)

RUN_SUMMARY_FIELDS = ("answer", "citations", "question", "detail")
FIELD_MESSAGES = {
    "name": "กรุณาระบุชื่องาน (ไม่เกิน 100 ตัวอักษร)",
    "instruction": "กรอกคำสั่งงานอย่างน้อย 10 ตัวอักษร (ไม่เกิน 4,000 ตัวอักษร)",
    "documents": "เลือกเอกสารอย่างน้อย 1 รายการ เมื่อขอบเขตเป็นเอกสารที่เลือก",
    "schedule": "รอบเวลาไม่ถูกต้อง",
    "output": "รูปแบบผลลัพธ์ต้องเป็นข้อความในแชต Word Excel หรือ PowerPoint",
}


class TasksUnavailable(Exception):
    pass


class TaskNotFound(Exception):
    pass


class TaskInput(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    instruction: str = Field(min_length=10, max_length=4000)
    schedule: Schedule = Field(default_factory=Schedule)
    document_scope: Literal["all", "changed", "selected"] = "changed"
    documents: list[str] = Field(default_factory=list, max_length=50)  # index filepaths for "selected"
    # Every run's answer goes to the chat; word, excel or powerpoint is also the format of the task's
    # report (GET /tasks/<id>/export), and a chat task's report is Word
    output: Literal["chat", "word", "excel", "powerpoint"] = "chat"
    notify: bool = True

    @field_validator("name", "instruction", mode="before")
    @classmethod
    def _strip(cls, value):
        return value.strip() if isinstance(value, str) else value

    @model_validator(mode="after")
    def _documents(self) -> TaskInput:
        self.documents = [d.strip() for d in self.documents if d and d.strip()]
        if self.document_scope == "selected" and not self.documents:
            raise ValueError("documents: at least one document is needed")
        if self.document_scope != "selected":
            self.documents = []
        return self


def validated(data: dict) -> TaskInput:
    try:
        return TaskInput(**data)
    except ValidationError as exc:
        errors = []
        for e in exc.errors():
            field = str(e["loc"][0]) if e["loc"] else ("documents" if "documents" in e["msg"] else "")
            errors.append({"field": field, "message": FIELD_MESSAGES.get(field, e["msg"]), "detail": e["msg"]})
        raise TaskInputError(errors) from exc


class TaskInputError(Exception):
    def __init__(self, errors: list[dict]):
        super().__init__(f"{len(errors)} error(s)")
        self.errors = errors


@bp.app_errorhandler(TaskInputError)
async def handle_task_input(exc: TaskInputError):
    return jsonify({"error": f"ข้อมูลไม่ถูกต้อง {len(exc.errors)} รายการ", "errors": exc.errors}), 400


@bp.app_errorhandler(TasksUnavailable)
async def handle_tasks_unavailable(exc):
    return jsonify({"error": str(exc)}), 404


@bp.app_errorhandler(TaskNotFound)
async def handle_task_not_found(exc):
    return jsonify({"error": "ไม่พบงานตั้งเวลานี้"}), 404


def runner() -> TaskRunner:
    tasks = services().tasks
    if tasks is None:
        raise TasksUnavailable("Scheduled tasks need the chat history (Cosmos DB), which is not configured")
    return tasks


async def body() -> dict:
    data = await request.get_json(silent=True)
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise BadRequest("The request body must be a JSON object")
    return data


async def own_task(user_id: str, task_id: str) -> dict:
    task = await runner().store.get_task(user_id, task_id)
    if task is None:
        raise TaskNotFound(task_id)
    return task


def with_start_date(values: TaskInput) -> dict:
    schedule = values.schedule
    if schedule.frequency == "every_n_days" and schedule.start_date is None:
        schedule = schedule.model_copy(update={"start_date": datetime.now(BANGKOK).date()})
    return schedule.model_dump(mode="json")


REPORT_FORMATS = {"excel": "xlsx", "powerpoint": "pptx"}
EXPORT_FORMATS = ("docx", "xlsx", "pptx")


def report_format(task: dict) -> str:
    """The task's report format: Excel or PowerPoint when chosen, otherwise Word (also for "chat")."""
    return REPORT_FORMATS.get(task.get("output"), "docx")


def task_view(task: dict, holidays=frozenset(), detail: bool = False) -> dict:
    view = public(task)
    view.pop("owner", None)
    if not detail:
        view.pop("audit", None)
    view["output"] = task.get("output") or "chat"
    view["export"] = {"format": report_format(task), "url": f"/tasks/{task['id']}/export"}
    schedule = Schedule(**task["schedule"])
    view["schedule_text"] = describe(schedule)
    view["next_run_text"] = thai_date(parse(task["next_run_at"]), True) if task.get("next_run_at") else "ไม่มีรอบถัดไป"
    return view


def run_view(task_id: str, run: dict, detail: bool = False) -> dict:
    view = public(run)
    if not detail:
        for name in RUN_SUMMARY_FIELDS:
            view.pop(name, None)
    view["started_text"] = thai_date(parse(run["started_at"]), True)
    if run.get("status") == "succeeded":
        base = f"/tasks/{task_id}/runs/{run['id']}/export"
        view["downloads"] = {fmt: f"{base}?format={fmt}" for fmt in EXPORT_FORMATS}
    return view


@bp.get("/tasks")
async def list_tasks():
    user = await current_user()
    tasks = await runner().store.list_tasks(user.user_id)
    return jsonify({"tasks": [task_view(t) for t in tasks]})


@bp.post("/tasks/schedule-preview")
async def schedule_preview():
    """The next run times of a schedule, for the form's side panel. Saves nothing."""
    await current_user()
    data = await body()
    count = min(max(int(data.get("count", 5)), 1), 20)
    try:
        schedule = Schedule(**(data.get("schedule") or {}))
    except ValidationError as exc:
        raise TaskInputError([{"field": "schedule", "message": FIELD_MESSAGES["schedule"], "detail": exc.errors()[0]["msg"]}]) from exc
    if schedule.frequency == "every_n_days" and schedule.start_date is None:
        schedule = schedule.model_copy(update={"start_date": datetime.now(BANGKOK).date()})
    runs = schedule.next_runs(datetime.now(UTC), count, runner().holidays)
    return jsonify(
        {
            "schedule_text": describe(schedule),
            "timezone": "Asia/Bangkok",
            "next_runs": [{"at": r.isoformat(), "text": thai_date(r, True)} for r in runs],
        }
    )


@bp.post("/tasks")
async def create_task():
    user = await current_user()
    if not user.visible_scopes:
        raise AccessDenied(f"No scope in {user.uc_code}")
    tasks = runner()
    values = validated(await body())
    if await tasks.store.count_tasks(user.user_id) >= tasks.settings.task_max_per_user:
        return jsonify({"error": f"สร้างงานตั้งเวลาได้ไม่เกิน {tasks.settings.task_max_per_user} งานต่อคน"}), 409
    owner = {"email": user.email, "display_name": user.display_name}
    if dev_access_switch(tasks.settings):  # the test page acts as another department or scope
        owner.update(dev_department_code=dev_header(DEV_DEPARTMENT_HEADER), dev_scope=dev_header(DEV_SCOPE_HEADER))
    task = {
        "id": new_id("TSK"),
        "userId": user.user_id,
        **values.model_dump(mode="json"),
        "schedule": with_start_date(values),
        "status": "active",
        "owner": owner,
        "last_run": None,
        "chat_conversation_id": None,
    }
    task["next_run_at"] = tasks.next_run_at(task)
    add_audit(task, user.display_name or user.email or user.user_id, "สร้างงาน")
    saved = await tasks.store.create_task(task)
    return jsonify(task_view(saved, detail=True)), 201


def upcoming_runs(task: dict, holidays: frozenset, count: int = 3) -> list[dict]:
    """The next `count` runs from next_run_at, so a skipped run is left out. Empty when paused."""
    if task.get("status") != "active" or not task.get("next_run_at"):
        return []
    first = parse(task["next_run_at"])
    runs = [first, *Schedule(**task["schedule"]).next_runs(first, count - 1, holidays)]
    return [{"at": r.isoformat(), "text": thai_date(r, True)} for r in runs]


@bp.get("/tasks/<task_id>")
async def get_task(task_id: str):
    user = await current_user()
    task = await own_task(user.user_id, task_id)
    tasks = runner()
    runs = await tasks.store.list_runs(user.user_id, task_id, limit=10)
    return jsonify(
        {
            **task_view(task, detail=True),
            "next_runs": upcoming_runs(task, tasks.holidays),
            "runs": [run_view(task_id, r) for r in runs],
        }
    )


@bp.put("/tasks/<task_id>")
async def update_task(task_id: str):
    """Changes the settings. Fields left out keep their current values."""
    user = await current_user()
    tasks = runner()
    task = await own_task(user.user_id, task_id)
    data = await body()
    current = {k: task.get(k) for k in TaskInput.model_fields}
    if isinstance(data.get("schedule"), dict):
        data["schedule"] = {**task["schedule"], **data["schedule"]}
    values = validated({**current, **{k: v for k, v in data.items() if k in TaskInput.model_fields}})
    task.update(values.model_dump(mode="json"))
    task["schedule"] = with_start_date(values)
    task["next_run_at"] = tasks.next_run_at(task)
    add_audit(task, user.display_name or user.email or user.user_id, "แก้ไขการตั้งค่า")
    return jsonify(task_view(await tasks.store.replace_task(task, check_etag=False), detail=True))


@bp.delete("/tasks/<task_id>")
async def delete_task(task_id: str):
    """Stops the task. The task and its results are removed for good after TASK_RETENTION_DAYS."""
    user = await current_user()
    tasks = runner()
    task = await own_task(user.user_id, task_id)
    task.update(status="deleted", next_run_at=None, deleted_at=datetime.now(UTC).isoformat())
    add_audit(task, user.display_name or user.email or user.user_id, "ลบงาน")
    await tasks.store.replace_task(task, check_etag=False)
    days = tasks.settings.task_retention_days
    return jsonify({"message": f"ลบงานแล้ว ผลที่ผ่านมาเก็บไว้ {days} วัน", "id": task_id})


async def set_status(task_id: str, status: str, action: str) -> dict:
    user = await current_user()
    tasks = runner()
    task = await own_task(user.user_id, task_id)
    task["status"] = status
    task["next_run_at"] = tasks.next_run_at(task)
    add_audit(task, user.display_name or user.email or user.user_id, action)
    return task_view(await tasks.store.replace_task(task, check_etag=False), detail=True)


@bp.post("/tasks/<task_id>/pause")
async def pause_task(task_id: str):
    return jsonify(await set_status(task_id, "paused", "พักงาน"))


@bp.post("/tasks/<task_id>/resume")
async def resume_task(task_id: str):
    return jsonify(await set_status(task_id, "active", "เปิดใช้งาน"))


@bp.post("/tasks/<task_id>/skip")
async def skip_next_run(task_id: str):
    """Skips the next run only; the one after it stays."""
    user = await current_user()
    tasks = runner()
    task = await own_task(user.user_id, task_id)
    if task.get("status") != "active" or not task.get("next_run_at"):
        return jsonify({"error": "เปิดใช้งานก่อนจึงข้ามรอบได้"}), 409
    skipped = task["next_run_at"]
    task["next_run_at"] = tasks.next_run_at(task, parse(skipped))
    add_audit(task, user.display_name or user.email or user.user_id, "ข้ามรอบ", thai_date(parse(skipped), True))
    return jsonify(task_view(await tasks.store.replace_task(task, check_etag=False), detail=True))


@bp.post("/tasks/<task_id>/run")
async def run_now(task_id: str):
    """Starts a run now, apart from the schedule. The answer arrives in the run and in the chat."""
    user = await current_user()
    tasks = runner()
    task = await own_task(user.user_id, task_id)
    latest = await tasks.store.list_runs(user.user_id, task_id, limit=1)
    timeout = timedelta(seconds=tasks.settings.task_run_timeout_seconds + 60)
    if latest and latest[0]["status"] == "running" and datetime.now(UTC) - parse(latest[0]["started_at"]) < timeout:
        return jsonify({"error": "งานนี้กำลังทำงานอยู่ รอให้รอบเดิมเสร็จก่อน", "run": run_view(task_id, latest[0])}), 409
    run = await tasks.start(task, "manual")
    return jsonify(run_view(task_id, run)), 202


@bp.get("/tasks/<task_id>/runs")
async def list_runs(task_id: str):
    user = await current_user()
    await own_task(user.user_id, task_id)
    limit = min(max(int(request.args.get("limit", 20)), 1), 100)
    runs = await runner().store.list_runs(user.user_id, task_id, limit=limit)
    return jsonify({"runs": [run_view(task_id, r) for r in runs]})


async def own_run(user_id: str, task_id: str, run_id: str) -> dict:
    run = await runner().store.get_run(user_id, task_id, run_id)
    if run is None:
        raise TaskNotFound(run_id)
    return run


@bp.get("/tasks/<task_id>/runs/<run_id>")
async def get_run(task_id: str, run_id: str):
    user = await current_user()
    return jsonify(run_view(task_id, await own_run(user.user_id, task_id, run_id), detail=True))


@bp.get("/tasks/<task_id>/export")
async def export_report(task_id: str):
    """Every successful run of the task, oldest first, as one report in the format chosen for the task
    (output "excel" gives Excel, "powerpoint" PowerPoint, otherwise Word). Each run is a section with its
    date, answer and sources."""
    user = await current_user()
    task = await own_task(user.user_id, task_id)
    runs = [r for r in await runner().store.list_runs(user.user_id, task_id, limit=None) if r.get("status") == "succeeded"]
    if not runs:
        return jsonify({"error": "งานนี้ยังไม่มีรอบที่ทำงานสำเร็จ จึงยังไม่มีรายงาน"}), 409
    runs.sort(key=lambda r: r["started_at"])
    sections = []
    for n, run in enumerate(runs, 1):
        details = []
        if run.get("period_start"):
            details.append(("ช่วงข้อมูล", f"{thai_date(parse(run['period_start']), True)} ถึง {thai_date(parse(run['period_end']), True)}"))
        manual = " (สั่งรันเอง)" if run.get("trigger") == "manual" else ""
        sections.append(
            ExportSection(
                heading=f"รอบ {n}: {thai_date(parse(run['started_at']), True)}{manual}",
                answer=run.get("answer", ""),
                details=details,
                citations=run.get("citations", []),
                short=f"รอบ {n}",
            )
        )
    now = datetime.now(UTC)
    first, last = thai_date(parse(runs[0]["started_at"]), True), thai_date(parse(runs[-1]["started_at"]), True)
    document = ExportDocument(
        title=task["name"],
        details=[
            ("คำสั่งงาน", task.get("instruction", "")),
            ("รอบเวลา", describe(Schedule(**task["schedule"]))),
            ("จำนวนรอบ", f"{len(runs)} รอบ ({first} ถึง {last})" if len(runs) > 1 else f"1 รอบ ({first})"),
            ("วันที่ส่งออก", thai_date(now, True)),
        ],
        sections=sections,
        section_label="รอบ",
        author=services().settings.export_author,
        created=now,
    )
    return file_response(build(document, report_format(task), f"{task['name']} รายงาน {now.astimezone(BANGKOK):%Y-%m-%d}"))


@bp.get("/tasks/<task_id>/runs/<run_id>/export")
async def export_run(task_id: str, run_id: str):
    """The answer of a run as a Word (format=docx), Excel (xlsx) or PowerPoint (pptx) file."""
    user = await current_user()
    fmt = request.args.get("format", "docx").lower()
    if fmt not in EXPORT_FORMATS:
        raise BadRequest("format must be docx, xlsx or pptx")
    run = await own_run(user.user_id, task_id, run_id)
    if run.get("status") != "succeeded":
        return jsonify({"error": "รอบนี้ยังไม่มีผลลัพธ์ให้ส่งออก"}), 409
    task = await runner().store.get_task(user.user_id, task_id)
    name = task["name"] if task else "งานตั้งเวลา"
    started = parse(run["started_at"])
    details = [("คำสั่งงาน", (task or {}).get("instruction") or run.get("question", "")), ("วันที่ทำงาน", thai_date(started, True))]
    if run.get("period_start"):
        details.append(("ช่วงข้อมูล", f"{thai_date(parse(run['period_start']), True)} ถึง {thai_date(parse(run['period_end']), True)}"))
    document = ExportDocument(
        title=name,
        answer=run.get("answer", ""),
        details=details,
        citations=run.get("citations", []),
        author=services().settings.export_author,
        created=datetime.now(UTC),
    )
    return file_response(build(document, fmt, f"{name} {started.astimezone(BANGKOK):%Y-%m-%d}"))


@bp.get("/tasks/notifications")
async def notifications():
    """Finished runs of the user's tasks that notify and are not yet marked read."""
    user = await current_user()
    store = runner().store
    runs = await store.unread_runs(user.user_id)
    names = {t["id"]: t["name"] for t in await store.list_tasks(user.user_id)}
    items = []
    for run in runs[:50]:
        ok = run["status"] == "succeeded"
        name = names.get(run["task_id"], "งานตั้งเวลา")
        items.append(
            {
                **run_view(run["task_id"], run),
                "task_name": name,
                "message": f"{name}: {'ทำงานสำเร็จ' if ok else run.get('error') or FAILURES['error']}",
            }
        )
    return jsonify({"notifications": items, "unread": len(runs)})


@bp.post("/tasks/notifications/read")
async def mark_read():
    """Body {"run_ids": [...]} marks those runs read; no run_ids marks every unread run."""
    user = await current_user()
    store = runner().store
    wanted = set((await body()).get("run_ids") or [])
    count = 0
    for run in await store.unread_runs(user.user_id):
        if not wanted or run["id"] in wanted:
            run["read"] = True
            await store.save_run(run)
            count += 1
    return jsonify({"marked": count})


@bp.post("/tasks/tick")
async def tick():
    """Starts every due task. For an external timer (header X-Scheduler-Key), since the app can sleep."""
    tasks = runner()
    key = tasks.settings.scheduler_tick_key
    if key is None or not key.get_secret_value():
        return jsonify({"error": "Not found"}), 404
    given = request.headers.get("X-Scheduler-Key", "")
    if not hmac.compare_digest(given.encode(), key.get_secret_value().encode()):
        return jsonify({"error": "Invalid scheduler key"}), 401
    started = await Scheduler(tasks).tick()
    return jsonify({"started": [{"task_id": r["task_id"], "run_id": r["id"]} for r in started]})

