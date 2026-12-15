"""Runs scheduled tasks: asks the task's instruction as its owner and posts the answer to the owner's chat.

A run uses the owner's access at the time it runs (department from PIS and the ACL configuration), so a
task never sees more than its owner could ask for in the chat. The answer is saved on the run (for the
task page and the Word and Excel exports) and added to one chat conversation per task, so it also shows in
the chat history like any other answer.

Scheduler.tick() starts every due task. The app calls it every SCHEDULER_INTERVAL_SECONDS while it is
running, and an external timer can call POST /tasks/tick as well.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import UTC, datetime, timedelta

from backend.shared.acl import AccessDenied, resolve_user_context
from backend.shared.models import UserContext
from backend.shared.tasks.schedule import Schedule, load_holidays, period_days, thai_date
from backend.shared.tasks.store import CosmosTaskStore, TaskConflict, now_iso

logger = logging.getLogger("axistant")

FAILURES = {
    "forbidden": "ไม่มีสิทธิ์ใช้ข้อมูลในระบบนี้ จึงทำงานรอบนี้ไม่ได้",
    "timeout": "ใช้เวลานานเกินกำหนด รอบนี้จึงหยุด",
    "interrupted": "ระบบเริ่มใหม่ระหว่างทำงาน รอบนี้จึงไม่เสร็จ",
    "error": "เกิดข้อผิดพลาดระหว่างทำงาน",
}


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10].upper()}"


def parse(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def changed_since(task: dict, now: datetime) -> datetime:
    """Start of the period a "changed" run covers: one schedule period (7 days for weekly), or back to the
    last successful run when that was longer ago (missed runs). A run started by hand soon after another
    one still covers a full period."""
    start = now - timedelta(days=period_days(Schedule(**task["schedule"])))
    last = parse(task.get("last_success_at"))
    return min(start, last) if last else start


def compose_question(task: dict, now: datetime, period_start: datetime | None) -> str:
    """The instruction plus the run date, which the chat pipeline does not know by itself. With document
    scope "changed", also the period of changed_since() (the index has no modified date to filter on,
    so the period is given to the assistant)."""
    lines = [task["instruction"].strip(), "", f"(รอบงานตั้งเวลา ณ วันที่ {thai_date(now)})"]
    if period_start:
        lines.append(f"(เฉพาะเรื่องที่เพิ่มหรือเปลี่ยนแปลงตั้งแต่ {thai_date(period_start, True)} ถึง {thai_date(now, True)})")
    if task.get("output") == "excel":
        lines.append("(ถ้าข้อมูลมีหลายรายการ ให้สรุปเป็นตาราง)")
    elif task.get("output") == "powerpoint":
        lines.append("(สรุปเป็นหัวข้อ ## หัวข้อละไม่เกิน 6 ประเด็นสั้น ๆ เพื่อทำเป็นสไลด์)")
    return "\n".join(lines)


class TaskRunner:
    def __init__(self, services, store: CosmosTaskStore):
        self.services = services
        self.store = store
        self.settings = services.settings
        self.holidays = load_holidays(self.settings.task_holidays_path)
        self._slots = asyncio.Semaphore(self.settings.task_max_concurrent_runs)
        self._running: set[asyncio.Task] = set()

    def next_run_at(self, task: dict, after: datetime | None = None) -> str | None:
        if task.get("status") != "active":
            return None
        at = Schedule(**task["schedule"]).next_run(after or datetime.now(UTC), self.holidays)
        return at.isoformat() if at else None

    async def owner_context(self, task: dict) -> UserContext:
        from backend.shared.routes import dev_access_switch  # routes imports the request machinery

        svc = self.services
        owner = task["owner"]
        switch = dev_access_switch(self.settings)
        department_code = owner.get("dev_department_code") if switch else None
        department_code = department_code or await svc.pis.department_code(owner.get("email", ""))
        user = await resolve_user_context(
            svc.acl_store,
            user_id=task["userId"],
            email=owner.get("email", ""),
            display_name=owner.get("display_name", ""),
            department_code=department_code,
            uc_code=self.settings.uc_code,
        )
        scope = owner.get("dev_scope") if switch else None
        if scope:
            visible = [scope] if scope in user.visible_scopes else []
            user = user.model_copy(update={"visible_scopes": visible, "scope_roles": {scope: user.scope_roles.get(scope, [])} if visible else {}})
        if task.get("document_scope") == "selected":
            user = user.model_copy(update={"document_paths": list(task.get("documents") or [])})
        return user

    async def start(self, task: dict, trigger: str, scheduled_for: str | None = None) -> dict:
        """Saves a new run as running and finishes it in the background. Returns the new run."""
        run = await self.store.create_run(
            {
                "id": new_id("TR"),
                "task_id": task["id"],
                "userId": task["userId"],
                "trigger": trigger,
                "status": "running",
                "scheduled_for": scheduled_for,
                "started_at": now_iso(),
                "output": task.get("output", "chat"),
                "notify": bool(task.get("notify")),
                "read": False,
            }
        )
        job = asyncio.create_task(self._finish(task, run))
        self._running.add(job)
        job.add_done_callback(self._running.discard)
        return run

    async def wait(self) -> None:
        """Waits for runs started by this process (tests and shutdown)."""
        while self._running:
            await asyncio.gather(*list(self._running), return_exceptions=True)

    async def _finish(self, task: dict, run: dict) -> None:
        async with self._slots:
            try:
                await self.execute(task, run)
            except Exception:  # the run is already marked failed; keep the scheduler alive
                logger.exception("task run %s of %s failed", run["id"], task["id"])

    async def execute(self, task: dict, run: dict) -> dict:
        now = datetime.now(UTC)
        period_start = None
        if task.get("document_scope") == "changed":
            period_start = changed_since(task, now)
        question = compose_question(task, now, period_start)
        run.update(question=question, period_start=period_start.isoformat() if period_start else None, period_end=now.isoformat())
        try:
            user = await self.owner_context(task)
            if not user.visible_scopes:
                raise AccessDenied(f"No scope in {user.uc_code}")
            result = await asyncio.wait_for(
                self.services.orchestrator.answer(question, [], user), self.settings.task_run_timeout_seconds
            )
        except AccessDenied:
            return await self._failed(task, run, "forbidden")
        except TimeoutError:
            return await self._failed(task, run, "timeout")
        except Exception as exc:
            logger.exception("task %s run %s", task["id"], run["id"])
            return await self._failed(task, run, "error", str(exc)[:300])

        citations = [c.model_dump() for c in result.citations]
        run.update(
            status="succeeded",
            finished_at=now_iso(),
            answer=result.answer,
            citations=citations,
            intent=result.intent,
            fallback=result.fallback,
        )
        try:
            run.update(await self.post_to_chat(task, run))
        except Exception:  # the answer is kept on the run even when the chat history is down
            logger.exception("task %s run %s: could not add the answer to the chat", task["id"], run["id"])
        await self.store.save_run(run)
        await self._update_task(task, run)
        logger.info("task %s run %s succeeded intent=%s", task["id"], run["id"], result.intent)
        return run

    async def _failed(self, task: dict, run: dict, reason: str, detail: str = "") -> dict:
        run.update(status="failed", finished_at=now_iso(), reason=reason, error=FAILURES[reason], detail=detail)
        await self.store.save_run(run)
        await self._update_task(task, run)
        logger.warning("task %s run %s failed: %s %s", task["id"], run["id"], reason, detail)
        return run

    async def post_to_chat(self, task: dict, run: dict) -> dict:
        """Adds the run to the task's chat conversation, made on the first run. Returns the ids on the run.
        The conversation carries task_id, so the chat history can list scheduled tasks on their own; one
        made before that field existed gets it on its next run."""
        history = self.services.history
        if history is None:
            return {}
        user_id = task["userId"]
        conversation_id = task.get("chat_conversation_id")
        conversation = await history.get_conversation(user_id, conversation_id) if conversation_id else None
        if not conversation:
            title = f"งานตั้งเวลา: {task['name']}"[:60]
            conversation = await history.create_conversation(user_id, title=title, task_id=task["id"])
        elif conversation.get("task_id") != task["id"]:
            conversation["task_id"] = task["id"]
            await history.upsert_conversation(conversation)
        conversation_id = conversation["id"]
        when = thai_date(parse(run["started_at"]), with_time=True)
        await history.create_message(
            str(uuid.uuid4()), conversation_id, user_id, {"role": "user", "content": f"{task['instruction']}\n\n(งานตั้งเวลา รอบ {when})"}
        )
        tool = {"role": "tool", "content": json.dumps({"citations": run.get("citations", [])}, ensure_ascii=False)}
        await history.create_message(str(uuid.uuid4()), conversation_id, user_id, tool)
        message_id = str(uuid.uuid4())
        await history.create_message(message_id, conversation_id, user_id, {"role": "assistant", "content": run["answer"]})
        return {"chat_conversation_id": conversation_id, "chat_message_id": message_id}

    async def _update_task(self, task: dict, run: dict) -> None:
        """Records the run on the task. Re-reads first, so an edit the owner made meanwhile is kept."""
        for _ in range(3):
            current = await self.store.get_task(task["userId"], task["id"])
            if current is None:
                return  # deleted while running
            current["last_run"] = {
                "id": run["id"],
                "at": run["started_at"],
                "ok": run["status"] == "succeeded",
                "reason": run.get("reason"),
            }
            if run["status"] == "succeeded":
                current["last_success_at"] = run["started_at"]
            if run.get("chat_conversation_id"):
                current["chat_conversation_id"] = run["chat_conversation_id"]
            add_audit(current, "ระบบ", "ทำงานสำเร็จ" if run["status"] == "succeeded" else "ทำงานไม่สำเร็จ", run.get("error", ""))
            try:
                await self.store.replace_task(current)
                return
            except TaskConflict:
                continue
        logger.warning("task %s: could not record run %s after 3 tries", task["id"], run["id"])


def add_audit(task: dict, actor: str, action: str, detail: str = "", keep: int = 50) -> None:
    entries = task.setdefault("audit", [])
    entries.append({"at": now_iso(), "actor": actor, "action": action, "detail": detail})
    del entries[:-keep]


class Scheduler:
    """Starts due tasks. Several workers may tick at once: the ETag claim lets one of them start a run."""

    def __init__(self, runner: TaskRunner):
        self.runner = runner
        self.store = runner.store
        self.settings = runner.settings
        self._last_cleanup: datetime | None = None

    async def tick(self, now: datetime | None = None) -> list[dict]:
        now = now or datetime.now(UTC)
        started = []
        for task in await self.store.due_tasks(now.isoformat()):
            scheduled_for = task["next_run_at"]
            # One run for a missed stretch (the app was asleep): the next run is the next one after now
            task["next_run_at"] = self.runner.next_run_at(task, now)
            try:
                claimed = await self.store.replace_task(task)
            except TaskConflict:
                continue  # another worker took it
            started.append(await self.runner.start(claimed, "schedule", scheduled_for))
        await self._cleanup(now)
        return started

    async def _cleanup(self, now: datetime) -> None:
        if self._last_cleanup and now - self._last_cleanup < timedelta(hours=1):
            return
        self._last_cleanup = now
        stale = (now - timedelta(seconds=self.settings.task_run_timeout_seconds * 2 + 60)).isoformat()
        for run in await self.store.stale_runs(stale):
            run.update(status="failed", finished_at=now_iso(), reason="interrupted", error=FAILURES["interrupted"])
            await self.store.save_run(run)
        before = (now - timedelta(days=self.settings.task_retention_days)).isoformat()
        for task in await self.store.deleted_tasks(before):
            await self.store.purge_task(task)

    async def loop(self) -> None:
        interval = self.settings.scheduler_interval_seconds
        logger.info("scheduler started, checking every %s s", interval)
        while True:
            try:
                started = await self.tick()
                if started:
                    logger.info("scheduler started %d run(s): %s", len(started), [r["task_id"] for r in started])
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("scheduler tick failed")
            await asyncio.sleep(interval)
