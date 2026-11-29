from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.auth import Credentials
from app.config import Settings
from app.main import create_app


def test_registry_fails_closed_and_rotation_invalidates_existing_sessions(tmp_path: Path):
    path = tmp_path / "auth.sqlite3"
    with pytest.raises(RuntimeError, match="missing"):
        Credentials(path)
    auth = Credentials.create(path)
    with pytest.raises(FileExistsError):
        Credentials.create(path)
    old = auth.issue("coach", "web", {"read", "analyze"})
    principal = auth.verify(old, "web")
    assert principal and auth.current(principal)
    assert auth.verify(old, "bearer") is None
    new = auth.issue("coach", "web", {"read"}, rotate=True)
    assert not auth.current(principal)
    assert auth.verify(old, "web") is None
    assert auth.verify(new, "web").scopes == {"read"}
    auth.revoke("coach")
    assert auth.verify(new, "web") is None


def test_rest_authentication_and_authorization_before_side_effects(tmp_path: Path):
    path = tmp_path / "auth.sqlite3"
    auth = Credentials.create(path)
    settings = Settings("", "", "", "127.0.0.1", 8080, "http://localhost:8080",
                        tmp_path, "ffmpeg", credentials_file=path)
    reader = auth.issue("client", "bearer", {"read"})
    web_key = auth.issue("coach", "web", {"read", "manage"})
    with TestClient(create_app(settings)) as client:
        for headers in ({}, {"Authorization": f"Bearer {web_key}"}, {"Authorization": "Basic wrong"}):
            response = client.get("/api/games", headers=headers)
            assert response.status_code == 401
            assert response.headers["WWW-Authenticate"] == "Bearer"
        headers = {"Authorization": f"Bearer {reader}"}
        assert client.get("/api/games", headers=headers).json() == []
        assert client.delete("/api/games/missing", headers=headers).status_code == 403
        assert client.post("/api/games", json={"source": "game.mp4"}, headers=headers).status_code == 403
        assert client.get("/api/games", headers=headers).json() == []
        auth.revoke("client")
        assert client.get("/api/health", headers=headers).status_code == 401
