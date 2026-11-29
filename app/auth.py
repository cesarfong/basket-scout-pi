"""Local credential registry and authentication for machine clients."""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import secrets
import sqlite3
import stat
from contextlib import closing
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send


SCOPES = frozenset({"read", "analyze", "manage"})


@dataclass(frozen=True)
class Principal:
    id: str
    scopes: frozenset[str]
    generation: str


current_principal: ContextVar[Principal | None] = ContextVar("principal", default=None)


def require_scope(scope: str) -> None:
    principal = current_principal.get()
    if principal is None or scope not in principal.scopes:
        raise PermissionError(f"Se requiere el permiso: {scope}")


class Credentials:
    def __init__(self, path: Path):
        self.path = path.resolve()
        if not self.path.is_file():
            raise RuntimeError("Credential registry missing; run python -m app.auth init")
        if os.name == "posix" and stat.S_IMODE(self.path.stat().st_mode) & 0o077:
            raise RuntimeError("Credential registry must not grant group or other access")
        with closing(self._connect()) as db:
            db.execute("SELECT id,kind,digest,scopes,generation FROM credentials LIMIT 0")

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True)

    @classmethod
    def create(cls, path: Path) -> Credentials:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("""CREATE TABLE credentials (
                id TEXT PRIMARY KEY, kind TEXT NOT NULL, digest BLOB NOT NULL UNIQUE,
                scopes TEXT NOT NULL, generation TEXT NOT NULL)""")
        return cls(path)

    def issue(self, identifier: str, kind: str, scopes: set[str], *, rotate: bool = False) -> str:
        if (not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", identifier)
                or kind not in {"bearer", "web"} or not scopes or not scopes <= SCOPES):
            raise ValueError("Invalid credential ID, kind or permissions")
        secret = secrets.token_urlsafe(32)
        values = (kind, hashlib.sha256(secret.encode()).digest(),
                  " ".join(sorted(scopes)), secrets.token_hex(16), identifier)
        with closing(self._connect()) as db, db:
            if rotate:
                if not db.execute("UPDATE credentials SET kind=?,digest=?,scopes=?,generation=? WHERE id=?", values).rowcount:
                    raise ValueError("Unknown credential ID")
            else:
                db.execute("INSERT INTO credentials(kind,digest,scopes,generation,id) VALUES(?,?,?,?,?)", values)
        return secret

    def revoke(self, identifier: str) -> None:
        with closing(self._connect()) as db, db:
            if not db.execute("DELETE FROM credentials WHERE id=?", (identifier,)).rowcount:
                raise ValueError("Unknown credential ID")

    def verify(self, secret: str, kind: str) -> Principal | None:
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", secret):
            return None
        with closing(self._connect()) as db:
            row = db.execute("SELECT id,scopes,generation FROM credentials WHERE digest=? AND kind=?",
                             (hashlib.sha256(secret.encode()).digest(), kind)).fetchone()
        return Principal(row[0], frozenset(row[1].split()), row[2]) if row else None

    def current(self, principal: Principal) -> bool:
        with closing(self._connect()) as db:
            return db.execute("SELECT 1 FROM credentials WHERE id=? AND generation=?",
                              (principal.id, principal.generation)).fetchone() is not None


class BearerAuth:
    def __init__(self, app: ASGIApp, credentials: Credentials):
        self.app = app
        self.credentials = credentials

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        values = Headers(scope=scope).getlist("authorization")
        scheme, _, secret = values[0].partition(" ") if len(values) == 1 else ("", "", "")
        principal = self.credentials.verify(secret, "bearer") if scheme.lower() == "bearer" else None
        if not principal:
            await JSONResponse({"detail": "Bearer token requerido"}, status_code=401,
                               headers={"WWW-Authenticate": "Bearer", "Cache-Control": "no-store"})(scope, receive, send)
            return
        token = current_principal.set(principal)
        try:
            await self.app(scope, receive, send)
        finally:
            current_principal.reset(token)


def main() -> None:
    from app.config import credentials_path
    from dotenv import load_dotenv

    load_dotenv()
    parser = argparse.ArgumentParser(description="Manage local Basket Scout credentials")
    parser.add_argument("--file", type=Path, default=credentials_path())
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init")
    for action in ("issue", "rotate"):
        cmd = commands.add_parser(action)
        cmd.add_argument("id")
        cmd.add_argument("kind", choices=("web", "bearer"))
        cmd.add_argument("scopes", choices=sorted(SCOPES), nargs="+")
    commands.add_parser("revoke").add_argument("id")
    args = parser.parse_args()
    try:
        if args.command == "init":
            Credentials.create(args.file)
        elif args.command == "revoke":
            Credentials(args.file).revoke(args.id)
        else:
            print(Credentials(args.file).issue(args.id, args.kind, set(args.scopes), rotate=args.command == "rotate"))
    except (OSError, sqlite3.Error, ValueError, RuntimeError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
