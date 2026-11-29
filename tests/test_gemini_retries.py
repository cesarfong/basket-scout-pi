from unittest.mock import Mock, call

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
    post = Mock(side_effect=[failure, response(200)])
    monkeypatch.setattr(pipeline.httpx, "post", post)

    assert pipeline._gemini_generate_json("key", "model", "prompt", []) == {"ok": True}
    assert clock.monotonic() == delay
    assert post.call_count == 2
    for attempt in post.call_args_list:
        timeout = attempt.kwargs["timeout"]
        assert (timeout.connect, timeout.read) == (30, 300)


@pytest.mark.parametrize(("failure", "message"), [
    (httpx.ReadTimeout("read"), "timeout tras 3 intentos"),
    (response(503), "HTTP 503"),
])
def test_retry_exhaustion(monkeypatch, clock, failure, message):
    attempts = []

    def post(*args, **kwargs):
        attempts.append(clock.monotonic())
        if isinstance(failure, Exception):
            raise failure
        return failure

    monkeypatch.setattr(pipeline.httpx, "post", post)
    with pytest.raises(RuntimeError, match=message):
        pipeline._gemini_generate_json("key", "model", "prompt", [])
    assert attempts == [0, 1, 3]
    assert clock.monotonic() == 3


def test_non_retryable_status_fails_immediately(monkeypatch, clock):
    post = Mock(return_value=response(403))
    monkeypatch.setattr(pipeline.httpx, "post", post)
    with pytest.raises(RuntimeError, match="HTTP 403"):
        pipeline._gemini_generate_json("key", "model", "prompt", [])
    post.assert_called_once()
    clock.sleep.assert_not_called()


def test_cancellation_interrupts_retry_wait(monkeypatch, clock):
    post = Mock(return_value=response(429, "60"))
    monkeypatch.setattr(pipeline.httpx, "post", post)

    def check():
        if clock.monotonic() > 0:
            raise RuntimeError("cancelled")

    with pipeline.cancellation_scope(check), pytest.raises(RuntimeError, match="cancelled"):
        pipeline._gemini_generate_json("key", "model", "prompt", [])
    post.assert_called_once()
    assert clock.sleep.call_args_list == [call(0.25)]
