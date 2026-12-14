"""Recent activity of the signed-in user in this UC (กิจกรรมล่าสุด on the home page).

The items come from what this backend already keeps in the chat history container:
- chats the user asked in (one item per conversation, at its latest message),
- runs of the user's scheduled tasks (done by the system on schedule, or started by the user),
- changes the user made to a scheduled task (create, edit, pause, resume, skip, delete).

Every item has the shape of the home page prototype: id, uc, title {th, en}, user, ref, at (ISO UTC),
status (success, review or general) and href, plus type, the ids to open it and Thai display text.
href follows the prototype's routes: #/knowledge/chat/<conversation id> and #/knowledge/tasks/<task id>
(a run has no page of its own there, so a run links to its task).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from backend.shared.tasks.schedule import thai_date

SYSTEM_ACTOR = "ระบบ"
STATUS_TEXT = {"success": "สำเร็จ", "review": "ต้องตรวจสอบ", "general": "กิจกรรมทั่วไป"}
# Audit entries the runner writes for each run; the run itself is already an item
RUN_AUDIT_ACTIONS = {"ทำงานสำเร็จ", "ทำงานไม่สำเร็จ"}
TASK_ACTIONS_EN = {
    "สร้างงาน": "created",
    "แก้ไขการตั้งค่า": "settings changed",
    "ลบงาน": "deleted",
    "พักงาน": "paused",
    "เปิดใช้งาน": "resumed",
    "ข้ามรอบ": "next run skipped",
}
DAYS_ALLOWED = (1, 90)


def uc_label(uc_code: str) -> str:
    """UC-01 -> UC01, the module code the home page filters on."""
    return uc_code.replace("-", "")


def parse(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def item(uc: str, **fields) -> dict:
    at = parse(fields["at"])
    return {
        "uc": uc,
        **fields,
        "at": at.astimezone(UTC).isoformat().replace("+00:00", "Z"),
        "at_text": thai_date(at, True),
        "status_text": STATUS_TEXT[fields["status"]],
    }


def chat_items(uc: str, conversations: list[dict], user_name: str) -> list[dict]:
    items = []
    for c in conversations:
        title = (c.get("title") or "").strip() or "คำถามในแชต"
        items.append(
            item(
                uc,
                id=f"chat:{c['id']}",
                type="chat",
                title={"th": f"ถาม: {title}", "en": f"Asked: {title}"},
                user=user_name,
                ref=c["id"],
                at=c.get("updatedAt") or c["createdAt"],
                status="general",
                href=f"#/knowledge/chat/{c['id']}",
                conversation_id=c["id"],
            )
        )
    return items


def run_items(uc: str, runs: list[dict], names: dict[str, str], user_name: str) -> list[dict]:
    items = []
    for run in runs:
        name = names.get(run["task_id"], "งานตั้งเวลา")
        manual = run.get("trigger") == "manual"
        if run["status"] == "succeeded":
            status, th, en = "success", "ทำงานสำเร็จ", "completed"
        elif run["status"] == "failed":
            status, th, en = "review", "ทำงานไม่สำเร็จ", "failed"
        else:
            status, th, en = "general", "กำลังทำงาน", "running"
        suffix_th, suffix_en = (" (สั่งรันเอง)", " (run manually)") if manual else ("", "")
        items.append(
            item(
                uc,
                id=f"run:{run['id']}",
                type="task_run",
                title={"th": f"งานตั้งเวลา {name} {th}{suffix_th}", "en": f"Scheduled task {name} {en}{suffix_en}"},
                user=user_name if manual else SYSTEM_ACTOR,
                ref=run["id"],
                at=run.get("finished_at") or run["started_at"],
                status=status,
                href=f"#/knowledge/tasks/{run['task_id']}",
                task_id=run["task_id"],
                run_id=run["id"],
                conversation_id=run.get("chat_conversation_id"),
                **({"detail": run["error"]} if run.get("error") else {}),
            )
        )
    return items


def task_items(uc: str, tasks: list[dict], since: str) -> list[dict]:
    items = []
    for task in tasks:
        for n, entry in enumerate(task.get("audit") or []):
            if entry["at"] < since or entry["action"] in RUN_AUDIT_ACTIONS:
                continue
            action = entry["action"]
            items.append(
                item(
                    uc,
                    id=f"task:{task['id']}:{n}:{entry['at']}",
                    type="task",
                    title={
                        "th": f"งานตั้งเวลา {task['name']}: {action}",
                        "en": f"Scheduled task {task['name']}: {TASK_ACTIONS_EN.get(action, action)}",
                    },
                    user=entry.get("actor") or SYSTEM_ACTOR,
                    ref=task["id"],
                    at=entry["at"],
                    status="general",
                    href=f"#/knowledge/tasks/{task['id']}",
                    task_id=task["id"],
                    conversation_id=task.get("chat_conversation_id"),
                    **({"detail": entry["detail"]} if entry.get("detail") else {}),
                )
            )
    return items


def matches(entry: dict, q: str) -> bool:
    """The prototype's search: title, reference and user, case ignored (both languages of the title)."""
    text = " ".join([entry["title"]["th"], entry["title"]["en"], entry["ref"], entry["user"]])
    return q.casefold() in text.casefold()


async def recent_activity(history, store, uc_code: str, user_id: str, user_name: str, days: int, q: str = "", limit: int = 50):
    """Newest first, within the last `days` days. store is None when scheduled tasks are off."""
    uc = uc_label(uc_code)
    since = (datetime.now(UTC) - timedelta(days=days)).isoformat()
    conversations = await history.get_conversations(user_id, limit=None, kind="chat", since=since)
    tasks = await store.list_tasks(user_id, include_deleted=True) if store is not None else []
    # A task conversation made before conversations carried task_id is listed as a chat; its runs cover it
    linked = {t.get("chat_conversation_id") for t in tasks}
    items = chat_items(uc, [c for c in conversations if c["id"] not in linked], user_name)
    if store is not None:
        names = {t["id"]: t["name"] for t in tasks}
        items += run_items(uc, await store.runs_since(user_id, since), names, user_name)
        items += task_items(uc, tasks, since)
    if q:
        items = [i for i in items if matches(i, q)]
    items.sort(key=lambda i: i["at"], reverse=True)
    return {"uc": uc, "days": days, "since": since, "total": len(items), "items": items[:limit]}
