"""The GET-only status API: /runs/latest and /runs/{id} (M4)."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from verimend.app import create_app
from verimend.db import connection, migrate
from verimend.db.migrate import MIGRATIONS_DIR
from verimend.ops.liveness import ALIVE, DEAD, NOT_APPLICABLE, UNKNOWN
from verimend.ops.status import read_run, summarize
from verimend.settings import Settings


def _client(db: Path) -> TestClient:
    return TestClient(create_app(Settings(db_path=db)))


def _insert(db: Path, status: str, *, stats=None, identity=("boot", 1, 2), finished=None) -> int:
    with connection(db) as conn:
        run_id = conn.execute(
            "INSERT INTO crawl_run (started_at, finished_at, status, stats_json) VALUES (?, ?, ?, ?)",
            ("2026-12-05T00:00:00+00:00", finished, status, json.dumps(stats) if stats is not None else None),
        ).lastrowid
        if identity is not None:
            conn.execute(
                "INSERT INTO crawl_run_process (run_id, boot_id, pid, pid_starttime) VALUES (?, ?, ?, ?)",
                (run_id, *identity),
            )
    return run_id


def test_status_api_does_not_create_a_missing_database(tmp_path: Path) -> None:
    db = tmp_path / "absent" / "v.sqlite3"
    with _client(db) as client:
        assert client.get("/runs/latest").status_code == 404
        assert client.get("/runs/1").status_code == 404
    assert not db.exists()
    assert not db.parent.exists()


def test_latest_on_an_empty_database_is_404(tmp_path: Path) -> None:
    db = tmp_path / "v.sqlite3"
    migrate(db)
    with _client(db) as client:
        assert client.get("/runs/latest").status_code == 404


def test_latest_and_by_id(tmp_path: Path) -> None:
    db = tmp_path / "v.sqlite3"
    migrate(db)
    first = _insert(db, "succeeded", stats={"targets": {"a/b": {}}, "mend": {"prs": [1, 2], "mode": "dry_run"}},
                    finished="2026-12-05T01:00:00+00:00")
    second = _insert(db, "partial", stats={"targets": {}}, finished="2026-12-05T02:00:00+00:00")
    with _client(db) as client:
        latest = client.get("/runs/latest").json()
        one = client.get(f"/runs/{first}").json()
        assert client.get("/runs/999").status_code == 404
        assert client.post("/runs").status_code in (404, 405)  # no route starts a run
    assert latest["id"] == second and latest["status"] == "partial"
    assert latest["liveness"] == NOT_APPLICABLE and latest["abandoned"] is False
    assert one == {
        "id": first,
        "status": "succeeded",
        "liveness": NOT_APPLICABLE,
        "abandoned": False,
        "started_at": "2026-12-05T00:00:00+00:00",
        "finished_at": "2026-12-05T01:00:00+00:00",
        "process": {"boot_id": "boot", "pid": 1, "pid_starttime": 2},
        "stats_summary": {"targets": {"a/b": 0}, "mend": {"prs": 2, "mode": "dry_run"}},
        "escalation": None,
        "attention": {"needed": False, "reasons": []},
    }


@pytest.mark.parametrize("run_id", [2**63, -(2**63) - 1, 10**30])
def test_an_id_outside_sqlite_integer_range_is_404(tmp_path: Path, run_id: int) -> None:
    db = tmp_path / "v.sqlite3"
    migrate(db)
    _insert(db, "succeeded", stats=None, finished="2026-12-05T01:00:00+00:00")
    with _client(db) as client:
        response = client.get(f"/runs/{run_id}")
    assert response.status_code == 404


@pytest.mark.parametrize("run_id", [2**63 - 1, -(2**63)])
def test_a_row_at_the_sqlite_integer_bounds_is_returned(tmp_path: Path, run_id: int) -> None:
    db = tmp_path / "v.sqlite3"
    migrate(db)
    with connection(db) as conn:
        conn.execute(
            "INSERT INTO crawl_run (id, started_at, status) VALUES (?, ?, ?)",
            (run_id, "2026-12-05T00:00:00+00:00", "succeeded"),
        )
    with _client(db) as client:
        response = client.get(f"/runs/{run_id}")
    assert response.status_code == 200
    assert response.json()["id"] == run_id


@pytest.mark.parametrize(
    ("status", "alive", "abandoned"),
    [
        ("running", DEAD, True),
        ("running", UNKNOWN, False),
        ("running", ALIVE, False),
        ("succeeded", NOT_APPLICABLE, False),
    ],
)
def test_abandoned_only_when_running_and_dead(tmp_path: Path, status: str, alive: str, abandoned: bool) -> None:
    db = tmp_path / "v.sqlite3"
    migrate(db)
    run_id = _insert(db, status)
    with connection(db) as conn:
        run = read_run(conn, run_id, judge=lambda s, i: alive)
    assert run["status"] == status  # the stored status is reported untouched
    assert run["liveness"] == alive
    assert run["abandoned"] is abandoned


def test_a_running_row_without_identity_is_unknown(tmp_path: Path) -> None:
    db = tmp_path / "v.sqlite3"
    migrate(db)
    run_id = _insert(db, "running", identity=None)
    with _client(db) as client:
        run = client.get(f"/runs/{run_id}").json()
    assert (run["liveness"], run["abandoned"], run["process"]) == (UNKNOWN, False, None)


def test_a_running_row_from_before_migration_0005_is_unknown_before_and_after_it(tmp_path: Path) -> None:
    db = tmp_path / "v.sqlite3"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE schema_migration (version TEXT PRIMARY KEY, applied_at TEXT NOT NULL)")
    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        if path.stem < "0005":
            conn.executescript(path.read_text(encoding="utf-8"))
            conn.execute("INSERT INTO schema_migration VALUES (?, 'x')", (path.stem,))
    conn.execute("INSERT INTO crawl_run (started_at, status) VALUES ('2026-12-01T00:00:00+00:00', 'running')")
    conn.commit()
    conn.close()

    with _client(db) as client:
        before = client.get("/runs/latest").json()
    # 0005 and every later migration apply in the same call, in order
    expected = sorted(p.stem for p in MIGRATIONS_DIR.glob("*.sql") if p.stem >= "0005")
    assert expected[0] == "0005_crawl_run_process"
    assert migrate(db) == expected
    with _client(db) as client:
        after = client.get("/runs/latest").json()
    for run in (before, after):
        assert (run["status"], run["liveness"], run["abandoned"]) == ("running", UNKNOWN, False)


def test_summarize_is_bounded() -> None:
    assert summarize(None) is None
    assert summarize({"a": 1, "b": [1, 2, 3], "c": {"d": {"e": 1}, "f": "x"}}) == {"a": 1, "b": 3, "c": {"d": 1, "f": "x"}}


def test_every_route_is_a_read() -> None:
    """M4 has no endpoint that starts or changes anything (msg-394, Obj-1-5)."""
    from fastapi.routing import APIRoute

    routes = [r for r in create_app().routes if isinstance(r, APIRoute)]
    assert {r.path for r in routes} == {"/health", "/runs/latest", "/runs/{run_id}", "/attention"}
    for route in routes:
        assert route.methods <= {"GET", "HEAD"}, route.path


def test_escalation_is_returned_whole_or_none(tmp_path: Path) -> None:
    """M4 (c1): ``stats.escalation`` comes back as recorded; a run without one (``off``) has ``None``."""
    db = tmp_path / "v.sqlite3"
    migrate(db)
    record = {"needed": True, "reasons": ["run_status", "findings_only"], "path": "/x/run-1__escalation.md",
              "error": None}
    with_one = _insert(db, "partial", stats={"targets": {}, "escalation": record}, finished="2026-12-05T01:00:00+00:00")
    without = _insert(db, "succeeded", stats={"targets": {}}, finished="2026-12-05T02:00:00+00:00")
    with _client(db) as client:
        assert client.get(f"/runs/{with_one}").json()["escalation"] == record
        assert client.get("/runs/latest").json()["escalation"] is None
        assert client.get(f"/runs/{without}").json()["escalation"] is None
