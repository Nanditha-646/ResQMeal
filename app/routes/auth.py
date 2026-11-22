from flask import (
    Blueprint,
    render_template,
    request,
    redirect,
    url_for,
    session,
    flash,
    current_app,
)
from werkzeug.security import check_password_hash

from app.db import mysql
from app.otp import issue_code, verify_code, OtpError
from app.security import (
    login_lock_minutes,
    record_login_failure,
    clear_login_failures,
)


auth_bp = Blueprint(
    "auth",
    __name__,
    url_prefix="/auth"
)


def start_admin_session(admin):
    session.clear()

    session["admin_authenticated"] = True
    session["admin_id"] = admin["admin_id"]
    session["admin_code"] = admin["admin_code"]
    session["admin_username"] = admin["username"]


@auth_bp.route("/login")
def login():
    return render_template("login.html")


@auth_bp.route("/admin/login", methods=["GET", "POST"])
def admin_login():

    message = ""

    if request.method == "POST":

        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")

        if not username or not password:

            message = "Username and password are required."

        else:

            cursor = None
            throttle_key = f"admin:{username.lower()}"

            try:

                cursor = mysql.connection.cursor()

                locked_minutes = login_lock_minutes(cursor, throttle_key)

                if locked_minutes:

                    message = (
                        "Too many failed attempts. "
                        f"Try again in {locked_minutes} minutes."
                    )

                else:

                    cursor.execute(
                        """
                        SELECT
                            admin_id,
                            admin_code,
                            username,
                            password_hash,
                            full_name,
                            phone,
                            status,
                            two_factor_enabled
                        FROM admin_accounts
                        WHERE username = %s
                        LIMIT 1
                        """,
                        (username,)
                    )

                    admin = cursor.fetchone()

                    if not admin or not check_password_hash(
                        admin["password_hash"],
                        password
                    ):

                        record_login_failure(cursor, throttle_key)
                        mysql.connection.commit()
                        message = "Invalid username or password."

                    elif admin["status"] != "ACTIVE":

                        message = "This Admin account is not active."

                    elif admin["two_factor_enabled"] and not admin["phone"]:

                        message = (
                            "Two-step verification needs a mobile number "
                            "on this Admin account."
                        )

                    else:

                        clear_login_failures(cursor, throttle_key)

                        if admin["two_factor_enabled"]:

                            issue_code(
                                cursor,
                                "ADMIN_LOGIN",
                                admin["admin_id"],
                                admin["phone"]
                            )
                            mysql.connection.commit()

                            session.clear()
                            session["admin_pending_id"] = admin["admin_id"]

                            flash(
                                "Enter the 6-digit code sent to your mobile number.",
                                "success"
                            )

                            return redirect(url_for("auth.admin_verify"))

                        mysql.connection.commit()
                        start_admin_session(admin)

                        return redirect(
                            url_for("admin.dashboard")
                        )

            except OtpError as error:

                message = str(error)

            except Exception:

                current_app.logger.exception("Admin login failed")
                message = "Login could not be completed. Please try again."

            finally:

                if cursor:
                    cursor.close()

    return render_template(
        "admin_login.html",
        message=message
    )


@auth_bp.route("/admin/verify", methods=["GET", "POST"])
def admin_verify():

    admin_id = session.get("admin_pending_id")

    if not admin_id:
        return redirect(url_for("auth.admin_login"))

    if request.method == "GET":
        return render_template(
            "code_flow.html",
            page_title="Admin Verification",
            heading="Two-step verification",
            intro=(
                "Enter the 6-digit code sent to the mobile number "
                "on your Admin account."
            ),
            phone_url=None,
            code_url=url_for("auth.admin_verify"),
            code_sent=True,
            back_url=url_for("auth.admin_login"),
            back_label="← Back to Admin Login",
        )

    cursor = None

    try:

        cursor = mysql.connection.cursor()

        cursor.execute(
            """
            SELECT admin_id, admin_code, username, phone
            FROM admin_accounts
            WHERE admin_id = %s
              AND status = 'ACTIVE'
            LIMIT 1
            """,
            (admin_id,)
        )

        admin = cursor.fetchone()

        if not admin:
            session.clear()
            return redirect(url_for("auth.admin_login"))

        if request.form.get("action") == "resend":

            issue_code(cursor, "ADMIN_LOGIN", admin_id, admin["phone"])
            mysql.connection.commit()

            flash("A new code has been sent.", "success")
            return redirect(url_for("auth.admin_verify"))

        verify_code(
            cursor,
            "ADMIN_LOGIN",
            admin_id,
            request.form.get("code", "")
        )
        mysql.connection.commit()

        start_admin_session(admin)

        return redirect(url_for("admin.dashboard"))

    except OtpError as error:

        mysql.connection.commit()
        flash(str(error), "error")
        return redirect(url_for("auth.admin_verify"))

    except Exception:

        current_app.logger.exception("Admin verification failed")
        flash("Verification could not be completed. Please try again.", "error")
        return redirect(url_for("auth.admin_verify"))

    finally:

        if cursor:
            cursor.close()
