"""Chat history in Cosmos DB.

Works with a container partitioned by /userId or by /conversation_id. The partition key path
is read from the container once. Every document carries both userId and conversation_id, and
every read checks that the conversation or message belongs to the calling user.

A conversation made by a scheduled task carries task_id, so a sidebar can list scheduled tasks apart
from ordinary chats (get_conversations kind="task" or kind="chat"). A pinned conversation carries
pinned: true and pinnedAt; unpinning removes both, so "not pinned" is NOT IS_DEFINED(c.pinned).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from azure.cosmos import exceptions

SUPPORTED_PARTITION_FIELDS = ("userId", "conversation_id")
CONVERSATION_KINDS = {"chat": " AND NOT IS_DEFINED(c.task_id)", "task": " AND IS_DEFINED(c.task_id)"}


def _now() -> str:
    return datetime.now(UTC).isoformat()


class CosmosConversationClient:
    def __init__(self, container_client, enable_message_feedback: bool = True):
        self.container = container_client
        self.enable_message_feedback = enable_message_feedback
        self._partition_field: str | None = None

    async def partition_field(self) -> str:
        if self._partition_field is None:
            properties = await self.container.read()
            field = properties["partitionKey"]["paths"][0].lstrip("/")
            if field not in SUPPORTED_PARTITION_FIELDS:
                raise ValueError(f"Unsupported partition key /{field}; use /userId or /conversation_id")
            self._partition_field = field
        return self._partition_field

    async def _pk(self, user_id: str, conversation_id: str) -> str:
        return user_id if await self.partition_field() == "userId" else conversation_id

    async def ensure(self) -> tuple[bool, str]:
        try:
            field = await self.partition_field()
        except exceptions.CosmosHttpResponseError as exc:
            return False, f"Cosmos DB container is not available: {exc.status_code}"
        except ValueError as exc:
            return False, str(exc)
        return True, f"Cosmos DB is working (partition key /{field})"

    async def _query(self, query: str, parameters: list[dict], partition_key: str | None = None) -> list[dict]:
        # Without a partition key the query runs across partitions.
        kwargs = {"partition_key": partition_key} if partition_key is not None else {}
        return [item async for item in self.container.query_items(query=query, parameters=parameters, **kwargs)]

    async def create_conversation(self, user_id: str, title: str = "", **fields) -> dict:
        """Extra fields (such as task_id) are saved on the conversation as given."""
        now = _now()
        conversation_id = str(uuid.uuid4())
        conversation = {
            "id": conversation_id,
            "type": "conversation",
            "conversation_id": conversation_id,
            "createdAt": now,
            "updatedAt": now,
            "userId": user_id,
            "title": title,
            **fields,
        }
        return await self.container.upsert_item(conversation)

    async def upsert_conversation(self, conversation: dict) -> dict:
        conversation.setdefault("conversation_id", conversation["id"])
        return await self.container.upsert_item(conversation)

    async def get_conversation(self, user_id: str, conversation_id: str) -> dict | None:
        if not conversation_id:
            return None
        try:
            item = await self.container.read_item(item=conversation_id, partition_key=await self._pk(user_id, conversation_id))
        except exceptions.CosmosResourceNotFoundError:
            return None
        if item.get("type") != "conversation" or item.get("userId") != user_id:
            return None
        return item

    @staticmethod
    def _conversation_filter(
        user_id: str, kind: str | None, since: str | None, pinned: bool | None, q: str | None
    ) -> tuple[str, list[dict]]:
        where = "c.userId = @userId AND c.type = 'conversation'" + CONVERSATION_KINDS.get(kind or "", "")
        parameters = [{"name": "@userId", "value": user_id}]
        if since:
            where += " AND c.updatedAt >= @since"
            parameters.append({"name": "@since", "value": since})
        if pinned is not None:
            where += " AND IS_DEFINED(c.pinned)" if pinned else " AND NOT IS_DEFINED(c.pinned)"
        if q:
            where += " AND CONTAINS(c.title, @q, true)"  # true: case is ignored
            parameters.append({"name": "@q", "value": q})
        return where, parameters

    async def get_conversations(
        self,
        user_id: str,
        limit: int | None = 25,
        offset: int = 0,
        kind: str | None = None,
        since: str | None = None,
        pinned: bool | None = None,
        q: str | None = None,
    ) -> list[dict]:
        """Newest first. kind "chat" leaves out the conversations of scheduled tasks, "task" lists only them.
        since (ISO time) keeps only conversations updated at or after it, pinned True or False keeps only
        pinned or unpinned ones, q keeps titles that contain it."""
        where, parameters = self._conversation_filter(user_id, kind, since, pinned, q)
        query = f"SELECT * FROM c WHERE {where} ORDER BY c.updatedAt DESC"
        if limit is not None:
            query += " OFFSET @offset LIMIT @limit"
            parameters += [{"name": "@offset", "value": int(offset)}, {"name": "@limit", "value": int(limit)}]
        partition_key = user_id if await self.partition_field() == "userId" else None
        return await self._query(query, parameters, partition_key)

    async def count_conversations(
        self, user_id: str, kind: str | None = None, pinned: bool | None = None, q: str | None = None
    ) -> int:
        """How many conversations get_conversations would list without limit and offset."""
        where, parameters = self._conversation_filter(user_id, kind, None, pinned, q)
        partition_key = user_id if await self.partition_field() == "userId" else None
        found = await self._query(f"SELECT VALUE COUNT(1) FROM c WHERE {where}", parameters, partition_key)
        return int(sum(found))  # a query across partitions may return one count per partition

    async def set_pinned(self, user_id: str, conversation_id: str, pinned: bool) -> dict | None:
        """Pins or unpins without touching updatedAt, so the conversation keeps its place in the list."""
        conversation = await self.get_conversation(user_id, conversation_id)
        if not conversation:
            return None
        if pinned:
            conversation.setdefault("pinnedAt", _now())
            conversation["pinned"] = True
        else:
            conversation.pop("pinned", None)
            conversation.pop("pinnedAt", None)
        return await self.upsert_conversation(conversation)

    async def delete_conversation(self, user_id: str, conversation_id: str) -> None:
        if not await self.get_conversation(user_id, conversation_id):
            return
        try:
            await self.container.delete_item(item=conversation_id, partition_key=await self._pk(user_id, conversation_id))
        except exceptions.CosmosResourceNotFoundError:
            pass

    async def get_messages(self, user_id: str, conversation_id: str) -> list[dict]:
        return await self._query(
            "SELECT * FROM c WHERE c.conversation_id = @cid AND c.type = 'message' AND c.userId = @userId "
            "ORDER BY c.createdAt ASC",
            [{"name": "@cid", "value": conversation_id}, {"name": "@userId", "value": user_id}],
            await self._pk(user_id, conversation_id),
        )

    async def delete_messages(self, conversation_id: str, user_id: str) -> int:
        messages = await self.get_messages(user_id, conversation_id)
        partition_key = await self._pk(user_id, conversation_id)
        for message in messages:
            await self.container.delete_item(item=message["id"], partition_key=partition_key)
        return len(messages)

    async def create_message(self, uuid_: str, conversation_id: str, user_id: str, input_message: dict) -> dict | None:
        conversation = await self.get_conversation(user_id, conversation_id)
        if not conversation:
            return None
        now = _now()
        message = {
            "id": uuid_,
            "type": "message",
            "userId": user_id,
            "conversation_id": conversation_id,
            "conversationId": conversation_id,  # field name used by be-ptt-abdul
            "createdAt": now,
            "updatedAt": now,
            "role": input_message["role"],
            "content": input_message["content"],
        }
        if input_message.get("attachments"):  # names of the files attached to a question
            message["attachments"] = input_message["attachments"]
        if input_message.get("file"):  # an answer written as a Word or Excel file (format and name)
            message["file"] = input_message["file"]
        if self.enable_message_feedback:
            message["feedback"] = ""
        resp = await self.container.upsert_item(message)
        conversation["updatedAt"] = now
        await self.upsert_conversation(conversation)
        return resp

    # Attachments: type "attachment", conversation_id = the attachment id (like a task) so they work with
    # either partition key, and chat_conversation_id = the conversation the file was first used in.

    async def _attachment_pk(self, user_id: str, attachment_id: str) -> str:
        return await self._pk(user_id, attachment_id)

    async def create_attachment(self, attachment: dict) -> dict:
        attachment.update(type="attachment", conversation_id=attachment["id"], createdAt=_now())
        attachment.setdefault("chat_conversation_id", None)
        return await self.container.create_item(attachment)

    async def get_attachment(self, user_id: str, attachment_id: str) -> dict | None:
        if not attachment_id:
            return None
        try:
            item = await self.container.read_item(item=attachment_id, partition_key=await self._attachment_pk(user_id, attachment_id))
        except exceptions.CosmosResourceNotFoundError:
            return None
        if item.get("type") != "attachment" or item.get("userId") != user_id:
            return None
        return item

    async def link_attachment(self, attachment: dict, conversation_id: str) -> dict:
        """Ties a file to the conversation it is first used in; it is deleted with that conversation."""
        if attachment.get("chat_conversation_id"):
            return attachment
        attachment["chat_conversation_id"] = conversation_id
        return await self.container.upsert_item(attachment)

    async def conversation_attachments(self, user_id: str, conversation_id: str) -> list[dict]:
        """Files used in a conversation, oldest first."""
        partition_key = user_id if await self.partition_field() == "userId" else None
        found = await self._query(
            "SELECT * FROM c WHERE c.type = 'attachment' AND c.userId = @userId AND c.chat_conversation_id = @chat",
            [{"name": "@userId", "value": user_id}, {"name": "@chat", "value": conversation_id}],
            partition_key,
        )
        return sorted(found, key=lambda a: a["createdAt"])

    async def delete_attachment(self, user_id: str, attachment_id: str) -> bool:
        try:
            await self.container.delete_item(item=attachment_id, partition_key=await self._attachment_pk(user_id, attachment_id))
        except exceptions.CosmosResourceNotFoundError:
            return False
        return True

    async def delete_conversation_attachments(self, user_id: str, conversation_id: str) -> int:
        found = await self.conversation_attachments(user_id, conversation_id)
        for attachment in found:
            await self.delete_attachment(user_id, attachment["id"])
        return len(found)

    async def purge_unused_attachments(self, user_id: str, before: str) -> int:
        """Deletes the user's files that were never used in a saved chat and were uploaded before `before`."""
        partition_key = user_id if await self.partition_field() == "userId" else None
        found = await self._query(
            "SELECT * FROM c WHERE c.type = 'attachment' AND c.userId = @userId AND c.createdAt <= @before",
            [{"name": "@userId", "value": user_id}, {"name": "@before", "value": before}],
            partition_key,
        )
        unused = [a for a in found if not a.get("chat_conversation_id")]
        for attachment in unused:
            await self.delete_attachment(user_id, attachment["id"])
        return len(unused)

    async def update_message_feedback(self, user_id: str, message_id: str, feedback: str) -> dict | None:
        if await self.partition_field() == "userId":
            try:
                message = await self.container.read_item(item=message_id, partition_key=user_id)
            except exceptions.CosmosResourceNotFoundError:
                return None
        else:  # the conversation of a message is unknown, so look it up across partitions
            found = await self._query(
                "SELECT * FROM c WHERE c.id = @id AND c.type = 'message' AND c.userId = @userId",
                [{"name": "@id", "value": message_id}, {"name": "@userId", "value": user_id}],
            )
            message = found[0] if found else None
        if not message or message.get("type") != "message" or message.get("userId") != user_id:
            return None
        message["feedback"] = feedback
        return await self.container.upsert_item(message)
