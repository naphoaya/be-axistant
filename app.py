"""AXISTant backend (BFF) for one UC.

APP_UC picks the UC that runs (uc01_chat, uc02_report or uc03_validator). Every UC serves the routes
in backend/shared/routes.py and adds its own blueprint. The request and response format of
/conversation and /history/* follows the previous backend, so the existing front end can call
it without changes.
"""

from __future__ import annotations

from backend.shared.settings import get_settings

if get_settings().use_system_truststore:
    # Must run before aiohttp and httpx are imported: they build their SSL contexts at import time.
    import truststore  # in requirements-dev.txt, local use only

    truststore.inject_into_ssl()

import asyncio  # noqa: E402
import importlib
import logging
import sys
from pathlib import Path

from quart import Quart, jsonify, redirect, send_file
from quart_cors import cors

from backend.shared.acl import scope_order
from backend.shared.routes import bp as shared_bp
from backend.shared.routes import DEV_SCOPE_HEADER, current_user, dev_header
from backend.shared.services import Services
from backend.shared.tasks.routes import bp as tasks_bp
from backend.shared.tasks.runner import Scheduler, TaskRunner
from backend.shared.tasks.store import CosmosTaskStore
from backend.shared.settings import Settings

logger = logging.getLogger("axistant")
ROOT = Path(__file__).resolve().parent
# Not copied into the Docker image, so the pages answer 404 there even when enabled
DEV_UI_FILE = ROOT / "devui" / "index.html"
API_DOCS_FILE = ROOT / "devui" / "swagger.html"
OPENAPI_FILE = ROOT / "docs" / "openapi.yaml"
QA_DIR = ROOT / "scripts" / "qa_eval"
QA_RESULTS = ROOT / "qa_results"


async def dev_file(path: Path, mimetype: str, missing: str):
    if not path.is_file():
        return jsonify({"error": missing}), 404
    response = await send_file(path, mimetype=mimetype)
    response.headers["Cache-Control"] = "no-store"
    return response


def mount_qa_dashboard(app: Quart, password: str) -> None:
    """Serves the Q&A test page read-only at /qa: its own Quart app, reached through app.asgi_app."""
    if not (QA_DIR / "qa_server.py").is_file():
        logger.warning("QA_DASHBOARD_PASSWORD is set but scripts/qa_eval is not in this build")
        return
    sys.path.insert(0, str(QA_DIR))
    import qa_server

    qa_app = qa_server.create_app(QA_RESULTS, QA_DIR / "config.json", read_only=True, password=password)

    @app.get("/qa")
    async def qa_dashboard():
        return redirect("/qa/")  # the page finds its API from the folder it is served from

    outer = app.asgi_app

    async def asgi_app(scope, receive, send):
        if scope["type"] == "http" and scope["path"].startswith("/qa/"):
            # Quart removes root_path from the path, so the page's routes stay "/", "/api/..."
            await qa_app(dict(scope, root_path=scope.get("root_path", "") + "/qa"), receive, send)
        else:
            await outer(scope, receive, send)

    app.asgi_app = asgi_app


def load_uc(name: str):
    """Imports backend/<name>/routes.py (blueprint `bp`) and backend/<name>/services.py (`build_services`)."""
    try:
        return (
            importlib.import_module(f"backend.{name}.routes"),
            importlib.import_module(f"backend.{name}.services"),
        )
    except ModuleNotFoundError as exc:
        if exc.name and exc.name.startswith(f"backend.{name}"):
            raise RuntimeError(f"APP_UC={name} is not implemented yet") from exc
        raise


def create_app(settings: Settings | None = None, prebuilt: Services | None = None) -> Quart:
    settings = settings or get_settings()
    logging.basicConfig(level=settings.log_level)
    # The Azure SDKs log the headers of every request at INFO; the scheduler queries Cosmos DB every minute
    for name in ("azure.core.pipeline.policies.http_logging_policy", "azure.cosmos._cosmos_http_logging_policy"):
        logging.getLogger(name).setLevel(logging.WARNING)
    routes, uc_services = load_uc(settings.app_uc)
    app = Quart(__name__)
    if settings.cors_origins:
        # Content-Disposition carries the file name of /content downloads
        # X-Total-Count carries the count of /history/list
        app = cors(app, allow_origin=settings.cors_origins, expose_headers=["Content-Disposition", "X-Total-Count"])
    app.register_blueprint(shared_bp)
    app.register_blueprint(routes.bp)
    if settings.tasks_enabled:
        app.register_blueprint(tasks_bp)

    if settings.dev_ui_enabled and settings.is_production:
        logger.warning("DEV_UI_ENABLED is ignored when APP_ENV is production")  # /dev, /docs and /openapi.yaml
    elif settings.dev_ui_enabled:

        @app.get("/dev")
        async def dev_ui():
            return await dev_file(DEV_UI_FILE, "text/html", "The test page is not included in this build")

        @app.get("/docs")
        async def api_docs():
            """Swagger UI for docs/openapi.yaml."""
            return await dev_file(API_DOCS_FILE, "text/html", "The API docs page is not included in this build")

        @app.get("/openapi.yaml")
        async def openapi_spec():
            return await dev_file(OPENAPI_FILE, "application/yaml", "The OpenAPI file is not included in this build")

        @app.get("/dev/access")
        async def dev_access():
            """Who the test page acts as, and the departments and scopes it can switch to with the
            X-Dev-Department and X-Dev-Scope headers (read only where the test page is served)."""
            svc = app.config["SERVICES"]
            user = await current_user(dev_scope=False)
            rows = await svc.acl_store.scope_departments(svc.settings.uc_code)
            departments = [
                {
                    "dept_code": d["dept_code"],
                    "code": str(d["code_prefix"]),
                    "scopes": sorted({r["scope_code"] for r in rows if r.get("dept_code") == d["dept_code"]}, key=scope_order),
                }
                for d in await svc.acl_store.departments()
                if d.get("code_prefix")
            ]
            return jsonify(
                {
                    "uc": svc.settings.uc_code,
                    "department": user.department,
                    "department_code": user.department_code,
                    "visible_scopes": sorted(user.visible_scopes, key=scope_order),
                    "scope": dev_header(DEV_SCOPE_HEADER),
                    "departments": departments,
                }
            )

    if settings.qa_dashboard_password and settings.is_production:
        logger.warning("QA_DASHBOARD_PASSWORD is ignored when APP_ENV is production")
    elif settings.qa_dashboard_password:
        mount_qa_dashboard(app, settings.qa_dashboard_password.get_secret_value())

    @app.before_serving
    async def startup():
        svc = prebuilt or await uc_services.build_services(settings)
        app.config["SERVICES"] = svc
        if settings.tasks_enabled and svc.tasks is None and svc.history is not None:
            svc.tasks = TaskRunner(svc, CosmosTaskStore(svc.history.container))
        if settings.tasks_enabled and settings.scheduler_enabled and svc.tasks is not None:
            app.config["SCHEDULER"] = asyncio.create_task(Scheduler(svc.tasks).loop())

    @app.after_serving
    async def shutdown():
        scheduler = app.config.pop("SCHEDULER", None)
        if scheduler is not None:
            scheduler.cancel()
        svc = app.config.get("SERVICES")
        if svc is not None and prebuilt is None:
            await svc.close()

    return app


if __name__ == "__main__":
    create_app().run(port=50505)
