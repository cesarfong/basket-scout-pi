"""Tests for Kimi (Moonshot AI) vision provider support."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest

from app import pipeline
from app.config import Settings
from app.models import AnalyzeGameRequest, PlayerProfile


def _kimi_settings(tmp_path: Path, api_key: str = "sk-kimi-test") -> Settings:
    return Settings(
        gemini_api_key="",
        gemini_scan_model="gemini-3.8-flash",
        gemini_audit_model="gemini-4-carbon",
        host="127.0.0.1",
        port=8080,
        public_base_url="http://localhost:8080",
        data_dir=tmp_path,
        ffmpeg_bin="ffmpeg",
        vision_provider="kimi",
        kimi_api_key=api_key,
        kimi_base_url="https://api.moonshot.ai/v1",
        kimi_scan_model="kimi-k2.5",
        kimi_audit_model="kimi-k2.5",
    )


def _mock_transport(monkeypatch, handler) -> None:
    client = httpx.AsyncClient
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(pipeline.httpx, "AsyncClient", lambda **kw: client(transport=transport, **kw))
    monkeypatch.setattr(pipeline, "_vision_retry_delay", lambda *_: 0)


def test_settings_loads_kimi_from_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "VISION_PROVIDER=kimi",
                "KIMI_API_KEY=sk-kimi-123",
                "KIMI_BASE_URL=https://api.moonshot.cn/v1/",
                "KIMI_SCAN_MODEL=kimi-k2.5",
                "KIMI_AUDIT_MODEL=moonshot-v1-32k-vision-preview",
                f"DATA_DIR={tmp_path / 'data'}",
            ]
        ),
        encoding="utf-8",
    )
    for var in (
        "VISION_PROVIDER",
        "KIMI_API_KEY",
        "KIMI_BASE_URL",
        "KIMI_SCAN_MODEL",
        "KIMI_AUDIT_MODEL",
        "DATA_DIR",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr("app.config.resolve_ffmpeg_bin", lambda: "ffmpeg")

    cfg = Settings.from_env(env_file)
    assert cfg.vision_provider == "kimi"
    assert cfg.kimi_api_key == "sk-kimi-123"
    assert cfg.kimi_base_url == "https://api.moonshot.cn/v1"
    assert cfg.kimi_scan_model == "kimi-k2.5"
    assert cfg.kimi_audit_model == "moonshot-v1-32k-vision-preview"


def test_kimi_vision_request_and_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    img = tmp_path / "frame.jpg"
    img.write_bytes(b"\xff\xd8\xff\xe0fake-jpeg")

    req = httpx.Request("POST", "https://api.moonshot.ai/v1/chat/completions")
    r_503 = httpx.Response(503, text="busy", request=req)
    r_200 = httpx.Response(
        200,
        json={"choices": [{"message": {"content": '{"attack_direction": "LEFT", "scoreboard_increments_yt_sec": [120]}'}}]},
        request=req,
    )
    post = Mock(side_effect=[r_503, r_200])
    _mock_transport(monkeypatch, post)
    progress = Mock()
    candidates, _ = pipeline._scan_period_batches(
        _kimi_settings(tmp_path),
        AnalyzeGameRequest(
            source="https://www.youtube.com/watch?v=demo1234567",
            players=[PlayerProfile(name="Jugador", number="10")],
        ),
        "P2", 120, [img], 1, 3, progress,
    )
    assert candidates[120].direction == "LEFT"
    assert candidates[120].score_increment
    assert [call.args[1] for call in progress.call_args_list] == [45, 45]
    for attempt, call in enumerate(progress.call_args_list, start=1):
        assert "Kimi API (kimi-k2.5) para P2" in call.args[2]
        assert f"Intento {attempt}/3" in call.args[2]
    assert post.call_count == 2
    request = post.call_args.args[0]
    called_json = json.loads(request.content)
    assert str(request.url) == "https://api.moonshot.ai/v1/chat/completions"
    assert request.headers["Authorization"] == "Bearer sk-kimi-test"
    assert called_json["model"] == "kimi-k2.5"
    assert called_json["messages"][0]["content"][1]["image_url"]["url"].startswith(
        "data:image/jpeg;base64,"
    )


def test_kimi_retries_malformed_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    img = tmp_path / "frame.jpg"
    img.write_bytes(b"\xff\xd8\xff\xe0fake-jpeg")
    req = httpx.Request("POST", "https://api.moonshot.ai/v1/chat/completions")
    responses = [
        httpx.Response(200, json={"choices": []}, request=req),
        httpx.Response(
            200,
            json={"choices": [{"message": {
                "content": '```json\n{"attack_direction":"LEFT"}\n```',
            }}]},
            request=req,
        ),
    ]
    post = Mock(side_effect=responses)
    _mock_transport(monkeypatch, post)

    assert pipeline._vision_generate_json(
        _kimi_settings(tmp_path), "scan", "Analyze", [img]
    ) == {"attack_direction": "LEFT"}
    assert post.call_count == 2
    assert "strict JSON object only" in (
        json.loads(post.call_args.args[0].content)["messages"][0]["content"][0]["text"]
    )


def test_kimi_diagnostic_includes_provider_message_without_sensitive_details(tmp_path, monkeypatch):
    key = "test-key-not-matching-a-token-pattern"
    prompt = "Private request text"
    response = httpx.Response(401, json={"error": {
        "type": "authentication_error", "code": "invalid_api_key",
        "message": (
            f"API key rejected: {key}. See https://example.test/?token=private "
            f"or data:image/jpeg;base64,abc. Echo: {prompt}. "
            r'{"password": "two \"quoted\" words", "secret": "another value"}'
        ),
        "extra": "arbitrary response data",
    }})
    _mock_transport(monkeypatch, lambda _: response)
    with pytest.raises(pipeline.VisionRequestError) as err:
        pipeline._vision_generate_json(_kimi_settings(tmp_path, api_key=key), "scan", prompt, [])

    diagnostic = err.value.diagnostic
    assert "HTTP 401 de Kimi API" in diagnostic
    assert "code=invalid_api_key" in diagnostic and "type=authentication_error" in diagnostic
    assert "API key rejected" in diagnostic
    assert all(value not in diagnostic for value in (
        key, prompt, "https://", "data:image", "quoted", "another value", "arbitrary response data",
    ))


@pytest.mark.parametrize("provider", ["kimi", "gemini"])
@pytest.mark.parametrize("stop_job", [False, True])
def test_vision_interrupts_an_in_flight_request(tmp_path, monkeypatch, provider, stop_job) -> None:
    started = False
    cancelled = False

    async def post(_request):
        nonlocal started, cancelled
        started = True
        try:
            await asyncio.Event().wait()
        finally:
            cancelled = True

    class Stopped(Exception):
        pass

    def check_cancelled():
        if stop_job and started:
            raise Stopped

    _mock_transport(monkeypatch, post)
    monkeypatch.setattr(pipeline, "VISION_REQUEST_BUDGET_SEC", 2 if stop_job else 0.1)
    settings = replace(_kimi_settings(tmp_path), vision_provider=provider)
    on_attempt = Mock()
    with pipeline.cancellation_scope(check_cancelled):
        if stop_job:
            error = pytest.raises(Stopped)
        else:
            error = pytest.raises(
                RuntimeError, match=rf"{provider.title()} API .* agotó el límite de 0.1 s"
            )
        with error:
            pipeline._vision_generate_json(settings, "scan", "Analyze", [], on_attempt=on_attempt)
    assert started and cancelled
    model = settings.kimi_scan_model if provider == "kimi" else settings.gemini_scan_model
    on_attempt.assert_called_once_with(f"{provider.title()} API ({model})", 1)


def test_kimi_missing_key_raises_clear_error(tmp_path: Path) -> None:
    req = AnalyzeGameRequest(
        source="https://www.youtube.com/watch?v=demo1234567",
        players=[PlayerProfile(name="Jugador", number="10")],
    )
    with pytest.raises(RuntimeError, match="KIMI_API_KEY"):
        pipeline._audit_with_gemini(
            _kimi_settings(tmp_path, api_key=""),
            req,
            [],
            {},
            tmp_path,
            lambda *_a: None,
        )
