"""
Request protection shared by every blueprint: CSRF tokens, session
cookie settings and login lockout after repeated failures.
"""
import hmac
import os
import secrets
from datetime import datetime, timedelta

from flask import abort, request, session


CSRF_SESSION_KEY = "_csrf_token"
MAX_LOGIN_FAILURES = 5
LOGIN_LOCK_MINUTES = 15


def csrf_token():
    token = session.get(CSRF_SESSION_KEY)

    if not token:
        token = secrets.token_urlsafe(32)
        session[CSRF_SESSION_KEY] = token

    return token


def init_security(app):
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    app.config["SESSION_COOKIE_SECURE"] = (
        os.getenv("SESSION_COOKIE_SECURE", "0") == "1"
    )

    app.jinja_env.globals["csrf_token"] = csrf_token

    @app.before_request
    def check_csrf_token():
        if request.method != "POST":
            return

        expected = session.get(CSRF_SESSION_KEY)
        sent = (
            request.form.get("csrf_token")
            or request.headers.get("X-CSRF-Token")
        )

        if not expected or not sent or not hmac.compare_digest(expected, sent):
            abort(
                400,
                description=(
                    "This form has expired. Go back, reload the page "
                    "and try again."
                ),
            )


# ============================================================
# LOGIN LOCKOUT
# ============================================================

def login_lock_minutes(cursor, key):
    """Return the minutes left on a lock, or 0 when login is allowed."""
    cursor.execute(
        """
        SELECT locked_until
        FROM login_failures
        WHERE identifier = %s
        LIMIT 1
        """,
        (key,),
    )

    row = cursor.fetchone()

    if not row or not row["locked_until"]:
        return 0

    remaining = row["locked_until"] - datetime.now()

    if remaining.total_seconds() <= 0:
        return 0

    return max(1, int(remaining.total_seconds() // 60) + 1)


def record_login_failure(cursor, key):
    cursor.execute(
        """
        SELECT failures, locked_until, updated_at
        FROM login_failures
        WHERE identifier = %s
        LIMIT 1
        FOR UPDATE
        """,
        (key,),
    )

    row = cursor.fetchone()
    now = datetime.now()
    window_start = now - timedelta(minutes=LOGIN_LOCK_MINUTES)

    # Failures older than the lock window, or from before an expired
    # lock, no longer count.
    if (
        not row
        or row["updated_at"] < window_start
        or (row["locked_until"] and row["locked_until"] <= now)
    ):
        failures = 1
    else:
        failures = row["failures"] + 1

    locked_until = (
        now + timedelta(minutes=LOGIN_LOCK_MINUTES)
        if failures >= MAX_LOGIN_FAILURES
        else None
    )

    cursor.execute(
        """
        INSERT INTO login_failures (
            identifier,
            failures,
            locked_until,
            updated_at
        )
        VALUES (%s, %s, %s, NOW())
        ON DUPLICATE KEY UPDATE
            failures = VALUES(failures),
            locked_until = VALUES(locked_until),
            updated_at = NOW()
        """,
        (key, failures, locked_until),
    )


def clear_login_failures(cursor, key):
    cursor.execute(
        "DELETE FROM login_failures WHERE identifier = %s",
        (key,),
    )
