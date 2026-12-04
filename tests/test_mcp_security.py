"""Exercise MCP permissions at the stateless Streamable HTTP endpoint."""

import json
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from app.auth import Credentials
from app.config import Settings
from app.jobs import JobCapacityError, JobSourceError
from app.main import create_app
from app.models import AnalyzeGameRequest, GameSummary, JobStage, JobState, PlayEvent


API = "https://api.example.test"
WEB = "https://web.example.test/scout"
VERSION = "2025-06-18"
SOURCE = "https://www.youtube.com/watch?v=demo1234567"


def _app(tmp_path, web_url=WEB):
    path = tmp_path / "credentials.sqlite3"
    credentials = Credentials.create(path)
    reader = credentials.issue("reader", "bearer", {"read"})
    analyst = credentials.issue("analyst", "bearer", {"analyze"})
    settings = Settings(
        gemini_api_key="", gemini_scan_model="scan", gemini_audit_model="audit",
        host="127.0.0.1", port=8080, data_dir=tmp_path, ffmpeg_bin="ffmpeg",
        public_base_url=API, web_base_url=web_url, credentials_file=path,
    )
    app = create_app(settings)
    return app, credentials, reader, analyst


def _post(client, token, method, params):
    headers = {"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": VERSION}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    return client.post("/mcp", headers=headers, json={
        "jsonrpc": "2.0", "id": 1, "method": method, "params": params,
    })


def _result(response):
    assert response.status_code == 200, response.text
    assert "mcp-session-id" not in response.headers
    if response.headers["content-type"].startswith("text/event-stream"):
        messages = (
            json.loads(line[5:]) for line in response.text.splitlines() if line.startswith("data:")
        )
        message = next(msg for msg in messages if msg.get("id") == 1)
    else:
        message = response.json()
    return message["result"]


def _call(client, token, name, arguments, **extra):
    return _result(_post(client, token, "tools/call", {
        "name": name, "arguments": arguments, **extra,
    }))


def _assert_error(result, text):
    assert result["isError"] is True
    assert text in result["content"][0]["text"]


def _payload(client, token, name, arguments):
    result = _call(client, token, name, arguments)
    assert not result.get("isError"), result
    return json.loads(result["content"][0]["text"])


def test_permissions_are_checked_for_each_mcp_request(tmp_path, monkeypatch):
    app, credentials, reader, analyst = _app(tmp_path)
    submit = Mock()
    monkeypatch.setattr(app.state.job_manager, "submit", submit)
    init = {"protocolVersion": VERSION, "capabilities": {},
            "clientInfo": {"name": "scope-test", "version": "1"}}
    with TestClient(app, base_url=API) as client:
        assert _post(client, None, "initialize", init).status_code == 401
        assert _result(_post(client, analyst, "initialize", init))["serverInfo"]["name"] == "basket-scout"
        denied = _call(client, reader, "analyze_game", {"source": SOURCE}, _meta={"scopes": ["analyze"]})
        _assert_error(denied, "analyze")
        submit.assert_not_called()
        for name in ("list_games", "get_job_status", "get_game_summary"):
            arguments = {} if name == "list_games" else {"job_id": "missing"}
            _assert_error(_call(client, analyst, name, arguments), "read")
            assert not _call(client, reader, name, arguments).get("isError")
        credentials.revoke("reader")
        revoked = _post(client, reader, "tools/call", {"name": "list_games", "arguments": {}})
        assert revoked.status_code == 401


@pytest.mark.parametrize("web_url", [WEB, ""])
def test_mcp_links(tmp_path, monkeypatch, web_url):
    app, _, reader, analyst = _app(tmp_path, web_url)
    manager = app.state.job_manager
    req = AnalyzeGameRequest(source=SOURCE)
    play = PlayEvent(play_id="p", period="P1", yt_sec=5, yt_timestamp="0:05",
                     category="DOBLE", player_numbers=["10"], title="Canasta",
                     coach_tip="", clip_filename="play.mp4")
    summary = GameSummary(game_id="demo", source=SOURCE, title=req.title,
                          master_video_filename="master.mp4", plays=[play])
    state = JobState(job_id="demo", stage=JobStage.COMPLETED, title=req.title,
                     source=SOURCE, request=req, summary=summary)
    manager.save_job(state)
    monkeypatch.setattr(manager, "submit", Mock(return_value=state))
    with TestClient(app, base_url=API) as client:
        submitted = _payload(client, analyst, "analyze_game", {"source": SOURCE})
        assert submitted["api_status_url"] == f"{API}/api/games/demo"
        status = _payload(client, reader, "get_job_status", {"job_id": "demo"})
        details = _payload(client, reader, "get_game_summary", {"job_id": "demo"})
        listed_job = _payload(client, reader, "list_games", {})
        assert details == status["summary"]
        assert "preview_url" not in details
        for item in (submitted, listed_job, status, details):
            if web_url:
                assert item["dashboard_url"] == f"{web_url}/games/demo"
            else:
                assert "dashboard_url" not in item
        if web_url:
            assert details["master_video_url"] == f"{web_url}/media/demo/master.mp4"
            assert details["plays"][0]["clip_url"] == f"{web_url}/media/demo/play.mp4"
        else:
            assert "master_video_url" not in details
            assert "clip_url" not in details["plays"][0]

        filename = "preview_clips_annotated.jpg"
        state.summary.preview_filename = filename
        manager.save_job(state)
        assert "preview_url" not in _payload(client, reader, "get_game_summary", {"job_id": "demo"})
        folder = tmp_path / "jobs" / "demo" / "clips_annotated"
        folder.mkdir()
        (folder / filename).write_bytes(b"preview")
        status = _payload(client, reader, "get_job_status", {"job_id": "demo"})
        details = _payload(client, reader, "get_game_summary", {"job_id": "demo"})
        assert details == status["summary"]
        if web_url:
            assert details["preview_url"] == f"{web_url}/media/demo/{filename}"
        else:
            assert "preview_url" not in details


def test_mcp_submission_errors(tmp_path, monkeypatch):
    app, _, _, analyst = _app(tmp_path)
    submit = Mock()
    monkeypatch.setattr(app.state.job_manager, "submit", submit)
    with TestClient(app, base_url=API) as client:
        for error in (JobCapacityError("queue full"), JobSourceError("invalid source")):
            submit.side_effect = error
            _assert_error(_call(client, analyst, "analyze_game", {"source": SOURCE}), str(error))
