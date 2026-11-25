"""The application factory."""

from fastapi import FastAPI

from till_server import admin, api
from till_server.admin import pages as admin_pages
from till_server.admin import reports as admin_reports
from till_server.config import Settings
from till_server.db import Database


def create_app(settings: Settings) -> FastAPI:
    """Build the server for these settings; the database is migrated right here."""
    db = Database(settings.db_path)
    db.migrate()

    app = FastAPI(title="Hackspace Till server", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.settings = settings
    app.state.db = db

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    api.install(app)
    admin.install(app, settings)
    app.include_router(admin_pages.router)
    app.include_router(admin_reports.router)
    return app
