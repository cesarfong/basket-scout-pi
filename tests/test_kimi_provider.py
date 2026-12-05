"""Tests for Kimi (Moonshot AI) vision provider support."""

from __future__ import annotations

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
    monkeypatch.setattr(pipeline.httpx, "post", post)
    monkeypatch.setattr(pipeline.time, "sleep", lambda _s: None)

    out = pipeline._vision_generate_json(_kimi_settings(tmp_path), "scan", "Analyze", [img])
    assert out["attack_direction"] == "LEFT"
    assert out["scoreboard_increments_yt_sec"] == [120]
    assert post.call_count == 2
    called_url = post.call_args.args[0]
    called_headers = post.call_args.kwargs["headers"]
    called_json = post.call_args.kwargs["json"]
    assert called_url == "https://api.moonshot.ai/v1/chat/completions"
    assert called_headers["Authorization"] == "Bearer sk-kimi-test"
    assert called_json["model"] == "kimi-k2.5"
    assert called_json["messages"][0]["content"][1]["image_url"]["url"].startswith(
        "data:image/jpeg;base64,"
    )


def test_kimi_retries_malformed_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    img = tmp_path / "frame.jpg"
    img.write_bytes(b"\xff\xd8\xff\xe0fake-jpeg")
    req = httpx.Request("POST", "https://api.moonshot.ai/v1/chat/completions")
    responses = [
        httpx.Response(
            200,
            json={"choices": [{"message": {"content": '{"attack_direction" "RIGHT"}'}}]},
            request=req,
        ),
        httpx.Response(
            200,
            json={"choices": [{"message": {
                "content": '```json\n{"attack_direction":"LEFT"}\n```',
            }}]},
            request=req,
        ),
    ]
    post = Mock(side_effect=responses)
    monkeypatch.setattr(pipeline.httpx, "post", post)
    monkeypatch.setattr(pipeline.time, "sleep", lambda _s: None)

    assert pipeline._vision_generate_json(
        _kimi_settings(tmp_path), "scan", "Analyze", [img]
    ) == {"attack_direction": "LEFT"}
    assert post.call_count == 2
    assert "strict JSON object only" in (
        post.call_args.kwargs["json"]["messages"][0]["content"][0]["text"]
    )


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
