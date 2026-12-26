"""JWT identity, role enforcement, and optional password-based demo sign-in."""
from dataclasses import dataclass
import hashlib
import hmac
import secrets
import time
import jwt
from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from .errors import ApiError

bearer = HTTPBearer(auto_error=False)
ROLES = {"customer", "restaurant", "rider", "admin"}


@dataclass(frozen=True)
class Actor:
    id: str
    role: str


def issue_token(actor_id: str, role: str, settings) -> str:
    now = int(time.time())
    return jwt.encode(
        {"sub": actor_id, "role": role, "iat": now, "exp": now + settings.token_hours * 3600,
         "iss": "tomato-live", "aud": "tomato-api"},
        settings.jwt_secret, algorithm="HS256",
    )


def current_actor(request: Request, credentials: HTTPAuthorizationCredentials | None = Depends(bearer)) -> Actor:
    if not credentials:
        raise ApiError(401, "UNAUTHORIZED", "A Bearer JWT is required.")
    try:
        claims = jwt.decode(
            credentials.credentials, request.app.state.settings.jwt_secret,
            algorithms=["HS256"], issuer="tomato-live", audience="tomato-api",
            options={"require": ["sub", "role", "iat", "exp"]},
        )
        actor = Actor(claims["sub"], claims["role"])
        if actor.role not in ROLES:
            raise ValueError("Unknown role")
    except (jwt.InvalidTokenError, ValueError, KeyError, TypeError):
        raise ApiError(401, "INVALID_TOKEN", "Invalid or expired token.") from None
    with request.app.state.db.read() as conn:
        row = conn.execute("SELECT role FROM actors WHERE id=?", (actor.id,)).fetchone()
    if not row or row["role"] != actor.role:
        raise ApiError(401, "INVALID_TOKEN", "Unknown actor.")
    return actor


def require_role(actor: Actor, *allowed: str):
    if actor.role not in allowed:
        raise ApiError(403, "FORBIDDEN", "Your role cannot perform this action.")


def password_hash(password: str) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=16384, r=8, p=1)
    return salt + ":" + digest.hex()


def verify_password(password: str, encoded: str | None) -> bool:
    if not encoded:
        return False
    salt, expected = encoded.split(":", 1)
    actual = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=16384, r=8, p=1)
    return hmac.compare_digest(actual.hex(), expected)


def seed_demo(db, settings):
    if not (settings.demo_password or settings.admin_password):
        return
    with db.transaction() as conn:
        for role in sorted(ROLES):
            password = settings.admin_password if role == "admin" else settings.demo_password
            if not password:
                continue
            email = f"{role}@tomato.example"
            actor_id = f"demo-{role}"
            old = conn.execute("SELECT password_hash FROM actors WHERE id=?", (actor_id,)).fetchone()
            if old and verify_password(password, old["password_hash"]):
                continue
            conn.execute(
                """INSERT INTO actors(id,role,email,password_hash,capacity,lat,lng) VALUES (?,?,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET password_hash=excluded.password_hash""",
                (actor_id, role, email, password_hash(password), 2 if role == "rider" else 0,
                 18.5204, 73.8567),
            )
