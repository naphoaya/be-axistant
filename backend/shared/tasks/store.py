"""Scheduled tasks and their runs in Cosmos DB, next to the chat history.

They live in the chat history container (COSMOS_CONVERSATIONS_CONTAINER), so no new container is needed.
A task document has type "task" and a run has type "task_run". Both carry userId (the owner) and
conversation_id = the task id, so they work whether the container is partitioned by /userId or by
/conversation_id, and a task and its runs share a partition either way.

Only the owner reads a task. The scheduler finds due tasks with one cross-partition query and claims each
one with an ETag check, so several workers or instances never start the same run twice.
"""

from __future__ import annotations

from datetime import UTC, datetime

from azure.core import MatchConditions
from azure.cosmos import exceptions

SUPPORTED_PARTITION_FIELDS = ("userId", "conversation_id")
SYSTEM_FIELDS = ("_rid", "_self", "_etag", "_attachments", "_ts")


class TaskConflict(Exception):
    """The task changed since it was read (ETag mismatch)."""


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


class CosmosTaskStore:
    def __init__(self, container_client):
        self.container = container_client
        self._partition_field: str | None = None

    async def partition_field(self) -> str:
        if self._partition_field is None:
            properties = await self.container.read()
            field = properties["partitionKey"]["paths"][0].lstrip("/")
            if field not in SUPPORTED_PARTITION_FIELDS:
                raise ValueError(f"Unsupported partition key /{field}; use /userId or /conversation_id")
            self._partition_field = field
        return self._partition_field

    async def _pk(self, user_id: str, task_id: str) -> str:
        return user_id if await self.partition_field() == "userId" else task_id

    async def _query(self, query: str, parameters: list[dict], partition_key: str | None = None) -> list[dict]:
        kwargs = {"partition_key": partition_key} if partition_key is not None else {}
        return [item async for item in self.container.query_items(query=query, parameters=parameters, **kwargs)]

    async def _read(self, user_id: str, task_id: str, item_id: str) -> dict | None:
        try:
            return await self.container.read_item(item=item_id, partition_key=await self._pk(user_id, task_id))
        except exceptions.CosmosResourceNotFoundError:
            return None

    # Tasks

    async def create_task(self, task: dict) -> dict:
        task.update(type="task", conversation_id=task["id"], createdAt=now_iso(), updatedAt=now_iso())
        return await self.container.create_item(task)

    async def get_task(self, user_id: str, task_id: str) -> dict | None:
        item = await self._read(user_id, task_id, task_id) if task_id else None
        if not item or item.get("type") != "task" or item.get("userId") != user_id or item.get("deleted_at"):
            return None
        return item

    async def list_tasks(self, user_id: str, include_deleted: bool = False) -> list[dict]:
        """include_deleted adds tasks deleted but not yet purged, for the recent activity."""
        partition_key = user_id if await self.partition_field() == "userId" else None
        tasks = await self._query(
            "SELECT * FROM c WHERE c.type = 'task' AND c.userId = @userId", [{"name": "@userId", "value": user_id}], partition_key
        )
        kept = (t for t in tasks if include_deleted or not t.get("deleted_at"))
        return sorted(kept, key=lambda t: t["createdAt"], reverse=True)

    async def count_tasks(self, user_id: str) -> int:
        return len(await self.list_tasks(user_id))

    async def replace_task(self, task: dict, check_etag: bool = True) -> dict:
        """Saves a task read earlier. With check_etag, fails with TaskConflict if it changed meanwhile."""
        task["updatedAt"] = now_iso()
        kwargs = {}
        if check_etag and task.get("_etag"):
            kwargs = {"etag": task["_etag"], "match_condition": MatchConditions.IfNotModified}
        try:
            return await self.container.replace_item(item=task["id"], body=task, **kwargs)
        except exceptions.CosmosAccessConditionFailedError as exc:
            raise TaskConflict(task["id"]) from exc

    async def due_tasks(self, now: str) -> list[dict]:
        """Active tasks of every user whose next run is at or before `now` (ISO, UTC)."""
        tasks = await self._query(
            "SELECT * FROM c WHERE c.type = 'task' AND c.status = 'active' AND c.next_run_at <= @now",
            [{"name": "@now", "value": now}],
        )
        return [t for t in tasks if not t.get("deleted_at") and t.get("next_run_at")]

    async def deleted_tasks(self, before: str) -> list[dict]:
        return await self._query(
            "SELECT * FROM c WHERE c.type = 'task' AND c.deleted_at <= @before", [{"name": "@before", "value": before}]
        )

    async def purge_task(self, task: dict) -> int:
        """Removes a deleted task and its runs for good."""
        runs = await self.list_runs(task["userId"], task["id"], limit=None)
        partition_key = await self._pk(task["userId"], task["id"])
        for item in [*runs, task]:
            try:
                await self.container.delete_item(item=item["id"], partition_key=partition_key)
            except exceptions.CosmosResourceNotFoundError:
                pass
        return len(runs)

    # Runs

    async def create_run(self, run: dict) -> dict:
        run.update(type="task_run", conversation_id=run["task_id"], createdAt=now_iso())
        return await self.container.create_item(run)

    async def save_run(self, run: dict) -> dict:
        return await self.container.upsert_item(run)

    async def get_run(self, user_id: str, task_id: str, run_id: str) -> dict | None:
        item = await self._read(user_id, task_id, run_id) if run_id else None
        if not item or item.get("type") != "task_run" or item.get("userId") != user_id or item.get("task_id") != task_id:
            return None
        return item

    async def list_runs(self, user_id: str, task_id: str, limit: int | None = 20) -> list[dict]:
        runs = await self._query(
            "SELECT * FROM c WHERE c.type = 'task_run' AND c.task_id = @taskId AND c.userId = @userId",
            [{"name": "@taskId", "value": task_id}, {"name": "@userId", "value": user_id}],
            await self._pk(user_id, task_id),
        )
        runs.sort(key=lambda r: r["started_at"], reverse=True)
        return runs if limit is None else runs[:limit]

    async def stale_runs(self, before: str) -> list[dict]:
        """Runs still marked running that started before `before`: their process stopped."""
        return await self._query(
            "SELECT * FROM c WHERE c.type = 'task_run' AND c.status = 'running' AND c.started_at <= @before",
            [{"name": "@before", "value": before}],
        )

    async def runs_since(self, user_id: str, since: str) -> list[dict]:
        """Runs of all the user's tasks that started at or after `since`, newest first."""
        partition_key = user_id if await self.partition_field() == "userId" else None
        runs = await self._query(
            "SELECT * FROM c WHERE c.type = 'task_run' AND c.userId = @userId AND c.started_at >= @since",
            [{"name": "@userId", "value": user_id}, {"name": "@since", "value": since}],
            partition_key,
        )
        return sorted(runs, key=lambda r: r["started_at"], reverse=True)

    async def unread_runs(self, user_id: str) -> list[dict]:
        """Finished runs of tasks that notify, not yet marked read: the user's notifications."""
        partition_key = user_id if await self.partition_field() == "userId" else None
        runs = await self._query(
            "SELECT * FROM c WHERE c.type = 'task_run' AND c.userId = @userId AND c.notify = true AND c.read = false",
            [{"name": "@userId", "value": user_id}],
            partition_key,
        )
        return sorted((r for r in runs if r.get("status") != "running"), key=lambda r: r["started_at"], reverse=True)


def public(doc: dict) -> dict:
    """A task or run as the API returns it, without Cosmos system fields."""
    return {k: v for k, v in doc.items() if k not in SYSTEM_FIELDS and k not in ("conversation_id", "type")}
