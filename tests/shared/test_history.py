import pytest
from azure.cosmos import exceptions

from backend.shared.history.cosmosdbservice import CosmosConversationClient


class FakeContainer:
    """Enough of the Cosmos container API for the history client, keyed by (partition key, id)."""

    PARAM_FIELDS = {"@id": "id", "@userId": "userId", "@cid": "conversation_id"}

    def __init__(self, pk_path: str):
        self.pk_field = pk_path.lstrip("/")
        self.pk_path = pk_path
        self.items: dict[tuple[str, str], dict] = {}
        self.cross_partition_queries = 0

    async def read(self):
        return {"id": "conversations", "partitionKey": {"paths": [self.pk_path]}}

    async def upsert_item(self, doc):
        self.items[(doc[self.pk_field], doc["id"])] = dict(doc)
        return dict(doc)

    async def read_item(self, item, partition_key):
        if (partition_key, item) not in self.items:
            raise exceptions.CosmosResourceNotFoundError(message="not found")
        return dict(self.items[(partition_key, item)])

    async def delete_item(self, item, partition_key):
        if self.items.pop((partition_key, item), None) is None:
            raise exceptions.CosmosResourceNotFoundError(message="not found")

    def query_items(self, query, parameters, partition_key=None):
        params = {p["name"]: p["value"] for p in parameters}
        if partition_key is None:
            self.cross_partition_queries += 1
        docs = [dict(d) for (pk, _), d in self.items.items() if partition_key is None or pk == partition_key]
        for name, field in self.PARAM_FIELDS.items():
            if name in params:
                docs = [d for d in docs if d.get(field) == params[name]]
        for kind in ("conversation", "message"):
            if f"c.type = '{kind}'" in query:
                docs = [d for d in docs if d["type"] == kind]
        if "ORDER BY c.updatedAt DESC" in query:
            docs.sort(key=lambda d: d["updatedAt"], reverse=True)
        if "ORDER BY c.createdAt ASC" in query:
            docs.sort(key=lambda d: d["createdAt"])
        if "@offset" in params:
            docs = docs[params["@offset"] : params["@offset"] + params["@limit"]]

        async def gen():
            for d in docs:
                yield d

        return gen()


@pytest.fixture(params=["/userId", "/conversation_id"])
def history(request):
    return CosmosConversationClient(FakeContainer(request.param))


async def test_full_conversation_flow(history):
    ok, message = await history.ensure()
    assert ok and history.container.pk_path in message

    conversation = await history.create_conversation("u1", title="ลาพักร้อน")
    cid = conversation["id"]
    await history.create_message("m1", cid, "u1", {"role": "user", "content": "ลาได้กี่วัน"})
    await history.create_message("m2", cid, "u1", {"role": "assistant", "content": "10 วัน"})

    listed = await history.get_conversations("u1")
    assert [c["id"] for c in listed] == [cid]
    assert [m["role"] for m in await history.get_messages("u1", cid)] == ["user", "assistant"]

    updated = await history.update_message_feedback("u1", "m2", "positive")
    assert updated["feedback"] == "positive"

    assert await history.delete_messages(cid, "u1") == 2
    await history.delete_conversation("u1", cid)
    assert await history.get_conversations("u1") == []


async def test_other_users_cannot_touch_a_conversation(history):
    cid = (await history.create_conversation("owner"))["id"]
    await history.create_message("m1", cid, "owner", {"role": "user", "content": "x"})

    assert await history.get_conversation("intruder", cid) is None
    assert await history.create_message("m2", cid, "intruder", {"role": "user", "content": "y"}) is None
    assert await history.get_messages("intruder", cid) == []
    assert await history.update_message_feedback("intruder", "m1", "negative") is None
    await history.delete_conversation("intruder", cid)
    assert await history.get_conversation("owner", cid) is not None


async def test_unsupported_partition_key_is_reported():
    ok, message = await CosmosConversationClient(FakeContainer("/tenant")).ensure()
    assert not ok and "/tenant" in message
