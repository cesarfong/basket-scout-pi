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
