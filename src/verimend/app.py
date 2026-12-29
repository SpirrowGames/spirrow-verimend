"""FastAPI application for the Verimend service (docs/design.md section 7).

Every route is a read: ``/health`` for service_health, ``/runs/latest`` and
``/runs/{id}`` for the run status, ``/attention`` for what needs a person
(M4 (c2), ``verimend.ops.attention``; read by Magickit's やること board). No route starts a run
(tests/test_status_api.py::test_every_route_is_a_read); in production runs
start only from systemd (the timer, or ``systemctl start spirrow-verimend``).
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from verimend import __version__
from verimend.ops.attention import attention, read_runs
from verimend.ops.status import NoDatabase, open_readonly, read_run
from verimend.selection.guard import halt_episodes, merge_halt_episodes
from verimend.settings import Settings, get_settings


class HealthResponse(BaseModel):
    """Payload of ``GET /health``, polled by the platform service_health check."""

    status: str
    service: str
    version: str


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the ASGI application."""
    settings = settings or get_settings()
    app = FastAPI(title="Verimend", version=__version__)
    app.state.settings = settings

    @app.get("/health", response_model=HealthResponse)
    def health() -> HealthResponse:
        return HealthResponse(status="ok", service="verimend", version=__version__)

    def _run(run_id: int | None) -> dict[str, Any]:
        try:
            conn = open_readonly(settings.db_path)
        except NoDatabase:
            raise HTTPException(status_code=404, detail="no run recorded") from None
        try:
            run = read_run(conn, run_id)
        finally:
            conn.close()
        if run is None:
            raise HTTPException(status_code=404, detail="no run recorded" if run_id is None else f"no run {run_id}")
        return run

    @app.get("/runs/latest")
    def latest_run() -> dict[str, Any]:
        return _run(None)

    @app.get("/runs/{run_id}")
    def one_run(run_id: int) -> dict[str, Any]:
        return _run(run_id)

    @app.get("/attention")
    def attention_now(closed_since: str | None = None) -> dict[str, Any]:
        """Open episodes, closed ones with ``closed_at >= closed_since``, and the ``stuck`` / ``stale`` notices.

        ``closed_since`` must carry an offset; anything else is 422
        (tests/test_attention.py::test_closed_since_must_be_an_aware_time). A missing
        database is 404 like ``/runs/latest``, so a wrong path is never read as "no runs".
        """
        since = None
        if closed_since is not None:
            try:
                since = datetime.fromisoformat(closed_since)
            except ValueError:
                raise HTTPException(status_code=422, detail="closed_since is not an ISO 8601 time") from None
            if since.tzinfo is None:
                raise HTTPException(status_code=422, detail="closed_since needs a UTC offset")
        try:
            conn = open_readonly(settings.db_path)
        except NoDatabase:
            raise HTTPException(status_code=404, detail="no run recorded") from None
        try:
            runs = read_runs(conn)
            halts = halt_episodes(conn)
        finally:
            conn.close()
        body = attention(
            runs,
            now=datetime.now(timezone.utc),
            stuck_after_h=settings.status_stuck_after_h,
            stale_after_h=settings.status_stale_after_h,
            closed_since=since,
        )
        # A naysayer halt is an open episode (T-verimend-simple-llm-patrol msg-1149), so the board
        # shows it as a card (tests/test_naysayer_guard.py::test_attention_route_carries_open_halt).
        return merge_halt_episodes(body, halts, since)

    return app


app = create_app()
