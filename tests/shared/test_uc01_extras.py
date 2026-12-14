"""APIs the UC01 prototype screens need: pinning, chat search with a total, GET /me, upcoming task runs."""

from datetime import datetime, timedelta

from tests.shared.test_tasks import NEW_TASK, make_app


async def test_pin_and_unpin_keeps_the_place_and_filters_the_list():
    app, svc, _ = make_app()
    async with app.test_app():
        client = app.test_client()
        older = await svc.history.create_conversation("dev-user", "เกณฑ์รับรู้ค่าใช้จ่ายค้างจ่าย")
        newer = await svc.history.create_conversation("dev-user", "อัตราหักภาษี ณ ที่จ่าย")

        pinned = await (await client.post("/history/pin", json={"conversation_id": older["id"], "pinned": True})).get_json()
        assert pinned["pinned"] is True and pinned["pinnedAt"] and pinned["updatedAt"] == older["updatedAt"]
        everything = await (await client.get("/history/list")).get_json()
        assert [c["id"] for c in everything] == [newer["id"], older["id"]]  # pinning does not move it up
        assert [c["id"] for c in await (await client.get("/history/list?pinned=true")).get_json()] == [older["id"]]
        assert [c["id"] for c in await (await client.get("/history/list?pinned=false")).get_json()] == [newer["id"]]

        unpinned = await (await client.post("/history/pin", json={"conversation_id": older["id"], "pinned": False})).get_json()
        assert "pinned" not in unpinned and "pinnedAt" not in unpinned
        assert (await (await client.get("/history/list?pinned=true")).get_json()) == []

        assert (await client.post("/history/pin", json={"conversation_id": older["id"], "pinned": "yes"})).status_code == 400
        assert (await client.post("/history/pin", json={"conversation_id": "missing", "pinned": True})).status_code == 404
        assert (await client.get("/history/list?pinned=maybe")).status_code == 400


async def test_list_search_limit_and_total_count():
    app, svc, _ = make_app()
    async with app.test_app():
        client = app.test_client()
        for title in ("ค่าไฟงวดใหม่", "TFRS 16 สัญญาเช่า", "ค่าไฟย้อนหลัง", "ภาษีหัก ณ ที่จ่าย"):
            await svc.history.create_conversation("dev-user", title)
        await svc.history.create_conversation("someone-else", "ค่าไฟของคนอื่น")

        response = await client.get("/history/list", query_string={"q": "ค่าไฟ"})
        assert [c["title"] for c in await response.get_json()] == ["ค่าไฟย้อนหลัง", "ค่าไฟงวดใหม่"]
        assert response.headers["X-Total-Count"] == "2"
        response = await client.get("/history/list?q=tfrs")  # case ignored
        assert [c["title"] for c in await response.get_json()] == ["TFRS 16 สัญญาเช่า"]

        page = await client.get("/history/list?limit=3&offset=3")
        assert len(await page.get_json()) == 1 and page.headers["X-Total-Count"] == "4"
        for bad in ("limit=0", "limit=101", "offset=-1", "limit=x"):
            assert (await client.get(f"/history/list?{bad}")).status_code == 400, bad


async def test_me_tells_the_pages_who_the_user_is_and_what_they_may_use():
    app, svc, _ = make_app()
    async with app.test_app():
        client = app.test_client()
        me = await (await client.get("/me")).get_json()
        assert me["display_name"] == "Dev User" and me["email"] == "dev.user@example.com"
        assert me["uc"] == "UC-02" and me["department"] and me["has_access"] is True
        assert me["visible_scopes"] and set(me["scope_roles"]) == set(me["visible_scopes"])
        assert me["roles"] == sorted({r for codes in me["scope_roles"].values() for r in codes})
        assert me["features"] == {"history": True, "tasks": True}

    app, svc, _ = make_app(dev_department_code="99990000", tasks_enabled=False)
    async with app.test_app():
        me = await (await app.test_client().get("/me")).get_json()
        assert me["has_access"] is False and me["visible_scopes"] == [] and me["features"]["tasks"] is False


async def test_task_detail_lists_the_next_three_runs_after_a_skip_and_none_when_paused():
    app, svc, _ = make_app()
    async with app.test_app():
        client = app.test_client()
        task = await (await client.post("/tasks", json=NEW_TASK)).get_json()
        detail = await (await client.get(f"/tasks/{task['id']}")).get_json()
        runs = detail["next_runs"]
        assert len(runs) == 3 and runs[0]["at"] == detail["next_run_at"] and runs[0]["text"] == detail["next_run_text"]
        times = [datetime.fromisoformat(r["at"]) for r in runs]
        assert [b - a for a, b in zip(times, times[1:])] == [timedelta(days=7)] * 2  # weekly, Monday 08:00

        await client.post(f"/tasks/{task['id']}/skip")
        after_skip = (await (await client.get(f"/tasks/{task['id']}")).get_json())["next_runs"]
        assert [r["at"] for r in after_skip[:2]] == [r["at"] for r in runs[1:]]

        await client.post(f"/tasks/{task['id']}/pause")
        assert (await (await client.get(f"/tasks/{task['id']}")).get_json())["next_runs"] == []
