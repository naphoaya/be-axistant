"""GET /activity/recent: the home page's recent activity (กิจกรรมล่าสุด)."""

from datetime import UTC, datetime, timedelta

from tests.shared.test_tasks import NEW_TASK, StubOrchestrator, make_app


def ago(**delta) -> str:
    return (datetime.now(UTC) - timedelta(**delta)).isoformat()


async def test_chats_runs_and_task_changes_newest_first_in_the_prototype_shape():
    orchestrator = StubOrchestrator()
    app, svc, container = make_app(orchestrator)
    async with app.test_app():
        client = app.test_client()
        chat = await svc.history.create_conversation("dev-user", "ระเบียบการเบิกค่าเดินทางมีเงื่อนไขอะไรบ้าง")
        task = await (await client.post("/tasks", json=NEW_TASK)).get_json()
        await client.post(f"/tasks/{task['id']}/run")
        await svc.tasks.wait()
        await client.post(f"/tasks/{task['id']}/pause")

        result = await (await client.get("/activity/recent")).get_json()
        assert result["uc"] == "UC02" and result["days"] == 7 and result["total"] == len(result["items"])
        items = result["items"]
        assert [i["at"] for i in items] == sorted((i["at"] for i in items), reverse=True)
        kinds = [(i["type"], i["title"]["th"]) for i in items]
        assert ("chat", "ถาม: ระเบียบการเบิกค่าเดินทางมีเงื่อนไขอะไรบ้าง") in kinds
        assert ("task_run", f"งานตั้งเวลา {NEW_TASK['name']} ทำงานสำเร็จ (สั่งรันเอง)") in kinds
        assert ("task", f"งานตั้งเวลา {NEW_TASK['name']}: สร้างงาน") in kinds
        assert ("task", f"งานตั้งเวลา {NEW_TASK['name']}: พักงาน") in kinds
        assert not any(i["title"]["th"].endswith(": ทำงานสำเร็จ") for i in items)  # the run is listed once
        # the task's own conversation is not listed as a chat: its run is
        assert [i["conversation_id"] for i in items if i["type"] == "chat"] == [chat["id"]]

        run = next(i for i in items if i["type"] == "task_run")
        assert set(run) >= {"id", "uc", "title", "user", "ref", "at", "status", "href", "at_text", "status_text"}
        assert run["status"] == "success" and run["status_text"] == "สำเร็จ" and run["user"] == "Dev User"
        assert run["ref"].startswith("TR-") and run["href"] == f"#/knowledge/tasks/{task['id']}"
        assert run["at"].endswith("Z") and run["at_text"].endswith(" น.") and " เวลา " in run["at_text"]
        first = next(i for i in items if i["type"] == "chat")
        assert first["status"] == "general" and first["href"] == f"#/knowledge/chat/{chat['id']}"
        assert first["title"]["en"].startswith("Asked: ")


async def test_a_failed_scheduled_run_needs_review_and_is_done_by_the_system():
    app, svc, container = make_app()
    async with app.test_app():
        client = app.test_client()
        task = await (await client.post("/tasks", json=NEW_TASK)).get_json()
        await svc.tasks.store.create_run(
            {"id": "TR-FAILED0001", "type": "task_run", "userId": "dev-user", "task_id": task["id"], "conversation_id": task["id"],
             "trigger": "schedule", "status": "failed", "started_at": ago(hours=2), "finished_at": ago(hours=2),
             "error": "ไม่มีสิทธิ์ใช้ข้อมูลในระบบนี้ จึงทำงานรอบนี้ไม่ได้", "notify": True, "read": False}
        )
        items = (await (await client.get("/activity/recent")).get_json())["items"]
        failed = next(i for i in items if i["ref"] == "TR-FAILED0001")
        assert failed["status"] == "review" and failed["status_text"] == "ต้องตรวจสอบ" and failed["user"] == "ระบบ"
        assert failed["title"]["th"] == f"งานตั้งเวลา {NEW_TASK['name']} ทำงานไม่สำเร็จ" and "ไม่มีสิทธิ์" in failed["detail"]


async def test_days_window_search_limit_and_bad_values():
    app, svc, container = make_app()
    async with app.test_app():
        client = app.test_client()
        recent = await svc.history.create_conversation("dev-user", "ค่าไฟงวดใหม่")
        old = await svc.history.create_conversation("dev-user", "ภาษีหัก ณ ที่จ่าย")
        stored = await svc.history.get_conversation("dev-user", old["id"])
        stored["updatedAt"] = ago(days=20)
        await svc.history.upsert_conversation(stored)
        await svc.history.create_conversation("someone-else", "ค่าไฟของคนอื่น")

        week = (await (await client.get("/activity/recent")).get_json())["items"]
        assert [i["ref"] for i in week] == [recent["id"]]
        month = (await (await client.get("/activity/recent?days=30")).get_json())["items"]
        assert [i["ref"] for i in month] == [recent["id"], old["id"]]
        found = (await (await client.get("/activity/recent", query_string={"days": 30, "q": "ภาษี"})).get_json())["items"]
        assert [i["ref"] for i in found] == [old["id"]]
        assert (await (await client.get(f"/activity/recent?q={recent['id'][:8].upper()}")).get_json())["total"] == 1
        assert (await (await client.get("/activity/recent?q=dev%20user")).get_json())["total"] == 1  # user name, case ignored
        limited = await (await client.get("/activity/recent?days=30&limit=1")).get_json()
        assert limited["total"] == 2 and len(limited["items"]) == 1
        for bad in ("days=0", "days=91", "days=abc", "limit=0", "limit=201"):
            assert (await client.get(f"/activity/recent?{bad}")).status_code == 400, bad


async def test_a_task_conversation_made_before_task_id_is_not_a_chat():
    app, svc, container = make_app()
    async with app.test_app():
        client = app.test_client()
        task = await (await client.post("/tasks", json=NEW_TASK)).get_json()
        old = await svc.history.create_conversation("dev-user", f"งานตั้งเวลา: {task['name']}")
        stored = await svc.tasks.store.get_task("dev-user", task["id"])
        stored["chat_conversation_id"] = old["id"]
        await svc.tasks.store.replace_task(stored)
        items = (await (await client.get("/activity/recent")).get_json())["items"]
        assert [i for i in items if i["type"] == "chat"] == []
        assert all(i["conversation_id"] == old["id"] for i in items if i["type"] == "task")


async def test_deleted_tasks_still_show_what_happened_and_tasks_can_be_off():
    app, svc, container = make_app()
    async with app.test_app():
        client = app.test_client()
        task = await (await client.post("/tasks", json=NEW_TASK)).get_json()
        await client.delete(f"/tasks/{task['id']}")
        titles = [i["title"]["th"] for i in (await (await client.get("/activity/recent")).get_json())["items"]]
        assert f"งานตั้งเวลา {NEW_TASK['name']}: ลบงาน" in titles

    app, svc, container = make_app(tasks_enabled=False)
    async with app.test_app():
        client = app.test_client()
        await svc.history.create_conversation("dev-user", "ค่าไฟ")
        result = await (await client.get("/activity/recent")).get_json()
        assert [i["type"] for i in result["items"]] == ["chat"]
