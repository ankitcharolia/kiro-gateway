"""``CLIENT_SESSION_LOG``: record which client session opened each Kiro session.

Claude Code sends ``X-Claude-Code-Session-Id`` on every request. When
``CLIENT_SESSION_LOG`` is set, the Anthropic route appends one JSON line
``{"kiro", "client", "ts"}`` per Kiro session it opens, so local tools can
attribute Kiro usage to the exact harness session. Off by default, and a write
failure must never fail the request.
"""
from __future__ import annotations

import json
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from kiro import shim_service
from kiro.config import KIRO_GATEWAY_API_KEY, settings

HEADERS = {"x-api-key": KIRO_GATEWAY_API_KEY}
SESSION_HEADER = "X-Claude-Code-Session-Id"


def _rows(path) -> list[tuple[str, str]]:
    """Return ``(kiro, client)`` pairs from a client-session log file."""
    return [(r["kiro"], r["client"]) for r in map(json.loads, path.read_text().splitlines())]


class TestRecordClientSession:
    """Unit behaviour of :func:`shim_service._record_client_session`."""

    def test_disabled_by_default(self, tmp_path, monkeypatch):
        monkeypatch.setattr(settings, "CLIENT_SESSION_LOG", "")
        monkeypatch.chdir(tmp_path)
        shim_service._record_client_session("kiro-1", "claude-a")
        assert list(tmp_path.iterdir()) == []

    def test_no_client_session_writes_nothing(self, tmp_path, monkeypatch):
        log = tmp_path / "log.jsonl"
        monkeypatch.setattr(settings, "CLIENT_SESSION_LOG", str(log))
        shim_service._record_client_session("kiro-1", None)
        shim_service._record_client_session("kiro-1", "")
        assert not log.exists()

    def test_appends_one_line_per_session_and_creates_dirs(self, tmp_path, monkeypatch):
        log = tmp_path / "state" / "nested" / "log.jsonl"
        monkeypatch.setattr(settings, "CLIENT_SESSION_LOG", str(log))
        shim_service._record_client_session("kiro-1", "claude-a")
        shim_service._record_client_session("kiro-2", "claude-b")
        assert _rows(log) == [("kiro-1", "claude-a"), ("kiro-2", "claude-b")]
        assert all(isinstance(json.loads(line)["ts"], float) for line in log.read_text().splitlines())

    def test_write_failure_is_swallowed(self, tmp_path, monkeypatch):
        blocker = tmp_path / "file"
        blocker.write_text("")
        # Parent "directory" is a regular file, so makedirs raises OSError.
        monkeypatch.setattr(settings, "CLIENT_SESSION_LOG", str(blocker / "log.jsonl"))
        shim_service._record_client_session("kiro-1", "claude-a")  # must not raise


@pytest.fixture()
def client(monkeypatch, tmp_path):
    """App client with the ACP layer stubbed; each session/new returns a new id."""
    monkeypatch.setenv("HOME", str(tmp_path))
    ids = iter(f"kiro-{n}" for n in range(1000))

    async def _noop(self, *a, **k):
        self._proc = None
        self._reader_task = None

    async def _new_session(self, *a, **k) -> str:
        return next(ids)

    async def _prompt(self, params) -> dict:
        return {"content": "ok", "tool_calls": [], "finish_reason": "stop", "usage": {}}

    async def _prompt_stream(self, params):
        yield {"type": "text", "content": "ok"}
        yield {"type": "done", "finish_reason": "stop", "usage": {}}

    from main import app

    with (
        patch("kiro.acp_client.ACPClient.start", new=_noop),
        patch("kiro.acp_client.ACPClient.stop", new=_noop),
        patch("kiro.acp_client.ACPClient.initialize", new=_noop),
        patch("kiro.acp_client.ACPClient.new_session", new=_new_session),
        patch("kiro.acp_client.ACPClient.prompt", new=_prompt),
        patch("kiro.acp_client.ACPClient.prompt_stream", new=_prompt_stream),
    ):
        with TestClient(app) as c:
            yield c


def _post(client, stream: bool, headers: dict):
    return client.post("/v1/messages", headers={**HEADERS, **headers},
                       json={"model": "auto", "max_tokens": 64, "stream": stream,
                             "messages": [{"role": "user", "content": "hi"}]})


class TestAnthropicRouteRecordsHeader:
    """``/v1/messages`` forwards the session header to the log in both modes."""

    @pytest.mark.parametrize("stream", [False, True])
    def test_header_recorded_against_new_kiro_session(self, client, tmp_path, monkeypatch, stream):
        log = tmp_path / "log.jsonl"
        monkeypatch.setattr(settings, "CLIENT_SESSION_LOG", str(log))
        resp = _post(client, stream, {SESSION_HEADER: "claude-a"})
        assert resp.status_code == 200
        (row,) = _rows(log)
        assert row[0].startswith("kiro-") and row[1] == "claude-a"

    @pytest.mark.parametrize("stream", [False, True])
    def test_no_header_writes_nothing(self, client, tmp_path, monkeypatch, stream):
        log = tmp_path / "log.jsonl"
        monkeypatch.setattr(settings, "CLIENT_SESSION_LOG", str(log))
        assert _post(client, stream, {}).status_code == 200
        assert not log.exists()

    def test_unwritable_log_does_not_fail_request(self, client, tmp_path, monkeypatch):
        blocker = tmp_path / "file"
        blocker.write_text("")
        monkeypatch.setattr(settings, "CLIENT_SESSION_LOG", str(blocker / "log.jsonl"))
        assert _post(client, False, {SESSION_HEADER: "claude-a"}).status_code == 200
