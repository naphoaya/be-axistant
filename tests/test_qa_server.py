"""scripts/qa_eval/qa_server.py: the web page of the Q&A test."""

import asyncio
import json
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parents[1] / "scripts" / "qa_eval"
sys.path.insert(0, str(HERE))
import qa_server  # noqa: E402

RUN = "2026-12-07 รอบแรก"
QUESTION = {
    "sheet": "MVP UC01-6 บผญ.", "row": 4, "department": "บผญ", "scope": "UC-01-6", "no": "1", "req": "",
    "topic": "GBS", "question": "พนักงาน BPS มีกี่คน", "expected": "107 คน", "doc": "FD บผญ.", "page": "",
    "link": "", "source": "", "remark": "", "links": [],
}


@pytest.fixture
def out(tmp_path):
    folder = tmp_path / "qa_results" / RUN
    folder.mkdir(parents=True)
    k = "MVP UC01-6 บผญ.|4"
    files = {
        "questions.json": {"source": "qa.xlsx", "prefix": "MVP", "extracted_at": "2026-12-07T10:00:00",
                           "questions": [QUESTION, {**QUESTION, "row": 5, "question": "แล้วฝ่าย บรญ. ล่ะ"}]},
        "answers.json": {k: {"answer": "107 คน", "tested_at": "2026-12-07T10:05:00", "seconds": 12.5,
                             "citations": [{"title": "FD บผญ.", "filepath": "a/FD บผญ..pdf", "content": "long text"}]}},
        "grades.json": {k: {"verdict": "Passed", "source": "match", "answer_tested_at": "2026-12-07T10:05:00"}},
    }
    for name, data in files.items():
        (folder / name).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    (tmp_path / "qa_results" / "empty").mkdir()  # not a run: no questions.json
    return tmp_path / "qa_results"


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"workbook": "qa.xlsx", "sheet_prefix": "MVP"}), encoding="utf-8")
    return path


async def test_state_lists_the_runs_with_their_progress(out, config):
    client = qa_server.create_app(out, config).test_client()
    state = await (await client.get("/api/state")).get_json()
    [run] = state["runs"]
    assert (run["name"], run["questions"], run["answered"], run["graded"]) == (RUN, 2, 1, 1)
    assert run["verdicts"]["Passed"] == 1
    assert state["job"] is None and state["defaults"]["prefix"] == "MVP"


async def test_run_detail_joins_questions_answers_and_grades(out, config):
    client = qa_server.create_app(out, config).test_client()
    response = await client.get(f"/api/runs/{RUN}")
    detail = await response.get_json()
    first, second = detail["rows"]
    assert (first["verdict"], first["graded_current"], first["answer"]) == ("Passed", True, "107 คน")
    assert (first["partial_kind"], first["grader_verdict"]) == ("", "Passed")
    assert detail["partial_kinds"]["source"] == "ตอบถูก citation ผิด"
    assert first["citations"] == [{"title": "FD บผญ.", "filepath": "a/FD บผญ..pdf", "page": None, "sheet": None,
                                   "cell": None, "url": None}]  # without the chunk text
    assert (second["answer"], second["verdict"]) == (None, None)
    assert detail["sheets"] == [{"sheet": "MVP UC01-6 บผญ.", "scope": "UC-01-6", "count": 2}]


@pytest.mark.parametrize("path", ["/api/runs/empty", "/api/runs/..", "/api/runs/nothing"])
async def test_unknown_runs_are_not_found(out, config, path):
    assert (await qa_server.create_app(out, config).test_client().get(path)).status_code == 404


async def test_a_job_needs_a_known_step(out, config):
    client = qa_server.create_app(out, config).test_client()
    response = await client.post(f"/api/runs/{RUN}/jobs", json={"steps": ["extract", "rm"]})
    assert response.status_code == 400


async def test_only_report_workbooks_can_be_downloaded(out, config):
    client = qa_server.create_app(out, config).test_client()
    assert (await client.get(f"/api/runs/{RUN}/files/answers.json")).status_code == 404
    assert (await client.get(f"/api/runs/{RUN}/files/..%2F..%2Fconfig.json")).status_code == 404


async def test_a_new_run_needs_an_existing_workbook(out, config):
    client = qa_server.create_app(out, config).test_client()
    response = await client.post("/api/runs", form={"name": "x", "workbook": str(out / "missing.xlsx")})
    assert response.status_code == 400
    response = await client.post("/api/runs", form={"name": RUN, "workbook": str(config)})
    assert response.status_code == 400  # the run exists


async def test_report_job_runs_the_step_and_keeps_its_log(out, config):
    app = qa_server.create_app(out, config)
    async with app.test_app() as test_app:
        client = test_app.test_client()
        started = await (await client.post(f"/api/runs/{RUN}/jobs", json={"steps": ["report"]})).get_json()
        assert started["status"] == "running"
        busy = await client.post(f"/api/runs/{RUN}/jobs", json={"steps": ["report"]})
        assert busy.status_code == 409  # one job at a time
        for _ in range(240):
            job = await (await client.get("/api/job")).get_json()
            if job["status"] != "running":
                break
            await asyncio.sleep(0.25)
    assert job["status"] == "done", job["log"]
    assert any("1 questions, 1 graded" in line for line in job["log"])
    assert (out / RUN / "Q&A test result 2026-12-07.xlsx").is_file()
    assert "report" in (out / RUN / "log.txt").read_text(encoding="utf-8")


async def test_the_read_only_copy_runs_no_step(out, config):
    client = qa_server.create_app(out, config, read_only=True).test_client()
    state = await (await client.get("/api/state")).get_json()
    assert state["read_only"] is True and state["defaults"]["workbook"] == ""  # no path of the server
    for path, body in [(f"/api/runs/{RUN}/jobs", {"steps": ["report"]}), ("/api/job/stop", {}), ("/api/runs", {})]:
        response = await client.post(path, json=body)
        assert response.status_code == 403, path
    assert (await client.get(f"/api/runs/{RUN}")).status_code == 200


async def test_the_password_guards_the_page_and_the_api(out, config, monkeypatch):
    monkeypatch.setattr(qa_server, "LOGIN_DELAY", 0)
    client = qa_server.create_app(out, config, read_only=True, password="s3cret-pass").test_client()
    page = await client.get("/")
    assert page.status_code == 200 and 'type="password"' in await page.get_data(as_text=True)
    assert (await client.get("/api/state")).status_code == 401
    assert (await client.get(f"/api/runs/{RUN}/files/x.xlsx")).status_code == 401
    assert (await client.post("/login", form={"password": "nope"})).status_code == 401
    signed_in = await client.post("/login", form={"password": "s3cret-pass"})
    assert signed_in.status_code == 302 and signed_in.headers["Location"] == "./"
    assert "HttpOnly" in signed_in.headers["Set-Cookie"]
    assert (await client.get("/api/state")).status_code == 200  # the test client keeps the cookie


def test_the_session_cookie_expires_and_cannot_be_forged():
    value = qa_server.session_value("pw", 2000)
    assert qa_server.valid_session("pw", value, now=1000)
    assert not qa_server.valid_session("pw", value, now=2000)  # expired
    assert not qa_server.valid_session("other", value, now=1000)  # password changed
    assert not qa_server.valid_session("pw", "2000.abc", now=1000)
    assert not qa_server.valid_session("pw", None, now=1000)
    later = qa_server.session_value("pw", 1000 + qa_server.SESSION_SECONDS + 60)
    assert not qa_server.valid_session("pw", later, now=1000)  # longer than a session lasts
