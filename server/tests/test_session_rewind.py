"""Server API tests for Sprint 3: FileSnapshot checkpoints/rewind & tool_output_delta SSE."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from app.infrastructure.repositories.agent_profile_repo import AgentProfileRepo
from app.infrastructure.repositories.session_repo import SessionRepo
from app.main import app
from app.services.session_service import SessionService
from common import config as common_config
from common.database import close_db
from engine.execution import EventType, ExecutionEvent
from engine.tool import snapshot as snapshot_mod
from engine.tool.snapshot import get_snapshot


@pytest_asyncio.fixture(autouse=True)
async def _close_db_after_test():
    yield
    await close_db()


def _auth_headers() -> dict[str, str]:
    from app.infrastructure.auth import get_local_token

    return {"Authorization": f"Bearer {get_local_token()}"}


@pytest.mark.asyncio
async def test_checkpoints_and_rewind_endpoints(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(common_config, "DATA_DIR", tmp_path / "snap-data")
    monkeypatch.setattr(snapshot_mod, "_active_snapshots", {})

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test", headers=_auth_headers()) as client:
        sess_resp = await client.post("/api/agent/sessions", json={"title": "rewind-test"})
        assert sess_resp.status_code == 201
        sid = sess_resp.json()["id"]

        # Initially empty
        empty_resp = await client.get(f"/api/agent/sessions/{sid}/checkpoints")
        assert empty_resp.status_code == 200
        assert empty_resp.json() == []

        # Record a checkpoint for two files (1 modified, 1 created)
        modified = tmp_path / "service.py"
        modified.write_text("PORT = 8000\n", encoding="utf-8")
        created = tmp_path / "extra.py"

        snap = get_snapshot(sid)
        assert snap.track(str(modified), run_id="run-100")
        modified.write_text("PORT = 9999\n", encoding="utf-8")
        assert snap.track(str(created), run_id="run-100")
        created.write_text("x = 1\n", encoding="utf-8")

        list_resp = await client.get(f"/api/agent/sessions/{sid}/checkpoints")
        assert list_resp.status_code == 200
        cps = list_resp.json()
        assert len(cps) == 1
        assert cps[0]["run_id"] == "run-100"
        assert cps[0]["file_count"] == 2

        # Rewind latest run
        rewind_resp = await client.post(f"/api/agent/sessions/{sid}/rewind", json={})
        assert rewind_resp.status_code == 200
        body = rewind_resp.json()
        assert body["rewound"] is True
        assert body["run_id"] == "run-100"
        assert len(body["restored_files"]) == 1
        assert len(body["deleted_files"]) == 1
        assert modified.read_text(encoding="utf-8") == "PORT = 8000\n"
        assert not created.exists()


@pytest.mark.asyncio
async def test_checkpoints_unknown_session_returns_404():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test", headers=_auth_headers()) as client:
        r1 = await client.get("/api/agent/sessions/does-not-exist/checkpoints")
        assert r1.status_code == 404
        r2 = await client.post("/api/agent/sessions/does-not-exist/rewind", json={})
        assert r2.status_code == 404


@pytest.mark.asyncio
async def test_stream_forwards_redacted_tool_output_delta(monkeypatch, tmp_path: Path):
    profile_repo = AgentProfileRepo()
    session_repo = SessionRepo()
    service = SessionService(session_repo, profile_repo)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test", headers=_auth_headers()) as client:
        sess_resp = await client.post("/api/agent/sessions", json={"title": "delta-sse"})
        assert sess_resp.status_code == 201
        sid = sess_resp.json()["id"]
        agent_id = sess_resp.json()["agent_id"]

    class _FakeRun:
        run_id = "run-delta-1"

        async def stream_events(self):
            yield ExecutionEvent(EventType.RUN_STARTED, {"run_id": self.run_id})
            yield ExecutionEvent(
                EventType.TOOL_CALL_START,
                {"id": "tc-1", "name": "shell", "arguments": {"command": "echo hi"}},
            )
            yield ExecutionEvent(
                EventType.TOOL_OUTPUT_DELTA,
                {
                    "id": "tc-1",
                    "name": "shell",
                    "stream": "stdout",
                    "delta": "Authorization: Bearer sk-secret-token-1234567890\nok\n",
                },
            )
            yield ExecutionEvent(
                EventType.TOOL_CALL_RESULT,
                {"id": "tc-1", "name": "shell", "content": "ok", "is_error": False},
            )
            yield ExecutionEvent(EventType.TEXT_DELTA, {"text": "all done"})

        async def aclose(self):
            return None

    async def _fake_build_runtime(agent_id, profile_name, session_id):
        return SimpleNamespace(session_id=session_id), SimpleNamespace(llm=SimpleNamespace(model="fake"))

    monkeypatch.setattr(service, "_build_runtime", _fake_build_runtime)
    monkeypatch.setattr(
        "app.services.session_service.engine_run_stream_with_runtime",
        lambda req, rt, svc: _FakeRun(),
    )

    frames: list[tuple[str, dict]] = []
    stream = await service.prepare_stream_message(
        agent_id,
        sid,
        "run shell",
        working_dir=str(tmp_path),
    )
    async for frame in stream:
        if isinstance(frame, dict) and "event" in frame and "data" in frame:
            payload = frame["data"]
            frames.append((frame["event"], json.loads(payload) if isinstance(payload, str) else payload))

    deltas = [payload for name, payload in frames if name == "tool_output_delta"]
    assert len(deltas) == 1
    assert deltas[0]["id"] == "tc-1"
    assert deltas[0]["stream"] == "stdout"
    assert "sk-secret-token-1234567890" not in deltas[0]["delta"]
    assert "ok" in deltas[0]["delta"]
