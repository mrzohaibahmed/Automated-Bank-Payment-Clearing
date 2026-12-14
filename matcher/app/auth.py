"""Passwords, sessions and CSRF for the finance review page.

* Passwords: scrypt (Python standard library) with a random 16-byte salt per user.
* Sessions: a random token in an HttpOnly, SameSite=Strict cookie. Only its
  SHA-256 is stored, so a copy of the database can't be used to log in.
* CSRF: each session has its own random token, which every form must send back.
* Lockout: 5 failed logins for a username within 15 minutes blocks that
  username for the rest of the window.
"""

import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone

from . import db

ROLES = ("VIEWER", "APPROVER")
MIN_PASSWORD_LENGTH = 10
SESSION_HOURS = 8
LOCKOUT_ATTEMPTS = 5
LOCKOUT_WINDOW = timedelta(minutes=15)
COOKIE_NAME = "apc_session"

_N, _R, _P = 2 ** 14, 8, 1


def hash_password(password: str) -> str:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"Password must be at least {MIN_PASSWORD_LENGTH} characters")
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=_N, r=_R, p=_P, dklen=32)
    return f"scrypt${_N}${_R}${_P}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt_hex, digest_hex = stored.split("$")
        if scheme != "scrypt":
            return False
        digest = hashlib.scrypt(password.encode("utf-8"), salt=bytes.fromhex(salt_hex),
                                n=int(n), r=int(r), p=int(p), dklen=len(bytes.fromhex(digest_hex)))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(digest.hex(), digest_hex)


# A real hash of a random password, used so unknown usernames take as long as known ones
_DUMMY_HASH = hash_password(secrets.token_urlsafe(16))


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="milliseconds")


class LoginError(Exception):
    pass


def login(username: str, password: str) -> tuple[str, dict]:
    """Check credentials; return (cookie token, session). Raises LoginError."""
    username = (username or "").strip().lower()
    now = datetime.now(timezone.utc)
    conn = db.connect()
    try:
        with db.transaction(conn):
            if db.count_failed_logins(conn, username, _iso(now - LOCKOUT_WINDOW)) >= LOCKOUT_ATTEMPTS:
                db.add_audit(conn, actor=username[:40] or "?", action="LOGIN_FAILED",
                             decision="NONE", reason="Locked out: too many failed attempts")
                raise_locked = True
            else:
                raise_locked = False
        if raise_locked:
            raise LoginError("Too many failed attempts. Try again in 15 minutes.")

        user = db.get_user(conn, username)
        ok = verify_password(password or "", user["password_hash"] if user else _DUMMY_HASH)
        if not (user and ok and user["active"]):
            with db.transaction(conn):
                db.add_audit(conn, actor=username[:40] or "?", action="LOGIN_FAILED",
                             decision="NONE", reason="Wrong username or password")
            raise LoginError("Wrong username or password.")

        token = secrets.token_urlsafe(32)
        session = {"csrf_token": secrets.token_urlsafe(32), "username": user["username"],
                   "full_name": user["full_name"], "role": user["role"],
                   "must_change_password": user["must_change_password"]}
        with db.transaction(conn):
            db.delete_expired_sessions(conn, _iso(now))
            db.create_session(conn, token_hash=_token_hash(token), username=user["username"],
                              csrf_token=session["csrf_token"], created_at=_iso(now),
                              expires_at=_iso(now + timedelta(hours=SESSION_HOURS)))
            db.add_audit(conn, actor=user["username"], action="LOGIN", decision="NONE",
                         reason=f"Logged in as {user['role']}")
        return token, session
    finally:
        conn.close()


def session_for(token: str | None) -> dict | None:
    if not token:
        return None
    conn = db.connect()
    try:
        return db.get_session(conn, _token_hash(token), _iso(datetime.now(timezone.utc)))
    finally:
        conn.close()


def logout(token: str | None, username: str | None) -> None:
    if not token:
        return
    conn = db.connect()
    try:
        with db.transaction(conn):
            db.delete_session(conn, _token_hash(token))
            if username:
                db.add_audit(conn, actor=username, action="LOGOUT", decision="NONE", reason="Logged out")
    finally:
        conn.close()


def temporary_password() -> str:
    """A random temporary password like 'k7Qm-2xPa-Rt9w-Lc4e' (easy to read out, 19 chars)."""
    alphabet = "abcdefghijkmnopqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"   # no 0/O, 1/l/I
    return "-".join("".join(secrets.choice(alphabet) for _ in range(4)) for _ in range(4))


class PasswordChangeError(Exception):
    pass


def change_password(token: str, current: str, new: str, repeat: str) -> None:
    """The logged-in user changes their own password. Other sessions of theirs end;
    this one stays. Raises PasswordChangeError (nothing changed)."""
    conn = db.connect()
    try:
        with db.transaction(conn):
            session = db.get_session(conn, _token_hash(token), _iso(datetime.now(timezone.utc)))
            if session is None:
                raise PasswordChangeError("Your session has ended. Please log in again.")
            user = db.get_user(conn, session["username"])
            if not verify_password(current or "", user["password_hash"]):
                raise PasswordChangeError("Current password is wrong. Nothing was changed.")
            if new != repeat:
                raise PasswordChangeError("The new passwords don't match. Nothing was changed.")
            if len(new) < MIN_PASSWORD_LENGTH:
                raise PasswordChangeError(f"The new password must be at least {MIN_PASSWORD_LENGTH} "
                                          "characters. Nothing was changed.")
            if new == current:
                raise PasswordChangeError("The new password must be different from the current one.")
            db.set_password_hash(conn, user["username"], hash_password(new), must_change_password=False)
            ended = db.delete_other_sessions(conn, user["username"], _token_hash(token))
            db.add_audit(conn, actor=user["username"], action="PASSWORD_CHANGED", decision="NONE",
                         reason=f"Changed own password; {ended} other session(s) ended")
    finally:
        conn.close()


def csrf_ok(session: dict | None, submitted: str | None) -> bool:
    return bool(session and submitted and hmac.compare_digest(session["csrf_token"], submitted))
