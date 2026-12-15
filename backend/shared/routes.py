"""Routes every UC backend serves: health, cited files and chat history management."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from datetime import UTC, datetime
from urllib.parse import quote

from quart import Blueprint, Response, current_app, jsonify, request

from backend.shared.acl import AccessDenied, resolve_user_context, scope_order
from backend.shared.activity import DAYS_ALLOWED, recent_activity
from backend.shared.auth.identity import AuthError, identity_from_headers
from backend.shared.content import ContentLinkUnavailable, ContentNotFound
from backend.shared.export import ExportDocument, build, document_title, file_body, promote_headings
from backend.shared.models import UserContext
from backend.shared.services import Services

bp = Blueprint("shared", __name__)
logger = logging.getLogger("axistant")


class BadRequest(Exception):
    pass


class HistoryUnavailable(Exception):
    pass


def services() -> Services:
    return current_app.config["SERVICES"]


# Test page only: act as another department, or narrow to one scope, after the usual sign-in
DEV_DEPARTMENT_HEADER = "X-Dev-Department"
DEV_SCOPE_HEADER = "X-Dev-Scope"
DEV_CODE = re.compile(r"[A-Za-z0-9-]{1,32}")


def dev_access_switch(settings) -> bool:
    """The test page's department and scope headers count only where the test page is served."""
    return settings.dev_ui_enabled and not settings.is_production


def dev_header(name: str) -> str | None:
    value = (request.headers.get(name) or "").strip()
    if not value:
        return None
    if not DEV_CODE.fullmatch(value):
        raise BadRequest(f"{name} must be a code of letters, digits and hyphens")
    return value


async def current_user(dev_scope: bool = True) -> UserContext:
    """dev_scope=False ignores X-Dev-Scope, so the test page can list every scope of the department."""
    svc = services()
    # entra mode may fetch signing keys over the network
    identity = await asyncio.to_thread(identity_from_headers, request.headers, svc.settings)
    switch = dev_access_switch(svc.settings)
    department_code = dev_header(DEV_DEPARTMENT_HEADER) if switch else None
    department_code = department_code or await svc.pis.department_code(identity.email)
    user = await resolve_user_context(
        svc.acl_store,
        user_id=identity.user_id,
        email=identity.email,
        display_name=identity.display_name,
        department_code=department_code,
        uc_code=svc.settings.uc_code,
    )
    scope = dev_header(DEV_SCOPE_HEADER) if switch and dev_scope else None
    if scope:  # a scope the department cannot see leaves no scope, so the request gets 403 as it would
        roles = user.scope_roles.get(scope, [])
        visible = [scope] if scope in user.visible_scopes else []
        user = user.model_copy(update={"visible_scopes": visible, "scope_roles": {scope: roles} if visible else {}})
    return user


def split_messages(messages: list[dict], turns: int) -> tuple[str, list[dict[str, str]]]:
    """Last user message is the question; earlier user/assistant messages are the history."""
    chat = [
        {"role": m["role"], "content": str(m.get("content", ""))}
        for m in messages
        if m.get("role") in ("user", "assistant") and m.get("content")
    ]
    if not chat or chat[-1]["role"] != "user":
        raise BadRequest("No user message found")
    return chat[-1]["content"], chat[:-1][-turns * 2 :]


def require_history():
    history = services().history
    if history is None:
        raise HistoryUnavailable("Chat history is not configured")
    return history


@bp.app_errorhandler(HistoryUnavailable)
async def handle_history_unavailable(exc):
    return jsonify({"error": str(exc)}), 404


@bp.app_errorhandler(AuthError)
async def handle_auth_error(exc):
    return jsonify({"error": str(exc)}), 401


@bp.app_errorhandler(AccessDenied)
async def handle_access_denied(exc):
    return jsonify({"error": "คุณยังไม่มีสิทธิ์ใช้งานข้อมูลในระบบนี้"}), 403


@bp.app_errorhandler(BadRequest)
async def handle_bad_request(exc):
    return jsonify({"error": str(exc)}), 400


@bp.app_errorhandler(ContentNotFound)
async def handle_content_not_found(exc):
    return jsonify({"error": "ไม่พบไฟล์ หรือคุณไม่มีสิทธิ์เปิดไฟล์นี้"}), 404


@bp.app_errorhandler(ContentLinkUnavailable)
async def handle_content_link_unavailable(exc):
    return jsonify({"error": "สร้างลิงก์ไฟล์ไม่ได้ในขณะนี้ กรุณาลองใหม่อีกครั้ง"}), 503


@bp.get("/health")
async def health():
    return jsonify({"status": "ok", "uc": services().settings.uc_code})


@bp.get("/history/ensure")
async def ensure_history():
    history = services().history
    if history is None:
        return jsonify({"error": "Chat history is not configured"}), 404
    ok, message = await history.ensure()
    return jsonify({"message": message}), (200 if ok else 500)


@bp.get("/content/<path:filepath>")
async def content(filepath: str):
    """Opens a cited file. `filepath` is the citation's filepath (the index's filepath field)."""
    user = await current_user()
    if not user.visible_scopes:
        raise AccessDenied(f"No scope in {user.uc_code}")
    service = services().content
    if service is None:
        return jsonify({"error": "File access is not configured"}), 404
    return file_response(await service.open(user, filepath))


@bp.post("/content")
async def content_blob_link():
    """The previous backend's contract: POST {"citation": filepath} gives {"data": link}. The link is a
    read-only SAS URL straight to the file in Blob storage, so a frontend can put it in an iframe or img."""
    user = await current_user()
    if not user.visible_scopes:
        raise AccessDenied(f"No scope in {user.uc_code}")
    body = await request.get_json(silent=True)
    citation = body.get("citation") if isinstance(body, dict) else None
    if not isinstance(citation, str) or not citation.strip():
        raise BadRequest("citation is required")
    service = services().content
    if service is None or service.blob_links is None:
        return jsonify({"error": "File links are not configured"}), 404
    return jsonify(await service.blob_link(user, citation))


def file_response(file, inline: bool | None = None) -> Response:
    disposition = "inline" if (file.inline if inline is None else inline) else "attachment"
    return Response(
        file.chunks,
        mimetype=file.content_type,
        headers={
            "Content-Disposition": f"{disposition}; filename*=UTF-8''{quote(file.name)}",
            "Content-Length": str(file.size),
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@bp.get("/content-viewer/<path:filepath>")
async def content_viewer(filepath: str):
    """A signed link to a cited file for a viewer server, and the ONLYOFFICE config when it is set up."""
    user = await current_user()
    if not user.visible_scopes:
        raise AccessDenied(f"No scope in {user.uc_code}")
    service = services().content
    if service is None or service.links is None:
        return jsonify({"error": "File links are not configured"}), 404
    base_url = services().settings.content_link_base_url or request.host_url
    return jsonify(await service.viewer(user, filepath, base_url))


@bp.get("/content-link/<path:filepath>")
async def content_link(filepath: str):
    """A cited file for a viewer server. No user token: the signed link made by /content-viewer is the access."""
    service = services().content
    if service is None:
        return jsonify({"error": "File access is not configured"}), 404
    file = await service.open_link(filepath, request.args.get("expires", ""), request.args.get("signature", ""))
    return file_response(file, inline=False)


@bp.post("/history/update")
async def history_update():
    user = await current_user()
    history = require_history()
    body = await request.get_json() or {}
    conversation_id = body.get("conversation_id")
    messages = body.get("messages", [])
    if not conversation_id or not messages or messages[-1].get("role") != "assistant":
        return jsonify({"error": "conversation_id and a final assistant message are required"}), 400
    if len(messages) > 1 and messages[-2].get("role") == "tool":
        await history.create_message(str(uuid.uuid4()), conversation_id, user.user_id, messages[-2])
    await history.create_message(
        messages[-1].get("id") or str(uuid.uuid4()), conversation_id, user.user_id, messages[-1]
    )
    return jsonify({"success": True})


@bp.post("/history/message_feedback")
async def history_feedback():
    user = await current_user()
    body = await request.get_json() or {}
    updated = await require_history().update_message_feedback(
        user.user_id, body.get("message_id", ""), body.get("message_feedback", "")
    )
    if updated is None:
        return jsonify({"error": "Message not found"}), 404
    return jsonify({"message": "Feedback saved", "message_id": updated["id"]})


def bool_arg(name: str) -> bool | None:
    value = (request.args.get(name) or "").lower()
    if value in ("", "all"):
        return None
    if value not in ("true", "false"):
        raise BadRequest(f"{name} must be true or false")
    return value == "true"


@bp.get("/history/list")
async def history_list():
    """Conversations newest first, 25 a page (?limit= up to 100, ?offset=). ?kind=chat leaves out scheduled
    tasks, ?kind=task lists only them, ?pinned=true or false lists only pinned or unpinned chats, ?q= keeps
    titles that contain it. The body is the list as before; X-Total-Count gives the count of every page."""
    user = await current_user()
    try:
        offset = int(request.args.get("offset", 0))
        limit = int(request.args.get("limit", 25))
    except ValueError:
        raise BadRequest("offset and limit must be whole numbers") from None
    if offset < 0 or not 1 <= limit <= 100:
        raise BadRequest("offset must be 0 or more and limit from 1 to 100")
    kind = request.args.get("kind") or None
    if kind not in (None, "chat", "task"):
        raise BadRequest("kind must be chat or task")
    pinned = bool_arg("pinned")
    q = (request.args.get("q") or "").strip() or None
    history = require_history()
    items, total = await asyncio.gather(
        history.get_conversations(user.user_id, limit=limit, offset=offset, kind=kind, pinned=pinned, q=q),
        history.count_conversations(user.user_id, kind=kind, pinned=pinned, q=q),
    )
    response = jsonify(items)
    response.headers["X-Total-Count"] = str(total)
    return response


@bp.post("/history/pin")
async def history_pin():
    """Body {"conversation_id": ..., "pinned": true|false}. Pinning keeps the conversation's place by date."""
    user = await current_user()
    history = require_history()
    body = await request.get_json(silent=True) or {}
    if not isinstance(body.get("pinned"), bool):
        raise BadRequest("pinned must be true or false")
    conversation = await history.set_pinned(user.user_id, body.get("conversation_id") or "", body["pinned"])
    if not conversation:
        return jsonify({"error": "Conversation not found"}), 404
    return jsonify(conversation)


@bp.get("/me")
async def me():
    """The signed-in user as this UC sees them: name, department, the scopes and roles they may use.
    has_access is false when the department has no scope in this UC (the pages show the no-access state)."""
    user = await current_user()
    scopes = sorted(user.visible_scopes, key=scope_order)
    roles = sorted({role for codes in user.scope_roles.values() for role in codes})
    svc = services()
    return jsonify(
        {
            "user_id": user.user_id,
            "email": user.email,
            "display_name": user.display_name,
            "department": user.department,
            "department_code": user.department_code,
            "uc": user.uc_code,
            "has_access": bool(user.visible_scopes),
            "visible_scopes": scopes,
            "scope_roles": {s: user.scope_roles.get(s, []) for s in scopes},
            "roles": roles,
            "features": {"history": svc.history is not None, "tasks": svc.tasks is not None and svc.settings.tasks_enabled},
        }
    )


@bp.get("/activity/recent")
async def activity_recent():
    """กิจกรรมล่าสุด: the user's chats, scheduled task runs and task changes in this UC, newest first.
    ?days= 1 to 90 (default 7), ?q= searches title, reference and user, ?limit= 1 to 200 (default 50)."""
    user = await current_user()
    try:
        days = int(request.args.get("days", 7))
        limit = int(request.args.get("limit", 50))
    except ValueError:
        raise BadRequest("days and limit must be whole numbers") from None
    if not DAYS_ALLOWED[0] <= days <= DAYS_ALLOWED[1]:
        raise BadRequest(f"days must be from {DAYS_ALLOWED[0]} to {DAYS_ALLOWED[1]}")
    if not 1 <= limit <= 200:
        raise BadRequest("limit must be from 1 to 200")
    svc = services()
    store = svc.tasks.store if svc.tasks is not None and svc.settings.tasks_enabled else None
    name = user.display_name or user.email or user.user_id
    result = await recent_activity(
        require_history(), store, svc.settings.uc_code, user.user_id, name, days, (request.args.get("q") or "").strip(), limit
    )
    return jsonify(result)


@bp.post("/history/read")
async def history_read():
    user = await current_user()
    history = require_history()
    conversation_id = (await request.get_json() or {}).get("conversation_id")
    if not conversation_id or not await history.get_conversation(user.user_id, conversation_id):
        return jsonify({"error": "Conversation not found"}), 404
    messages = await history.get_messages(user.user_id, conversation_id)
    return jsonify(
        {
            "conversation_id": conversation_id,
            "messages": [
                {
                    "id": m["id"],
                    "role": m["role"],
                    "content": m["content"],
                    "createdAt": m["createdAt"],
                    "feedback": m.get("feedback"),
                    **({"attachments": m["attachments"]} if m.get("attachments") else {}),
                    **({"file": m["file"]} if m.get("file") else {}),
                }
                for m in messages
            ],
        }
    )


@bp.get("/history/export")
async def history_export():
    """One assistant answer of the user's chat history as a Word (docx), Excel (xlsx) or PowerPoint (pptx) file,
    with the question before it and the sources the answer cited. An answer the user asked to have as a
    file (its message has "file") is the document itself: titled by its first heading, in the format asked
    for unless `format` says otherwise, without the question and date."""
    from backend.shared.tasks.schedule import BANGKOK, thai_date  # tasks import this module

    user = await current_user()
    history = require_history()
    conversation_id = request.args.get("conversation_id", "")
    message_id = request.args.get("message_id", "")
    fmt = (request.args.get("format") or "").lower()
    if fmt and fmt not in ("docx", "xlsx", "pptx"):
        raise BadRequest("format must be docx, xlsx or pptx")
    conversation = await history.get_conversation(user.user_id, conversation_id)
    if not conversation:
        return jsonify({"error": "Conversation not found"}), 404
    messages = await history.get_messages(user.user_id, conversation_id)
    index = next((i for i, m in enumerate(messages) if m["id"] == message_id and m["role"] == "assistant"), None)
    if index is None:
        return jsonify({"error": "Assistant message not found"}), 404
    answer = messages[index]
    question = next((m["content"] for m in reversed(messages[:index]) if m["role"] == "user"), "")
    citations = []
    if index > 0 and messages[index - 1]["role"] == "tool":
        try:
            citations = json.loads(messages[index - 1]["content"]).get("citations", [])
        except (ValueError, AttributeError):
            citations = []
    file = answer.get("file") if isinstance(answer.get("file"), dict) else None
    fmt = fmt or (file or {}).get("format") or "docx"
    if fmt not in ("docx", "xlsx", "pptx"):
        fmt = "docx"
    citations = citations if isinstance(citations, list) else []
    if file:
        title, body = document_title(file_body(str(answer["content"])))
        name = re.sub(r"\.(docx|xlsx|pptx)$", "", str(file.get("name") or ""), flags=re.IGNORECASE)
        document = ExportDocument(
            title=title or name or "ไฟล์จากแชต",
            answer=promote_headings(body),
            citations=citations,
            author=services().settings.export_author,
            created=datetime.now(UTC),
        )
        return file_response(build(document, fmt, name or title or "ไฟล์จากแชต"))
    created = datetime.fromisoformat(answer["createdAt"])
    title = conversation.get("title") or "คำตอบจากแชต"
    document = ExportDocument(
        title=title,
        answer=str(answer["content"]),
        details=[("คำถาม", str(question)), ("วันที่ตอบ", thai_date(created, True))],
        citations=citations if isinstance(citations, list) else [],
        author=services().settings.export_author,
        created=datetime.now(UTC),
    )
    return file_response(build(document, fmt, f"{title} {created.astimezone(BANGKOK):%Y-%m-%d}"))


@bp.post("/history/rename")
async def history_rename():
    user = await current_user()
    history = require_history()
    body = await request.get_json() or {}
    conversation = await history.get_conversation(user.user_id, body.get("conversation_id", ""))
    if not conversation:
        return jsonify({"error": "Conversation not found"}), 404
    if not body.get("title"):
        return jsonify({"error": "title is required"}), 400
    conversation["title"] = body["title"]
    return jsonify(await history.upsert_conversation(conversation))


@bp.delete("/history/delete")
async def history_delete():
    user = await current_user()
    history = require_history()
    conversation_id = (await request.get_json() or {}).get("conversation_id")
    if not conversation_id:
        return jsonify({"error": "conversation_id is required"}), 400
    await history.delete_messages(conversation_id, user.user_id)
    await history.delete_conversation_attachments(user.user_id, conversation_id)
    await history.delete_conversation(user.user_id, conversation_id)
    return jsonify({"message": "Conversation deleted", "conversation_id": conversation_id})


@bp.delete("/history/delete_all")
async def history_delete_all():
    user = await current_user()
    history = require_history()
    conversations = await history.get_conversations(user.user_id, limit=None)
    for c in conversations:
        await history.delete_messages(c["id"], user.user_id)
        await history.delete_conversation_attachments(user.user_id, c["id"])
        await history.delete_conversation(user.user_id, c["id"])
    return jsonify({"message": f"Deleted {len(conversations)} conversations"})


@bp.post("/history/clear")
async def history_clear():
    user = await current_user()
    conversation_id = (await request.get_json() or {}).get("conversation_id")
    if not conversation_id:
        return jsonify({"error": "conversation_id is required"}), 400
    history = require_history()
    await history.delete_messages(conversation_id, user.user_id)
    await history.delete_conversation_attachments(user.user_id, conversation_id)
    return jsonify({"message": "Messages cleared", "conversation_id": conversation_id})
