from unittest.mock import AsyncMock, Mock, call

import httpx
import pytest

from app import pipeline


@pytest.fixture
def clock(monkeypatch):
    sleeps = []
    clock = Mock()
    clock.time.return_value = 0
    clock.monotonic.side_effect = lambda: sum(sleeps)
    clock.sleep.side_effect = sleeps.append
    monkeypatch.setattr(pipeline, "time", clock)
    return clock


def response(status, retry_after=None):
    return httpx.Response(
        status,
        headers={"Retry-After": retry_after} if retry_after is not None else {},
        json={"candidates": [{"content": {"parts": [{"text": '{"ok": true}'}]}}]},
        request=httpx.Request("POST", "https://example.test"),
    )


def malformed_response(text):
    result = response(200)
    result = httpx.Response(
        200,
        json={"candidates": [{"content": {"parts": [{"text": text}]}}]},
        request=result.request,
    )
    return result


@pytest.mark.parametrize(("failure", "delay"), [
    (httpx.ReadTimeout("read"), 1),
    (httpx.ConnectTimeout("connect"), 1),
    (response(429, "5"), 5),
    (response(500), 1),
    (response(502, "invalid"), 1),
    (response(503, "Thu, 01 Jan 1970 00:00:07 GMT"), 7),
    (response(504, "0"), 0),
])
def test_retry_recovers(monkeypatch, clock, failure, delay):
    post = AsyncMock(side_effect=[failure, response(200)])
    monkeypatch.setattr(pipeline, "_post_vision", post)

    assert pipeline._gemini_generate_json("key", "model", "prompt", []) == {"ok": True}
    assert clock.monotonic() == delay
    assert post.call_count == 2
    assert [attempt.kwargs["deadline"] for attempt in post.call_args_list] == [180, 180]


@pytest.mark.parametrize(("failure", "message"), [
    (httpx.ReadTimeout("read"), "timeout tras 3 intentos"),
    (response(503), "HTTP 503"),
])
def test_retry_exhaustion(monkeypatch, clock, failure, message):
    attempts = []

    async def post(*args, **kwargs):
        attempts.append(clock.monotonic())
        if isinstance(failure, Exception):
            raise failure
        return failure

    monkeypatch.setattr(pipeline, "_post_vision", post)
    with pytest.raises(RuntimeError, match=message):
        pipeline._gemini_generate_json("key", "model", "prompt", [])
    assert attempts == [0, 1, 3]
    assert clock.monotonic() == 3


def test_non_retryable_status_fails_immediately(monkeypatch, clock):
    post = AsyncMock(return_value=response(403))
    monkeypatch.setattr(pipeline, "_post_vision", post)
    with pytest.raises(RuntimeError, match="HTTP 403"):
        pipeline._gemini_generate_json("key", "model", "prompt", [])
    post.assert_called_once()
    clock.sleep.assert_not_called()


def test_malformed_json_is_retried_and_code_fences_are_removed(monkeypatch, clock):
    post = AsyncMock(side_effect=[
        malformed_response('{"ok": true,\n "broken" nope}'),
        malformed_response('Aquí está el resultado:\n```json\n{"ok": true}\n```'),
    ])
    monkeypatch.setattr(pipeline, "_post_vision", post)

    assert pipeline._gemini_generate_json("key", "model", "prompt", []) == {"ok": True}
    assert post.call_count == 2
    assert "strict JSON object only" in post.call_args.kwargs["json"]["contents"][0]["parts"][0]["text"]
    assert clock.monotonic() == 1


def test_malformed_json_exhaustion_has_clear_error(monkeypatch, clock):
    post = AsyncMock(return_value=malformed_response('{"ok" true}'))
    monkeypatch.setattr(pipeline, "_post_vision", post)

    with pytest.raises(RuntimeError, match=r"Gemini API .* JSON inválido tras 3 intentos"):
        pipeline._gemini_generate_json("key", "model", "prompt", [])
    assert post.call_count == 3


def test_cancellation_interrupts_retry_wait(monkeypatch, clock):
    post = AsyncMock(return_value=response(429, "60"))
    monkeypatch.setattr(pipeline, "_post_vision", post)

    def check():
        if clock.monotonic() > 0:
            raise RuntimeError("cancelled")

    with pipeline.cancellation_scope(check), pytest.raises(RuntimeError, match="cancelled"):
        pipeline._gemini_generate_json("key", "model", "prompt", [])
    post.assert_called_once()
    assert clock.sleep.call_args_list == [call(0.25)]


def test_retry_after_cannot_extend_request_budget(monkeypatch, clock):
    failure = httpx.Response(
        429, headers={"Retry-After": "600"},
        json={"error": {"status": "RESOURCE_EXHAUSTED", "message": "Quota exceeded"}},
        request=httpx.Request("POST", "https://example.test"),
    )
    post = AsyncMock(return_value=failure)
    monkeypatch.setattr(pipeline, "_post_vision", post)
    with pytest.raises(pipeline.VisionRequestError, match="Gemini API .* agotó el límite de 180 s") as err:
        pipeline._gemini_generate_json("key", "model", "prompt", [])
    post.assert_awaited_once()
    assert clock.monotonic() == 180
    assert "HTTP 429" in err.value.diagnostic and "Quota exceeded" in err.value.diagnostic


def test_gemini_thinking_level_bounds_and_thought_parts(tmp_path, monkeypatch):
    from app.config import Settings

    img = tmp_path / "tile.jpg"
    img.write_bytes(b"\xff\xd8\xff\xe0img")
    payloads = []

    async def post(url, **kwargs):
        payloads.append(kwargs["json"])
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [
                {"text": "internal thought", "thought": True},
                {"text": '{"ok": true}'},
            ]}}]},
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(pipeline, "_post_vision", post)
    cfg = Settings(
        gemini_api_key="AIza-test", gemini_scan_model="gemini-3.8-flash",
        gemini_audit_model="gemini-4-carbon", host="127.0.0.1", port=8080,
        public_base_url="http://localhost:8080", data_dir=tmp_path, ffmpeg_bin="ffmpeg",
    )

    assert pipeline._vision_generate_json(cfg, "scan", "Analyze storyboard", [img]) == {"ok": True}
    assert pipeline._vision_generate_json(cfg, "audit", "Locate the action around YT 10s", [img]) == {"ok": True}
    assert pipeline._vision_generate_json(cfg, "audit", "Verify this ONE team scoring candidate", [img]) == {"ok": True}
    assert pipeline._vision_generate_json(cfg, "audit", "Summarize game", []) == {"ok": True}
    assert [p["generationConfig"]["thinkingConfig"] for p in payloads] == [
        {"thinkingLevel": "LOW"},
        {"thinkingLevel": "LOW"},
        {"thinkingLevel": "MEDIUM"},
        {"thinkingLevel": "LOW"},
    ]


def test_post_vision_uses_full_request_budget(monkeypatch):
    import asyncio

    seen_timeouts = []

    class FakeClient:
        def __init__(self, *, timeout):
            seen_timeouts.append(timeout)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, **kwargs):
            return httpx.Response(200, json={"ok": True}, request=httpx.Request("POST", url))

    monkeypatch.setattr(pipeline.httpx, "AsyncClient", FakeClient)
    resp = asyncio.run(pipeline._post_vision("https://example.test", headers={}, json={}, deadline=999999999.0))
    assert resp.status_code == 200
    assert seen_timeouts == [httpx.Timeout(pipeline.VISION_REQUEST_BUDGET_SEC, connect=15.0)]
