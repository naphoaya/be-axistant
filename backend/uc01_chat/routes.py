"""UC01 Agentic Enterprise Knowledge & Insight Chat: /conversation and /history/generate.

The request and response format follows the previous backend, so the existing front end
can call it without changes.
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode

from quart import Blueprint, jsonify, request

from backend.shared.acl import AccessDenied
from backend.shared.export import document_title, file_body, safe_name
from backend.shared.models import OrchestratorResult, UserContext
from backend.shared.routes import BadRequest, current_user, require_history, services, split_messages
from backend.uc01_chat.attachments import (
    DEFAULT_QUESTION,
    AttachmentError,
    attachment_view,
    clean_name,
    read_file,
    select_parts,
    summary,
)
from backend.uc01_chat.attachments import new_attachment as make_attachment

bp = Blueprint("uc01_chat", __name__)
logger = logging.getLogger("axistant")


def chat_response(result: OrchestratorResult, history_metadata: dict, model: str) -> dict:
    citations = [c.model_dump() for c in result.citations]
    return {
        "id": str(uuid.uuid4()),
        "model": model,
        "created": int(time.time()),
        "object": "chat.completion",
        "choices": [
            {
                "messages": [
                    {"role": "tool", "content": json.dumps({"citations": citations}, ensure_ascii=False)},
                    {"role": "assistant", "content": result.answer},
                ]
            }
        ],
        "history_metadata": history_metadata,
        "agent": {"intent": result.intent, "skills": result.skills_used, "fallback": result.fallback},
    }


FILE_FORMATS = {"docx": "docx", "word": "docx", "xlsx": "xlsx", "excel": "xlsx", "pptx": "pptx", "ppt": "pptx", "powerpoint": "pptx"}


def requested_file(body: dict) -> str | None:
    """The file the UI asks the answer to be written as: "file" is docx (or word), xlsx (or excel) or
    pptx (or ppt, powerpoint)."""
    value = body.get("file")
    if value in (None, "", "none"):
        return None
    if not isinstance(value, str) or value.lower() not in FILE_FORMATS:
        raise BadRequest("file ต้องเป็น docx xlsx หรือ pptx")
    return FILE_FORMATS[value.lower()]


def file_info(file_format: str, answer: str, question: str) -> dict:
    """Format and name of the file made from an answer: named by the answer's title, else the question."""
    title, _ = document_title(file_body(answer))
    name = safe_name((title or question or "ไฟล์จากแชต")[:80])
    return {"format": file_format, "name": f"{name}.{file_format}"}


async def run_orchestrator(
    body: dict, user: UserContext, history_metadata: dict, attachments: list[dict] = (), file_format: str | None = None
) -> dict:
    svc = services()
    if not user.visible_scopes:  # L0: the user's department has no scope in this UC
        raise AccessDenied(f"No scope in {user.uc_code}")
    question, history = split_messages(body.get("messages", []), svc.settings.history_turns)
    options: dict = {}  # passed only when used, so an orchestrator without these features still works
    if attachments:
        evidence, notes = select_parts(list(attachments), question, svc.settings.attachment_context_chars)
        options.update(attachments=evidence, attachment_notes=notes)
    if file_format:
        options["file_format"] = file_format
    result = await svc.orchestrator.answer(question, history, user, **options)
    logger.info(
        "answer user=%s dept=%s intent=%s skills=%s fallback=%s trace=%s",
        user.user_id,
        user.department,
        result.intent,
        result.skills_used,
        result.fallback,
        json.dumps(result.trace, ensure_ascii=False),
    )
    # The deployment that writes the answer (COMPOSER_SERVICE), gpt-6.1-terra by default
    response = chat_response(result, history_metadata, svc.settings.deployment(svc.settings.composer_service))
    if attachments:
        response["attachments"] = [summary(a) for a in attachments]
    if result.file:
        response["file"] = file_info(result.file, result.answer, question)
    return response


# --- attachments ------------------------------------------------------------------------------------


def ids_of(values) -> list[str]:
    """Attachment ids from a list of ids or of {"id": ...} objects."""
    if not isinstance(values, list):
        return []
    ids = [v.get("id") if isinstance(v, dict) else v for v in values]
    return [i for i in ids if isinstance(i, str) and i]


def new_attachment_ids(body: dict) -> list[str]:
    """Files attached to this question: body "attachments" and those on the last user message."""
    users = [m for m in body.get("messages") or [] if isinstance(m, dict) and m.get("role") == "user"]
    found = ids_of(body.get("attachments")) + (ids_of(users[-1].get("attachments")) if users else [])
    return list(dict.fromkeys(found))


def with_question(body: dict) -> dict:
    """A question sent with files and no text asks for a summary of the files."""
    messages = list(body.get("messages") or [])
    if messages and isinstance(messages[-1], dict) and messages[-1].get("role") == "user":
        if not str(messages[-1].get("content") or "").strip():
            messages[-1] = {**messages[-1], "content": DEFAULT_QUESTION}
            return {**body, "messages": messages}
    return body


class AttachmentMissing(Exception):
    """A question names a file that is not there (deleted, never uploaded or someone else's)."""


async def load_attachments(user: UserContext, ids: list[str]) -> list[dict]:
    if not ids:
        return []
    settings = services().settings
    if len(ids) > settings.attachment_max_per_message:
        raise BadRequest(f"แนบไฟล์ได้ไม่เกิน {settings.attachment_max_per_message} ไฟล์ต่อคำถาม")
    history = require_history()
    found = []
    for attachment_id in ids:
        attachment = await history.get_attachment(user.user_id, attachment_id)
        if attachment is None:
            raise AttachmentMissing(f"ไม่พบไฟล์แนบ {attachment_id}")
        found.append(attachment)
    return found


@bp.errorhandler(AttachmentMissing)
async def handle_attachment_missing(exc):
    return jsonify({"error": str(exc)}), 404


@bp.post("/attachments")
async def upload_attachment():
    """Upload one file as multipart/form-data in the field "file"; the response gives the id to send with
    the question. A file never used in a saved chat is deleted after ATTACHMENT_ORPHAN_HOURS."""
    user = await current_user()
    history = require_history()
    if not user.visible_scopes:
        raise AccessDenied(f"No scope in {user.uc_code}")
    settings = services().settings
    upload = (await request.files).get("file")
    if upload is None or not upload.filename:
        return jsonify({"error": "ส่งไฟล์ในช่อง file แบบ multipart/form-data"}), 400
    data = upload.read(settings.attachment_max_bytes + 1)
    if len(data) > settings.attachment_max_bytes:
        return jsonify({"error": f"ไฟล์ใหญ่เกิน {settings.attachment_max_bytes / 1_000_000:g} MB"}), 413
    name = clean_name(upload.filename)
    try:
        read = read_file(name, data, settings.attachment_max_chars)
    except AttachmentError as exc:
        return jsonify({"error": str(exc)}), exc.status
    before = (datetime.now(UTC) - timedelta(hours=settings.attachment_orphan_hours)).isoformat()
    await history.purge_unused_attachments(user.user_id, before)
    saved = await history.create_attachment(make_attachment(user.user_id, name, upload.mimetype, len(data), read))
    logger.info("attachment user=%s kind=%s size=%s parts=%s", user.user_id, read.kind, len(data), len(read.parts))
    return jsonify(attachment_view(saved)), 201


@bp.get("/attachments/<attachment_id>")
async def get_attachment(attachment_id: str):
    user = await current_user()
    attachment = await require_history().get_attachment(user.user_id, attachment_id)
    if attachment is None:
        return jsonify({"error": "ไม่พบไฟล์แนบ"}), 404
    return jsonify(attachment_view(attachment, preview=True))


@bp.delete("/attachments/<attachment_id>")
async def delete_attachment(attachment_id: str):
    """The question keeps the file name, but later answers no longer read the file."""
    user = await current_user()
    history = require_history()
    if await history.get_attachment(user.user_id, attachment_id) is None:
        return jsonify({"error": "ไม่พบไฟล์แนบ"}), 404
    await history.delete_attachment(user.user_id, attachment_id)
    return jsonify({"message": "ลบไฟล์แนบแล้ว", "id": attachment_id})


# --- chat ---------------------------------------------------------------------------------------------


@bp.post("/conversation")
async def conversation():
    """Without history the files come with the request: "attachments" and those on every user message."""
    user = await current_user()
    body = with_question(await request.get_json() or {})
    file_format = requested_file(body)
    users = [m for m in body.get("messages") or [] if isinstance(m, dict) and m.get("role") == "user"]
    earlier = [i for m in users[:-1] for i in ids_of(m.get("attachments"))]
    new = new_attachment_ids(body)
    attachments = await load_attachments(user, new)
    for attachment_id in dict.fromkeys(i for i in earlier if i not in new):
        attachment = await require_history().get_attachment(user.user_id, attachment_id)
        if attachment is not None:  # a file deleted since is left out
            attachments.append(attachment)
    return jsonify(await run_orchestrator(body, user, body.get("history_metadata", {}), attachments, file_format))


@bp.post("/history/generate")
async def history_generate():
    """Files of earlier questions in the conversation are read again for every later question."""
    user = await current_user()
    history = require_history()
    body = with_question(await request.get_json() or {})
    file_format = requested_file(body)
    question, _ = split_messages(body.get("messages", []), services().settings.history_turns)
    attachments = await load_attachments(user, new_attachment_ids(body))

    metadata: dict = {}
    conversation_id = body.get("conversation_id")
    earlier: list[dict] = []
    if not conversation_id:
        title = question if question != DEFAULT_QUESTION or not attachments else f"{DEFAULT_QUESTION} {attachments[0]['name']}"
        conversation = await history.create_conversation(user.user_id, title=title[:60])
        conversation_id = conversation["id"]
        metadata.update(title=conversation["title"], date=conversation["createdAt"])
    else:
        earlier = await history.conversation_attachments(user.user_id, conversation_id)
    message = {"role": "user", "content": question}
    if attachments:
        message["attachments"] = [summary(a) for a in attachments]
    saved = await history.create_message(str(uuid.uuid4()), conversation_id, user.user_id, message)
    if saved is None:
        return jsonify({"error": f"Conversation not found: {conversation_id}"}), 404
    metadata["conversation_id"] = conversation_id
    for attachment in attachments:
        await history.link_attachment(attachment, conversation_id)
    seen = {a["id"] for a in attachments}
    attachments = [a for a in earlier if a["id"] not in seen] + attachments

    response = await run_orchestrator(body, user, metadata, attachments, file_format)
    file = response.get("file")
    if file:  # the answer is kept as text; GET /history/export makes the file when it is downloaded
        file["url"] = "/history/export?" + urlencode({"conversation_id": conversation_id, "message_id": response["id"]})
    for message in response["choices"][0]["messages"]:
        message_id = response["id"] if message["role"] == "assistant" else str(uuid.uuid4())
        if file and message["role"] == "assistant":
            message = {**message, "file": {"format": file["format"], "name": file["name"]}}
        await history.create_message(message_id, conversation_id, user.user_id, message)
    return jsonify(response)
