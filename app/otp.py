"""
One-time codes sent to a registered mobile number.

Codes are stored only as hashes, expire after a few minutes, allow a
limited number of tries and can't be requested again too quickly.
"""
import json
import secrets
import urllib.error
import urllib.request
from datetime import datetime, timedelta

from flask import current_app
from werkzeug.security import generate_password_hash, check_password_hash


CODE_VALID_MINUTES = 10
MAX_CODE_ATTEMPTS = 5
DEFAULT_RESEND_SECONDS = 60

FAST2SMS_URL = "https://www.fast2sms.com/dev/bulkV2"
SMS_TIMEOUT_SECONDS = 10
SEND_FAILED_MESSAGE = "We couldn't send the code. Please try again in a moment."


class OtpError(Exception):
    """A code problem the user can act on, with a message to show them."""


def send_fast2sms(phone, code):
    """Send the code with Fast2SMS's OTP route. Raises OtpError on failure."""
    digits = "".join(character for character in phone if character.isdigit())

    request = urllib.request.Request(
        FAST2SMS_URL,
        data=json.dumps({
            "route": "otp",
            "variables_values": code,
            "numbers": digits[-10:],
        }).encode("utf-8"),
        headers={
            "authorization": current_app.config["FAST2SMS_API_KEY"],
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "ResQMeal/1.0",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(request, timeout=SMS_TIMEOUT_SECONDS) as response:
            result = json.loads(response.read().decode("utf-8") or "{}")

    except urllib.error.HTTPError as error:
        current_app.logger.error(
            "Fast2SMS rejected the request (HTTP %s): %s",
            error.code,
            error.read().decode("utf-8", "replace")[:300],
        )
        raise OtpError(SEND_FAILED_MESSAGE)

    except (urllib.error.URLError, TimeoutError, ValueError) as error:
        current_app.logger.error("Fast2SMS could not be reached: %s", error)
        raise OtpError(SEND_FAILED_MESSAGE)

    if not result.get("return"):
        current_app.logger.error(
            "Fast2SMS did not send the code: %s",
            result.get("message"),
        )
        raise OtpError(SEND_FAILED_MESSAGE)

    current_app.logger.info(
        "OTP sent by Fast2SMS to mobile ending %s (request %s)",
        digits[-4:],
        result.get("request_id"),
    )


def deliver_code(phone, code, purpose):
    """
    Send the code to the user, using the OTP_DELIVERY setting:
    "fast2sms" sends an SMS; "console" writes the code to the server
    log, for development only.
    """
    method = current_app.config.get("OTP_DELIVERY", "console")

    if method == "fast2sms":
        send_fast2sms(phone, code)
        return

    if method == "console":
        current_app.logger.warning(
            "[OTP] %s code for mobile ending %s: %s "
            "(console delivery, development only)",
            purpose,
            phone[-4:],
            code,
        )
        return

    raise RuntimeError(f"OTP delivery method '{method}' is not set up.")


def issue_code(cursor, purpose, subject_id, phone):
    resend_seconds = current_app.config.get(
        "OTP_RESEND_SECONDS",
        DEFAULT_RESEND_SECONDS,
    )

    cursor.execute(
        """
        SELECT created_at
        FROM otp_challenges
        WHERE purpose = %s
          AND subject_id = %s
        ORDER BY otp_challenge_id DESC
        LIMIT 1
        """,
        (purpose, subject_id),
    )

    latest = cursor.fetchone()

    if latest:
        wait = resend_seconds - (datetime.now() - latest["created_at"]).total_seconds()

        if wait > 0:
            raise OtpError(
                f"Please wait {int(wait) + 1} seconds before requesting a new code."
            )

    code = f"{secrets.randbelow(10 ** 6):06d}"

    # Send before saving, so a failed send leaves nothing to clean up.
    deliver_code(phone, code, purpose)

    # Only the newest code can be used.
    cursor.execute(
        """
        UPDATE otp_challenges
        SET status = 'REPLACED'
        WHERE purpose = %s
          AND subject_id = %s
          AND status = 'PENDING'
        """,
        (purpose, subject_id),
    )

    cursor.execute(
        """
        INSERT INTO otp_challenges (
            purpose,
            subject_id,
            phone,
            code_hash,
            expires_at
        )
        VALUES (%s, %s, %s, %s, %s)
        """,
        (
            purpose,
            subject_id,
            phone,
            generate_password_hash(code),
            datetime.now() + timedelta(minutes=CODE_VALID_MINUTES),
        ),
    )


def verify_code(cursor, purpose, subject_id, code):
    """
    Raise OtpError unless the code is correct. The caller commits in both
    cases, so failed attempts are counted.
    """
    code = (code or "").strip()

    cursor.execute(
        """
        SELECT otp_challenge_id, code_hash, attempts, expires_at
        FROM otp_challenges
        WHERE purpose = %s
          AND subject_id = %s
          AND status = 'PENDING'
        ORDER BY otp_challenge_id DESC
        LIMIT 1
        FOR UPDATE
        """,
        (purpose, subject_id),
    )

    challenge = cursor.fetchone()

    if not challenge:
        raise OtpError("Request a verification code first.")

    if challenge["expires_at"] < datetime.now():
        cursor.execute(
            "UPDATE otp_challenges SET status = 'EXPIRED' WHERE otp_challenge_id = %s",
            (challenge["otp_challenge_id"],),
        )
        raise OtpError("This code has expired. Request a new code.")

    if not code or not check_password_hash(challenge["code_hash"], code):
        attempts = challenge["attempts"] + 1

        cursor.execute(
            """
            UPDATE otp_challenges
            SET attempts = %s,
                status = IF(%s >= %s, 'LOCKED', status)
            WHERE otp_challenge_id = %s
            """,
            (attempts, attempts, MAX_CODE_ATTEMPTS, challenge["otp_challenge_id"]),
        )

        if attempts >= MAX_CODE_ATTEMPTS:
            raise OtpError("Too many incorrect codes. Request a new code.")

        raise OtpError(
            f"Incorrect code. {MAX_CODE_ATTEMPTS - attempts} attempts left."
        )

    cursor.execute(
        """
        UPDATE otp_challenges
        SET status = 'USED',
            used_at = NOW()
        WHERE otp_challenge_id = %s
        """,
        (challenge["otp_challenge_id"],),
    )
