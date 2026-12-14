"""UC01 Agentic Enterprise Knowledge & Insight Chat: /conversation and /history/generate.

The request and response format follows the previous backend, so the existing front end
can call it without changes.
"""

from __future__ import annotations

import json
import logging
import time
import uuid

from quart import Blueprint, jsonify, request

from backend.shared.acl import AccessDenied
from backend.shared.models import OrchestratorResult, UserContext
from backend.shared.routes import current_user, require_history, services, split_messages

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


async def run_orchestrator(body: dict, user: UserContext, history_metadata: dict) -> dict:
    svc = services()
    if not user.visible_scopes:  # L0: the user's department has no scope in this UC
        raise AccessDenied(f"No scope in {user.uc_code}")
    question, history = split_messages(body.get("messages", []), svc.settings.history_turns)
    result = await svc.orchestrator.answer(question, history, user)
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
    return chat_response(result, history_metadata, svc.settings.deployment(svc.settings.composer_service))


@bp.post("/conversation")
async def conversation():
    user = await current_user()
    body = await request.get_json()
    return jsonify(await run_orchestrator(body or {}, user, body.get("history_metadata", {}) if body else {}))


@bp.post("/history/generate")
async def history_generate():
    user = await current_user()
    history = require_history()
    body = await request.get_json() or {}
    question, _ = split_messages(body.get("messages", []), services().settings.history_turns)

    metadata: dict = {}
    conversation_id = body.get("conversation_id")
    if not conversation_id:
        conversation = await history.create_conversation(user.user_id, title=question[:60])
        conversation_id = conversation["id"]
        metadata.update(title=conversation["title"], date=conversation["createdAt"])
    saved = await history.create_message(
        str(uuid.uuid4()), conversation_id, user.user_id, {"role": "user", "content": question}
    )
    if saved is None:
        return jsonify({"error": f"Conversation not found: {conversation_id}"}), 404
    metadata["conversation_id"] = conversation_id

    response = await run_orchestrator(body, user, metadata)
    for message in response["choices"][0]["messages"]:
        message_id = response["id"] if message["role"] == "assistant" else str(uuid.uuid4())
        await history.create_message(message_id, conversation_id, user.user_id, message)
    return jsonify(response)
