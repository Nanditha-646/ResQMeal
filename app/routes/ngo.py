from flask import (
    Blueprint,
    render_template,
    request,
    redirect,
    url_for,
    flash,
    session,
    current_app,
)

from app.db import mysql

import os
import secrets
import logging

from decimal import Decimal, InvalidOperation
from datetime import datetime
from functools import wraps

from werkzeug.utils import secure_filename
from werkzeug.security import generate_password_hash, check_password_hash

from app.otp import issue_code, verify_code, OtpError
from app.security import (
    login_lock_minutes,
    record_login_failure,
    clear_login_failures,
)
from app.validation import normalize_phone, is_valid_email


ngo_bp = Blueprint("ngo", __name__, url_prefix="/ngo")
logger = logging.getLogger(__name__)


# ============================================================
# CONSTANTS
# ============================================================

ALLOWED_DOCUMENT_EXTENSIONS = {"pdf", "png", "jpg", "jpeg"}

# The first bytes every real file of each type starts with.
FILE_SIGNATURES = {
    "pdf": (b"%PDF-",),
    "png": (b"\x89PNG\r\n\x1a\n",),
    "jpg": (b"\xff\xd8\xff",),
    "jpeg": (b"\xff\xd8\xff",),
}

APPLICATION_STATUSES_OPEN_FOR_DOCUMENTS = {
    "APPLICATION_SUBMITTED",
    "DOCUMENT_REVIEW",
    "CORRECTION_REQUIRED",
}
MAX_DOCUMENT_SIZE = 10 * 1024 * 1024

REQUIRED_VERIFICATION_CHECKS = (
    "odour_condition",
    "food_condition_check",
    "packaging_condition",
    "storage_handling_condition",
    "quantity_check",
    "contamination_check",
)

DOCUMENT_TYPES = {
    "registration_certificate": "REGISTRATION_CERTIFICATE",
    "pan_document": "PAN_DOCUMENT",
    "address_proof": "ADDRESS_PROOF",
    "authorized_representative_id": "AUTHORIZED_REPRESENTATIVE_ID",
}


# ============================================================
# DATABASE HELPERS
# ============================================================

def get_cursor():
    return mysql.connection.cursor()


def row_to_dict(row, cursor=None):
    """
    Convert a database row into a dictionary.

    Supports both row_to_dict(row, cursor) and the legacy
    row_to_dict(cursor, row) argument order used in Part 2.
    Supports dictionary cursors as well.
    """
    if hasattr(row, "description") and cursor is not None:
        row, cursor = cursor, row

    if row is None:
        return None

    if isinstance(row, dict):
        return row

    if cursor is None or not cursor.description:
        return {}

    columns = [column[0] for column in cursor.description]
    return dict(zip(columns, row))


def rows_to_dicts(rows, cursor):
    if not rows:
        return []

    if isinstance(rows[0], dict):
        return rows

    columns = [column[0] for column in cursor.description]
    return [dict(zip(columns, row)) for row in rows]


def execute_one(cursor, query, parameters=()):
    cursor.execute(query, parameters)
    return row_to_dict(cursor.fetchone(), cursor)


def execute_all(cursor, query, parameters=()):
    cursor.execute(query, parameters)
    return rows_to_dicts(cursor.fetchall(), cursor)


def generate_code(prefix):
    return f"{prefix}-{secrets.token_hex(5).upper()}"


def generate_ngo_code():
    return generate_code("NGO")


def generate_match_code():
    return generate_code("MAT")


def generate_verification_code():
    return generate_code("VER")


def generate_collection_code():
    return generate_code("COL")


def generate_distribution_code():
    return generate_code("DIS")


def allowed_document(filename):
    if not filename or "." not in filename:
        return False

    return filename.rsplit(".", 1)[1].lower() in ALLOWED_DOCUMENT_EXTENSIONS


def document_matches_type(uploaded_file):
    """Check a file's contents, not just its name."""
    extension = uploaded_file.filename.rsplit(".", 1)[1].lower()
    header = uploaded_file.stream.read(8)
    uploaded_file.stream.seek(0)
    return header.startswith(FILE_SIGNATURES[extension])


def parse_decimal(value, field_name="quantity"):
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError(f"Enter a valid {field_name}.")

    if not number.is_finite():
        raise ValueError(f"Enter a valid {field_name}.")

    return number


def parse_optional_decimal(value, field_name="value"):
    if value is None or str(value).strip() == "":
        return None

    return parse_decimal(value, field_name)


def parse_datetime(value):
    if not value:
        return None

    for fmt in (
        "%Y-%m-%dT%H:%M",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
    ):
        try:
            return datetime.strptime(value.strip(), fmt)
        except ValueError:
            continue

    raise ValueError("Enter a valid date and time.")


def get_active_representative(cursor, ngo_id):
    return execute_one(
        cursor,
        """
        SELECT *
        FROM ngo_representatives
        WHERE ngo_id = %s
          AND representative_status = 'ACTIVE'
          AND (
              authorized_from IS NULL
              OR authorized_from <= CURDATE()
          )
          AND (
              authorized_until IS NULL
              OR authorized_until >= CURDATE()
          )
        ORDER BY representative_id DESC
        LIMIT 1
        """,
        (ngo_id,),
    )


def get_or_create_active_representative(cursor, ngo_id):
    """
    Return the NGO's active representative. The authorized person named
    on the application becomes the representative if none exists yet.
    """
    representative = get_active_representative(cursor, ngo_id)

    if representative:
        return representative

    application = execute_one(
        cursor,
        """
        SELECT
            app.authorized_representative_name,
            app.phone,
            app.email
        FROM ngo_accounts na
        INNER JOIN ngo_applications app
            ON app.ngo_application_id = na.ngo_application_id
        WHERE na.ngo_id = %s
        LIMIT 1
        """,
        (ngo_id,),
    )

    if not application:
        raise ValueError("NGO account information could not be found.")

    cursor.execute(
        """
        INSERT INTO ngo_representatives (
            representative_code,
            ngo_id,
            full_name,
            phone,
            email,
            representative_status,
            authorized_from
        )
        VALUES (%s, %s, %s, %s, %s, 'ACTIVE', CURDATE())
        """,
        (
            generate_code("REP"),
            ngo_id,
            application["authorized_representative_name"],
            application["phone"],
            application.get("email"),
        ),
    )

    return get_active_representative(cursor, ngo_id)


def verification_checks_passed(verification):
    if not verification:
        return False

    return (
        str(verification.get("odour_condition", "")).upper() == "PASS"
        and str(
            verification.get("food_condition_check", "")
        ).upper() == "PASS"
        and str(
            verification.get("packaging_condition", "")
        ).upper() == "ACCEPTABLE"
        and str(
            verification.get("storage_handling_condition", "")
        ).upper() == "ACCEPTABLE"
        and str(verification.get("quantity_check", "")).upper() == "PASS"
        and str(
            verification.get("contamination_check", "")
        ).upper() == "PASS"
        and str(verification.get("decision", "")).upper()
        == "ACCEPT_AND_COLLECT"
    )


def get_latest_verification(cursor, match_id, lock=False):
    query = """
        SELECT *
        FROM verification_records
        WHERE match_id = %s
        ORDER BY verification_attempt_no DESC,
                 verification_datetime DESC,
                 verification_id DESC
        LIMIT 1
        """

    if lock:
        query += " FOR UPDATE"

    return execute_one(cursor, query, (match_id,))


def get_match_for_ngo(cursor, match_id, ngo_id):
    return execute_one(
        cursor,
        """
        SELECT
            rm.*,
            fs.recovery_id,
            fs.donor_id,
            fs.food_type,
            fs.quantity,
            fs.quantity_unit,
            fs.preparation_date,
            fs.preparation_time,
            fs.served_to_customers,
            fs.handling_information,
            fs.storage_handling_information,
            fs.applicable_consumption_date,
            fs.applicable_consumption_time,
            fs.available_from,
            fs.available_until,
            fs.donor_notes,
            fs.status AS food_status
        FROM recovery_matches rm
        INNER JOIN food_submissions fs
            ON fs.food_submission_id = rm.food_submission_id
        WHERE rm.match_id = %s
          AND rm.ngo_id = %s
        LIMIT 1
        """,
        (match_id, ngo_id),
    )


def get_allocated_quantity(cursor, food_submission_id, lock=False):
    # Under REPEATABLE READ a plain SELECT reads the transaction's older
    # snapshot, even while the food row is locked. Decisions that allocate
    # food must use a locking read to see the latest committed quantity.
    query = """
        SELECT COALESCE(SUM(accepted_quantity), 0)
            AS allocated_quantity
        FROM recovery_matches
        WHERE food_submission_id = %s
          AND match_status IN ('ASSIGNED', 'COMPLETED')
        """

    if lock:
        query += " FOR UPDATE"

    result = execute_one(
        cursor,
        query,
        (food_submission_id,),
    )

    return Decimal(
        str((result or {}).get("allocated_quantity") or 0)
    )


def get_remaining_food_quantity(
    cursor,
    food_submission_id,
    original_quantity,
    lock=False,
):
    allocated = get_allocated_quantity(cursor, food_submission_id, lock)

    return max(
        Decimal("0"),
        Decimal(str(original_quantity)) - allocated,
    )


def match_has_collection(cursor, match_id):
    return execute_one(
        cursor,
        """
        SELECT cr.collection_id
        FROM collection_records cr
        INNER JOIN verification_records vr
            ON vr.verification_id = cr.verification_id
        WHERE vr.match_id = %s
          AND cr.status = 'COLLECTED'
        LIMIT 1
        """,
        (match_id,),
    ) is not None


def refresh_food_status(cursor, food_submission_id):
    """
    Work out a batch's status from all of its matches, because one batch
    can be shared by several NGOs at different stages.

    Call this before create_ngo_notification, while the row locks are held.
    Reads are locking reads so they see other NGOs' committed changes.
    """
    food = execute_one(
        cursor,
        """
        SELECT status, quantity, available_until
        FROM food_submissions
        WHERE food_submission_id = %s
        FOR UPDATE
        """,
        (food_submission_id,),
    )

    if not food or food["status"] in {"CANCELLED", "EXPIRED"}:
        return

    matches = execute_all(
        cursor,
        """
        SELECT match_id, match_status, accepted_quantity
        FROM recovery_matches
        WHERE food_submission_id = %s
        FOR UPDATE
        """,
        (food_submission_id,),
    )

    statuses = {match["match_status"] for match in matches}
    assigned = [
        match for match in matches
        if match["match_status"] == "ASSIGNED"
    ]

    completed_quantity = sum(
        Decimal(str(match["accepted_quantity"] or 0))
        for match in matches
        if match["match_status"] == "COMPLETED"
    )

    window_open = (
        not food["available_until"]
        or food["available_until"] >= datetime.now()
    )

    has_collection = execute_one(
        cursor,
        """
        SELECT collection_id
        FROM collection_records
        WHERE food_submission_id = %s
          AND status = 'COLLECTED'
        LIMIT 1
        FOR UPDATE
        """,
        (food_submission_id,),
    )

    if (
        "COMPLETED" in statuses
        and not assigned
        and (
            completed_quantity >= Decimal(str(food["quantity"]))
            or "RECOMMENDED" not in statuses
            or not window_open
        )
    ):
        new_status = "DISTRIBUTED"

    elif has_collection:
        new_status = "COLLECTED"

    elif any(
        verification_checks_passed(
            get_latest_verification(cursor, match["match_id"], lock=True)
        )
        for match in assigned
    ):
        new_status = "VERIFIED"

    elif assigned:
        new_status = "VERIFICATION_PENDING"

    elif "FAILED" in statuses and "RECOMMENDED" not in statuses:
        new_status = "VERIFICATION_FAILED"

    elif not window_open:
        new_status = "EXPIRED"

    else:
        new_status = "MATCHING"

    cursor.execute(
        """
        UPDATE food_submissions
        SET status = %s
        WHERE food_submission_id = %s
        """,
        (new_status, food_submission_id),
    )


def refresh_requirement_status(cursor, requirement_id):
    """
    Close a requirement once accepted food covers it, and reopen it
    if a failed verification releases that food again.
    """
    if not requirement_id:
        return

    cursor.execute(
        """
        UPDATE ngo_recovery_requirements r
        SET r.requirement_status = CASE
            WHEN (
                SELECT COALESCE(SUM(rm.accepted_quantity), 0)
                FROM recovery_matches rm
                WHERE rm.requirement_id = r.requirement_id
                  AND rm.match_status IN ('ASSIGNED', 'COMPLETED')
            ) >= r.required_quantity
            THEN 'FULFILLED'
            ELSE 'ACTIVE'
        END
        WHERE r.requirement_id = %s
          AND r.requirement_status IN ('ACTIVE', 'FULFILLED')
        """,
        (requirement_id,),
    )


def expire_overdue_recoveries(cursor):
    """
    Close recoveries whose availability window has ended. Food that wasn't
    collected in time can no longer be verified or picked up.

    Runs from a page hook at most once a minute, and from the
    `flask expire-recoveries` command for scheduled jobs.
    """
    overdue_condition = """
        fs.available_until < NOW()
        AND rm.match_status IN ('RECOMMENDED', 'ASSIGNED')
        AND NOT EXISTS (
            SELECT 1
            FROM collection_records cr
            INNER JOIN verification_records vr
                ON vr.verification_id = cr.verification_id
            WHERE vr.match_id = rm.match_id
              AND cr.status = 'COLLECTED'
        )
    """

    released_requirements = execute_all(
        cursor,
        f"""
        SELECT DISTINCT rm.requirement_id
        FROM recovery_matches rm
        INNER JOIN food_submissions fs
            ON fs.food_submission_id = rm.food_submission_id
        WHERE {overdue_condition}
          AND rm.match_status = 'ASSIGNED'
          AND rm.requirement_id IS NOT NULL
        """,
    )

    cursor.execute(
        f"""
        UPDATE recovery_matches rm
        INNER JOIN food_submissions fs
            ON fs.food_submission_id = rm.food_submission_id
        SET rm.match_status = 'CANCELLED',
            rm.decision_at = NOW(),
            rm.decision_notes = COALESCE(
                rm.decision_notes,
                'Availability window ended before pickup.'
            )
        WHERE {overdue_condition}
        """
    )

    for requirement in released_requirements:
        refresh_requirement_status(cursor, requirement["requirement_id"])

    overdue_batches = execute_all(
        cursor,
        """
        SELECT food_submission_id
        FROM food_submissions
        WHERE available_until < NOW()
          AND status IN (
              'SUBMITTED', 'MATCHING', 'VERIFICATION_PENDING',
              'VERIFIED', 'COLLECTED'
          )
        """,
    )

    for batch in overdue_batches:
        refresh_food_status(cursor, batch["food_submission_id"])

    cursor.execute(
        """
        UPDATE ngo_recovery_requirements
        SET requirement_status = 'EXPIRED'
        WHERE requirement_status = 'ACTIVE'
          AND required_by < NOW()
        """
    )

    return len(overdue_batches)


def _get_upload_folder(application_id):
    # Stored outside "static" so documents are only served through the
    # Admin document viewer.
    folder = os.path.join(
        os.path.dirname(current_app.root_path),
        "uploads",
        "ngo_documents",
        str(application_id),
    )
    os.makedirs(folder, exist_ok=True)
    return folder


def _redirect_recovery():
    return redirect(url_for("ngo.recovery_management"))


# ============================================================
# IN-APP NOTIFICATIONS
# ============================================================

def create_ngo_notification(
    cursor,
    ngo_id,
    title,
    message,
    notification_type="GENERAL",
    related_match_id=None,
):
    cursor.execute(
        """
        INSERT INTO ngo_notifications (
            ngo_id,
            notification_type,
            title,
            message,
            related_match_id,
            is_read,
            created_at
        )
        VALUES (%s, %s, %s, %s, %s, 0, NOW())
        """,
        (
            ngo_id,
            notification_type,
            title,
            message,
            related_match_id,
        ),
    )


def ngo_required(function):
    @wraps(function)
    def decorated_function(*args, **kwargs):
        if (
            not session.get("ngo_id")
            or not session.get("ngo_authenticated")
        ):
            flash("Please log in to continue.", "warning")
            return redirect(url_for("ngo.login"))

        return function(*args, **kwargs)

    return decorated_function


# ============================================================
# NGO REGISTRATION
# ============================================================

@ngo_bp.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "GET":
        return render_template("ngo_registration.html")

    cursor = get_cursor()

    try:
        ngo_name = request.form.get("ngo_name", "").strip()
        registered_address = request.form.get(
            "registered_address", ""
        ).strip()
        city = request.form.get("city", "").strip()
        state = request.form.get("state", "").strip()
        postal_code = request.form.get("postal_code", "").strip()
        representative_name = request.form.get(
            "authorized_representative_name", ""
        ).strip()
        phone = normalize_phone(request.form.get("phone", ""))
        email = request.form.get("email", "").strip().lower()

        if not all([
            ngo_name,
            registered_address,
            city,
            state,
            postal_code,
            representative_name,
            email,
        ]):
            flash(
                "Complete all required registration fields.",
                "danger",
            )
            return redirect(url_for("ngo.register"))

        if not is_valid_email(email):
            raise ValueError("Enter a valid email address.")

        registration_number = request.form.get(
            "registration_number", ""
        ).strip()
        organization_description = request.form.get(
            "organization_description", ""
        ).strip()
        registration_date_raw = request.form.get(
            "registration_date", ""
        ).strip()
        registration_date = None

        if registration_date_raw:
            try:
                registration_date = datetime.strptime(
                    registration_date_raw,
                    "%Y-%m-%d",
                ).date()
            except ValueError:
                raise ValueError("Enter a valid registration date.")

        existing = execute_one(
            cursor,
            """
            SELECT ngo_application_id
            FROM ngo_applications
            WHERE phone = %s
            LIMIT 1
            """,
            (phone,),
        )

        if existing:
            flash(
                "An application already exists for this mobile number.",
                "warning",
            )
            return redirect(url_for("ngo.register"))

        cursor.execute(
            """
            INSERT INTO ngo_applications (
                application_code,
                ngo_name,
                registered_address,
                city,
                state,
                postal_code,
                authorized_representative_name,
                phone,
                email,
                registration_number,
                registration_date,
                organization_description,
                application_status
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                    'APPLICATION_SUBMITTED')
            """,
            (
                generate_ngo_code(),
                ngo_name,
                registered_address,
                city,
                state,
                postal_code,
                representative_name,
                phone,
                email,
                registration_number or None,
                registration_date,
                organization_description or None,
            ),
        )

        application_id = cursor.lastrowid
        mysql.connection.commit()

        # Only this browser may upload documents for the new application.
        session["ngo_upload_application_id"] = application_id

        flash(
            "Registration submitted. Upload your four required documents.",
            "success",
        )

        return redirect(
            url_for(
                "ngo.upload_documents",
                application_id=application_id,
            )
        )

    except ValueError as error:
        mysql.connection.rollback()
        flash(str(error), "danger")
        return redirect(url_for("ngo.register"))

    except Exception:
        mysql.connection.rollback()
        logger.exception("NGO registration failed")
        flash(
            "Registration failed. Check the server error log.",
            "danger",
        )
        return redirect(url_for("ngo.register"))

    finally:
        cursor.close()


@ngo_bp.route("/registration-success")
def registration_success():
    application = None
    application_id = session.get("ngo_submitted_application_id")

    if application_id:
        cursor = get_cursor()

        try:
            application = execute_one(
                cursor,
                """
                SELECT
                    ngo_application_id,
                    application_code,
                    ngo_name
                FROM ngo_applications
                WHERE ngo_application_id = %s
                LIMIT 1
                """,
                (application_id,),
            )

        finally:
            cursor.close()

    return render_template(
        "ngo_registration_success.html",
        application=application,
        application_code=(application or {}).get("application_code"),
    )


# ============================================================
# NGO DOCUMENT UPLOAD
# ============================================================

@ngo_bp.route("/continue-application", methods=["GET", "POST"])
def continue_application():
    pending_id = session.get("ngo_access_pending_id")

    if request.method == "GET":
        return render_template(
            "code_flow.html",
            page_title="Continue NGO Application",
            heading="Continue your NGO application",
            intro=(
                "Upload or replace your documents. We'll send a 6-digit "
                "code to the mobile number on your application."
            ),
            phone_url=url_for("ngo.continue_application"),
            code_url=url_for("ngo.continue_application"),
            code_sent=bool(pending_id),
            back_url=url_for("ngo.login"),
            back_label="← Back to NGO Login",
        )

    cursor = get_cursor()

    try:
        if request.form.get("action") == "send_code":
            phone = normalize_phone(request.form.get("phone", ""))

            application = execute_one(
                cursor,
                """
                SELECT ngo_application_id, application_status
                FROM ngo_applications
                WHERE phone = %s
                LIMIT 1
                """,
                (phone,),
            )

            if (
                not application
                or application["application_status"]
                not in APPLICATION_STATUSES_OPEN_FOR_DOCUMENTS
            ):
                flash(
                    "No application waiting for documents was found for this number.",
                    "danger",
                )
                return redirect(url_for("ngo.continue_application"))

            issue_code(
                cursor,
                "NGO_APPLICATION_ACCESS",
                application["ngo_application_id"],
                phone,
            )
            mysql.connection.commit()

            session["ngo_access_pending_id"] = application["ngo_application_id"]
            flash("We sent a 6-digit code to your mobile number.", "success")
            return redirect(url_for("ngo.continue_application"))

        if not pending_id:
            flash("Request a verification code first.", "danger")
            return redirect(url_for("ngo.continue_application"))

        verify_code(
            cursor,
            "NGO_APPLICATION_ACCESS",
            pending_id,
            request.form.get("code", ""),
        )
        mysql.connection.commit()

        session.pop("ngo_access_pending_id", None)
        session["ngo_upload_application_id"] = pending_id

        return redirect(
            url_for("ngo.upload_documents", application_id=pending_id)
        )

    except OtpError as error:
        mysql.connection.commit()
        flash(str(error), "danger")
        return redirect(url_for("ngo.continue_application"))

    except ValueError as error:
        mysql.connection.rollback()
        flash(str(error), "danger")
        return redirect(url_for("ngo.continue_application"))

    except Exception:
        mysql.connection.rollback()
        logger.exception("Continuing NGO application failed")
        flash("Something went wrong. Please try again.", "danger")
        return redirect(url_for("ngo.continue_application"))

    finally:
        cursor.close()


@ngo_bp.route(
    "/upload-documents/<int:application_id>",
    methods=["GET", "POST"],
)
def upload_documents(application_id):
    if session.get("ngo_upload_application_id") != application_id:
        flash(
            "To upload documents, continue your application from the NGO login page.",
            "warning",
        )
        return redirect(url_for("ngo.continue_application"))

    cursor = get_cursor()

    try:
        application = execute_one(
            cursor,
            """
            SELECT *
            FROM ngo_applications
            WHERE ngo_application_id = %s
            LIMIT 1
            """,
            (application_id,),
        )

        if not application:
            flash("NGO application was not found.", "danger")
            return redirect(url_for("ngo.register"))

        if request.method == "GET":
            return render_template(
                "ngo_document_upload.html",
                application=application,
                application_id=application_id,
            )

        if application.get("application_status") in {
            "VERIFIED", "ACTIVE_NGO", "REJECTED", "SUSPENDED"
        }:
            flash(
                "Documents cannot be uploaded for the current application status.",
                "warning",
            )
            return redirect(url_for("ngo.registration_success"))

        document_folder = _get_upload_folder(application_id)
        saved_files = []

        for form_name, document_type in DOCUMENT_TYPES.items():
            uploaded_file = request.files.get(form_name)

            if not uploaded_file or not uploaded_file.filename:
                flash(
                    "Upload all four required NGO documents.",
                    "danger",
                )
                return redirect(
                    url_for(
                        "ngo.upload_documents",
                        application_id=application_id,
                    )
                )

            if not allowed_document(uploaded_file.filename):
                flash(
                    "Documents must be PDF, PNG, JPG, or JPEG files.",
                    "danger",
                )
                return redirect(
                    url_for(
                        "ngo.upload_documents",
                        application_id=application_id,
                    )
                )

            uploaded_file.seek(0, os.SEEK_END)
            file_size = uploaded_file.tell()
            uploaded_file.seek(0)

            if file_size > MAX_DOCUMENT_SIZE:
                flash(
                    "Each document must be 10 MB or smaller.",
                    "danger",
                )
                return redirect(
                    url_for(
                        "ngo.upload_documents",
                        application_id=application_id,
                    )
                )

            if not document_matches_type(uploaded_file):
                flash(
                    "A file's contents don't match its type. Upload real "
                    "PDF, PNG or JPG files.",
                    "danger",
                )
                return redirect(
                    url_for(
                        "ngo.upload_documents",
                        application_id=application_id,
                    )
                )

            original_name = secure_filename(uploaded_file.filename)
            extension = uploaded_file.filename.rsplit(".", 1)[1].lower()
            stored_name = f"{secrets.token_hex(16)}.{extension}"

            saved_files.append({
                "file": uploaded_file,
                "document_type": document_type,
                "original_name": original_name,
                "stored_name": stored_name,
                "full_path": os.path.join(
                    document_folder,
                    stored_name,
                ),
            })

        written_paths = []

        try:
            for document in saved_files:
                document["file"].save(document["full_path"])
                written_paths.append(document["full_path"])
                document["relative_path"] = (
                    f"{application_id}/{document['stored_name']}"
                )

            cursor.execute(
                """
                DELETE FROM ngo_documents
                WHERE ngo_application_id = %s
                """,
                (application_id,),
            )

            for document in saved_files:
                cursor.execute(
                    """
                    INSERT INTO ngo_documents (
                        ngo_application_id,
                        document_type,
                        original_filename,
                        file_path,
                        verification_status
                    )
                    VALUES (%s, %s, %s, %s, 'PENDING')
                    """,
                    (
                        application_id,
                        document["document_type"],
                        document["original_name"],
                        document["relative_path"],
                    ),
                )

            cursor.execute(
                """
                UPDATE ngo_applications
                SET application_status = 'DOCUMENT_REVIEW'
                WHERE ngo_application_id = %s
                """,
                (application_id,),
            )

            mysql.connection.commit()

        except Exception:
            mysql.connection.rollback()

            for path in written_paths:
                try:
                    if os.path.exists(path):
                        os.remove(path)
                except OSError:
                    logger.exception("Unable to remove uploaded file")

            raise

        session["ngo_submitted_application_id"] = application_id

        flash(
            "All four documents were uploaded for admin review.",
            "success",
        )
        return redirect(url_for("ngo.registration_success"))

    except Exception:
        mysql.connection.rollback()
        logger.exception("NGO document upload failed")
        flash(
            "Document upload failed. Check the server error log.",
            "danger",
        )
        return redirect(
            url_for(
                "ngo.upload_documents",
                application_id=application_id,
            )
        )

    finally:
        cursor.close()


# ============================================================
# NGO ACCOUNT ACTIVATION
# ============================================================

@ngo_bp.route("/activate", methods=["GET", "POST"])
def activate():
    if request.method == "GET":
        return render_template(
            "ngo_activation.html",
            code_phone=session.get("ngo_activation_phone"),
        )

    action = request.form.get("action", "activate")

    try:
        phone = normalize_phone(request.form.get("phone", ""))
    except ValueError as error:
        flash(str(error), "danger")
        return redirect(url_for("ngo.activate"))

    cursor = get_cursor()

    try:
        application = execute_one(
            cursor,
            """
            SELECT *
            FROM ngo_applications
            WHERE phone = %s
              AND application_status = 'VERIFIED'
            LIMIT 1
            FOR UPDATE
            """,
            (phone,),
        )

        if not application:
            flash(
                "No verified NGO application was found for that number.",
                "danger",
            )
            return redirect(url_for("ngo.activate"))

        existing_account = execute_one(
            cursor,
            """
            SELECT ngo_id, account_status
            FROM ngo_accounts
            WHERE ngo_application_id = %s
            LIMIT 1
            """,
            (application["ngo_application_id"],),
        )

        if existing_account and existing_account["account_status"] != "PENDING":
            flash("An account already exists. Please log in.", "info")
            return redirect(url_for("ngo.login"))

        # Step 1: prove the person owns the registered phone number.
        if action == "send_code":
            issue_code(
                cursor,
                "NGO_ACTIVATION",
                application["ngo_application_id"],
                phone,
            )
            mysql.connection.commit()

            session["ngo_activation_phone"] = phone
            flash("We sent a 6-digit code to your registered mobile number.", "success")
            return redirect(url_for("ngo.activate"))

        # Step 2: the code and the new password together.
        password = request.form.get("password", "")
        confirm_password = request.form.get("confirm_password", "")

        if len(password) < 8:
            flash("Password must contain at least 8 characters.", "danger")
            return redirect(url_for("ngo.activate"))

        if password != confirm_password:
            flash("Passwords do not match.", "danger")
            return redirect(url_for("ngo.activate"))

        verify_code(
            cursor,
            "NGO_ACTIVATION",
            application["ngo_application_id"],
            request.form.get("code", ""),
        )

        if existing_account:
            ngo_id = existing_account["ngo_id"]

            cursor.execute(
                """
                UPDATE ngo_accounts
                SET password_hash = %s,
                    account_status = 'ACTIVE',
                    activated_at = NOW()
                WHERE ngo_id = %s
                  AND account_status = 'PENDING'
                """,
                (generate_password_hash(password), ngo_id),
            )

        else:
            cursor.execute(
                """
                INSERT INTO ngo_accounts (
                    ngo_code,
                    ngo_application_id,
                    username,
                    password_hash,
                    account_status,
                    activated_at
                )
                VALUES (%s, %s, %s, %s, 'ACTIVE', NOW())
                """,
                (
                    generate_ngo_code(),
                    application["ngo_application_id"],
                    phone,
                    generate_password_hash(password),
                ),
            )

            ngo_id = cursor.lastrowid

        get_or_create_active_representative(cursor, ngo_id)

        cursor.execute(
            """
            UPDATE ngo_applications
            SET application_status = 'ACTIVE_NGO'
            WHERE ngo_application_id = %s
              AND application_status = 'VERIFIED'
            """,
            (application["ngo_application_id"],),
        )

        mysql.connection.commit()
        session.pop("ngo_activation_phone", None)

        flash("Your NGO account is active. You can now log in.", "success")
        return redirect(url_for("ngo.login"))

    except OtpError as error:
        mysql.connection.commit()
        flash(str(error), "danger")
        return redirect(url_for("ngo.activate"))

    except Exception:
        mysql.connection.rollback()
        logger.exception("NGO activation failed")
        flash("Account activation failed. Please try again.", "danger")
        return redirect(url_for("ngo.activate"))

    finally:
        cursor.close()


# ============================================================
# NGO LOGIN
# ============================================================

@ngo_bp.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "GET":
        return render_template("ngo_login.html")

    identifier = request.form.get(
        "phone",
        request.form.get("username", ""),
    ).strip()

    password = request.form.get("password", "")

    if not identifier or not password:
        flash("Enter your mobile number and password.", "danger")
        return redirect(url_for("ngo.login"))

    try:
        identifier = normalize_phone(identifier)
    except ValueError:
        flash("Enter a valid registered mobile number.", "danger")
        return redirect(url_for("ngo.login"))

    throttle_key = f"ngo:{identifier}"
    cursor = get_cursor()

    try:
        locked_minutes = login_lock_minutes(cursor, throttle_key)

        if locked_minutes:
            flash(
                f"Too many failed attempts. Try again in {locked_minutes} minutes.",
                "danger",
            )
            return redirect(url_for("ngo.login"))

        account = execute_one(
            cursor,
            """
            SELECT
                na.ngo_id,
                na.ngo_application_id,
                na.password_hash,
                na.account_status,
                app.ngo_name,
                app.phone,
                app.email
            FROM ngo_accounts na
            INNER JOIN ngo_applications app
                ON app.ngo_application_id = na.ngo_application_id
            WHERE app.phone = %s
            LIMIT 1
            """,
            (identifier,),
        )

        if (
            not account
            or account["account_status"] != "ACTIVE"
            or not check_password_hash(account["password_hash"], password)
        ):
            record_login_failure(cursor, throttle_key)
            mysql.connection.commit()

            flash(
                "Invalid credentials or inactive NGO account.",
                "danger",
            )
            return redirect(url_for("ngo.login"))

        clear_login_failures(cursor, throttle_key)

        session.clear()
        session["ngo_id"] = account["ngo_id"]
        session["ngo_application_id"] = account["ngo_application_id"]
        session["ngo_mobile"] = account["phone"]
        session["ngo_logged_in"] = True
        session["ngo_authenticated"] = True

        cursor.execute(
            """
            UPDATE ngo_accounts
            SET last_login_at = NOW()
            WHERE ngo_id = %s
            """,
            (account["ngo_id"],),
        )

        mysql.connection.commit()

        flash("Welcome to ResQMeal.", "success")
        return redirect(url_for("ngo.dashboard"))

    except Exception:
        mysql.connection.rollback()
        logger.exception("NGO login failed")
        flash("Login could not be completed.", "danger")
        return redirect(url_for("ngo.login"))

    finally:
        cursor.close()


# ============================================================
# NGO LOGOUT
# ============================================================

@ngo_bp.route("/logout", methods=["POST"])
def logout():
    session.pop("ngo_id", None)
    session.pop("ngo_application_id", None)
    session.pop("ngo_mobile", None)
    session.pop("ngo_logged_in", None)
    session.pop("ngo_authenticated", None)

    flash("You have been logged out.", "info")
    return redirect(url_for("ngo.login"))


# ============================================================
# NGO DASHBOARD
# ============================================================

@ngo_bp.route("/dashboard")
@ngo_required
def dashboard():
    ngo_id = session["ngo_id"]
    cursor = get_cursor()

    try:
        counts = execute_one(
            cursor,
            """
            SELECT
                COALESCE(SUM(match_status = 'RECOMMENDED'), 0)
                    AS recommended_count,
                COALESCE(SUM(match_status = 'ASSIGNED'), 0)
                    AS assigned_count,
                COALESCE(SUM(match_status = 'COMPLETED'), 0)
                    AS completed_count,
                COALESCE(SUM(match_status = 'FAILED'), 0)
                    AS failed_count
            FROM recovery_matches
            WHERE ngo_id = %s
            """,
            (ngo_id,),
        ) or {}

        requirements = execute_all(
            cursor,
            """
            SELECT *
            FROM ngo_recovery_requirements
            WHERE ngo_id = %s
            ORDER BY requirement_id DESC
            LIMIT 5
            """,
            (ngo_id,),
        )

        notification_count = execute_one(
            cursor,
            """
            SELECT COUNT(*) AS unread_count
            FROM ngo_notifications
            WHERE ngo_id = %s AND is_read = 0
            """,
            (ngo_id,),
        ) or {}

        return render_template(
            "ngo_dashboard.html",
            counts=counts,
            requirements=requirements,
            unread_notification_count=notification_count.get(
                "unread_count", 0
            ),
        )

    except Exception:
        logger.exception("NGO dashboard failed")
        flash("Dashboard information could not be loaded.", "danger")
        return render_template(
            "ngo_dashboard.html",
            counts={},
            requirements=[],
            unread_notification_count=0,
        )

    finally:
        cursor.close()


# ============================================================
# NGO RECOVERY REQUIREMENTS
# ============================================================

@ngo_bp.route("/recovery-requirements", methods=["GET", "POST"])
@ngo_required
def recovery_requirements():
    ngo_id = session["ngo_id"]
    cursor = get_cursor()

    try:
        if request.method == "POST":
            food_type = request.form.get(
                "food_type_preference", "ANY"
            ).strip().upper()

            quantity = parse_decimal(
                request.form.get("required_quantity"),
                "required quantity",
            )

            unit = request.form.get("quantity_unit", "KG").strip().upper()
            required_by = parse_datetime(request.form.get("required_by", ""))

            if not required_by:
                raise ValueError("Enter the date and time you need the food by.")

            service_area = request.form.get("service_area", "").strip()

            max_distance = parse_optional_decimal(
                request.form.get("max_distance_km"),
                "maximum distance",
            )

            notes = request.form.get("notes", "").strip()

            if food_type not in {"ANY", "VEGETARIAN", "NON_VEGETARIAN"}:
                raise ValueError("Invalid food preference.")

            if unit not in {"KG", "LITRES", "PIECES"}:
                raise ValueError("Invalid quantity unit.")

            if quantity <= 0:
                raise ValueError("Required quantity must be positive.")

            if not service_area:
                raise ValueError("Enter your service area.")

            if required_by and required_by < datetime.now():
                raise ValueError("Required-by date must be in the future.")

            if max_distance is not None and max_distance < 0:
                raise ValueError("Distance cannot be negative.")

            cursor.execute(
                """
                INSERT INTO ngo_recovery_requirements (
                    ngo_id,
                    food_type_preference,
                    required_quantity,
                    quantity_unit,
                    required_by,
                    service_area,
                    max_distance_km,
                    requirement_status,
                    notes
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, 'ACTIVE', %s)
                """,
                (
                    ngo_id,
                    food_type,
                    quantity,
                    unit,
                    required_by,
                    service_area,
                    max_distance,
                    notes,
                ),
            )

            mysql.connection.commit()
            flash("Recovery requirement saved successfully.", "success")
            return redirect(url_for("ngo.recovery_requirements"))

        requirements = execute_all(
            cursor,
            """
            SELECT *
            FROM ngo_recovery_requirements
            WHERE ngo_id = %s
            ORDER BY requirement_id DESC
            """,
            (ngo_id,),
        )

        return render_template(
            "ngo_recovery_requirements.html",
            requirements=requirements,
        )

    except ValueError as error:
        mysql.connection.rollback()
        flash(str(error), "danger")
        return redirect(url_for("ngo.recovery_requirements"))

    except Exception:
        mysql.connection.rollback()
        logger.exception("Saving NGO recovery requirement failed")
        flash(
            "Could not save the requirement. Check the server error log.",
            "danger",
        )
        return redirect(url_for("ngo.recovery_requirements"))

    finally:
        cursor.close()


# ============================================================
# RECOVERY MATCHES
# ============================================================

@ngo_bp.route("/recovery-matches")
@ngo_required
def recovery_matches():
    ngo_id = session["ngo_id"]
    cursor = get_cursor()

    try:
        matches = execute_all(
            cursor,
            """
            SELECT
                rm.*,
                fs.recovery_id,
                fs.food_submission_id,
                fs.donor_id,
                fs.food_type,
                fs.quantity,
                fs.quantity_unit,
                fs.preparation_date,
                fs.preparation_time,
                fs.served_to_customers,
                fs.handling_information,
                fs.storage_handling_information,
                fs.applicable_consumption_date,
                fs.applicable_consumption_time,
                fs.available_from,
                fs.available_until,
                fs.donor_notes,
                fs.status AS food_status,
                dapp.business_name,
                CONCAT_WS(', ', dapp.address, dapp.city) AS location,
                r.required_by AS required_by
            FROM recovery_matches rm
            INNER JOIN food_submissions fs
                ON fs.food_submission_id = rm.food_submission_id
            LEFT JOIN donor_accounts da
                ON da.donor_id = fs.donor_id
            LEFT JOIN donor_applications dapp
                ON dapp.donor_application_id = da.donor_application_id
            LEFT JOIN ngo_recovery_requirements r
                ON r.requirement_id = rm.requirement_id
            WHERE rm.ngo_id = %s
              AND rm.match_status = 'RECOMMENDED'
              AND fs.status IN (
                  'SUBMITTED', 'MATCHING',
                  'VERIFICATION_PENDING', 'VERIFIED', 'COLLECTED'
              )
              AND (
                  r.requirement_id IS NULL
                  OR r.requirement_status = 'ACTIVE'
              )
              AND (
                  fs.available_until IS NULL
                  OR fs.available_until >= NOW()
              )
            ORDER BY
                fs.available_until ASC,
                rm.created_at DESC,
                rm.match_id DESC
            """,
            (ngo_id,),
        )

        for match in matches:
            allocated = get_allocated_quantity(
                cursor,
                match["food_submission_id"],
            )

            remaining = max(
                Decimal("0"),
                Decimal(str(match["quantity"])) - allocated,
            )

            urgency_points = float(match.get("urgency_score") or 0)
            match["urgency"] = (
                "critical" if urgency_points >= 100
                else "high" if urgency_points >= 80
                else "medium" if urgency_points >= 60
                else "standard"
            )
            match["quantity_remaining"] = remaining
            match["remaining_quantity"] = remaining
            match["claimed_quantity"] = allocated
            match["availability_state"] = (
                "PARTIALLY_CLAIMED" if allocated > 0 else "AVAILABLE"
            )

        matches = [
            match for match in matches
            if Decimal(str(match["quantity_remaining"])) > 0
        ]

        return render_template(
            "recovery_matches.html",
            matches=matches,
            available_matches=matches,
        )

    except Exception:
        logger.exception("NGO recovery matches failed")
        flash("Unable to load Recovery Matches. Check the server error log.", "danger")
        return render_template(
            "recovery_matches.html",
            matches=[],
            available_matches=[],
        )

    finally:
        cursor.close()


# ============================================================
# ACCEPT RECOVERY MATCH
# ============================================================

@ngo_bp.route("/accept-recovery-match/<int:match_id>", methods=["POST"])
@ngo_required
def accept_recovery_match(match_id):
    ngo_id = session["ngo_id"]
    cursor = get_cursor()

    try:
        match = get_match_for_ngo(cursor, match_id, ngo_id)

        if not match or match["match_status"] != "RECOMMENDED":
            flash("This recovery match is no longer available.", "warning")
            return redirect(url_for("ngo.recovery_matches"))

        cursor.execute(
            """
            SELECT *
            FROM food_submissions
            WHERE food_submission_id = %s
            FOR UPDATE
            """,
            (match["food_submission_id"],),
        )
        food = row_to_dict(cursor.fetchone(), cursor)

        if not food:
            raise ValueError("Food submission was not found.")

        if food.get("available_until") and food["available_until"] < datetime.now():
            raise ValueError("The recovery window has expired.")

        if food["status"] not in {
            "SUBMITTED", "MATCHING", "VERIFICATION_PENDING", "VERIFIED", "COLLECTED"
        }:
            raise ValueError("This food submission is not available for acceptance.")

        requested_quantity = parse_decimal(
            request.form.get("accepted_quantity", str(food["quantity"])),
            "accepted quantity",
        )

        if requested_quantity <= 0:
            raise ValueError("Accepted quantity must be positive.")

        remaining = get_remaining_food_quantity(
            cursor,
            food["food_submission_id"],
            food["quantity"],
            lock=True,
        )

        if requested_quantity > remaining:
            raise ValueError(
                f"Only {remaining} {food['quantity_unit']} remains available."
            )

        notes = request.form.get("decision_notes", "").strip()

        cursor.execute(
            """
            UPDATE recovery_matches
            SET match_status = 'ASSIGNED',
                accepted_quantity = %s,
                assigned_at = NOW(),
                decision_at = NOW(),
                decision_notes = %s
            WHERE match_id = %s
              AND ngo_id = %s
              AND match_status = 'RECOMMENDED'
            """,
            (requested_quantity, notes, match_id, ngo_id),
        )

        if cursor.rowcount != 1:
            raise ValueError("The match could not be assigned.")

        refresh_food_status(cursor, food["food_submission_id"])
        refresh_requirement_status(cursor, match.get("requirement_id"))

        create_ngo_notification(
            cursor,
            ngo_id,
            "Recovery accepted",
            (
                f"Your recovery match {match.get('match_code', match_id)} "
                f"has been accepted for {requested_quantity} "
                f"{food['quantity_unit']}. Complete the six mandatory "
                "on-site verification checks before pickup."
            ),
            "RECOVERY_ACCEPTED",
            match_id,
        )

        mysql.connection.commit()
        flash(
            "Recovery accepted. Complete all six on-site verification checks before pickup.",
            "success",
        )
        return _redirect_recovery()

    except ValueError as error:
        mysql.connection.rollback()
        flash(str(error), "warning")
        return redirect(url_for("ngo.recovery_matches"))

    except Exception:
        mysql.connection.rollback()
        logger.exception("Accepting recovery match failed")
        flash("Could not accept the recovery match.", "danger")
        return redirect(url_for("ngo.recovery_matches"))

    finally:
        cursor.close()


# ============================================================
# DECLINE RECOVERY MATCH
# ============================================================

@ngo_bp.route("/decline-recovery-match/<int:match_id>", methods=["POST"])
@ngo_required
def decline_recovery_match(match_id):
    ngo_id = session["ngo_id"]
    cursor = get_cursor()

    try:
        cursor.execute(
            """
            UPDATE recovery_matches
            SET match_status = 'DECLINED',
                decision_at = NOW(),
                decision_notes = %s
            WHERE match_id = %s
              AND ngo_id = %s
              AND match_status = 'RECOMMENDED'
            """,
            (
                request.form.get("decision_notes", "").strip(),
                match_id,
                ngo_id,
            ),
        )

        if cursor.rowcount != 1:
            mysql.connection.rollback()
            flash("This match is no longer recommended.", "warning")
            return redirect(url_for("ngo.recovery_matches"))

        create_ngo_notification(
            cursor,
            ngo_id,
            "Recovery declined",
            f"You declined recovery match #{match_id}.",
            "RECOVERY_DECLINED",
            match_id,
        )

        mysql.connection.commit()
        flash("Recovery match declined.", "info")
        return redirect(url_for("ngo.recovery_matches"))

    except Exception:
        mysql.connection.rollback()
        logger.exception("Declining recovery match failed")
        flash("Could not decline the recovery match.", "danger")
        return redirect(url_for("ngo.recovery_matches"))

    finally:
        cursor.close()
        # ============================================================
# ON-SITE RECOVERY VERIFICATION
# ============================================================

@ngo_bp.route("/verify-recovery/<int:match_id>", methods=["GET", "POST"])
@ngo_required
def verify_recovery(match_id):
    if request.method == "GET":
        return _redirect_recovery()

    ngo_id = session.get("ngo_id")

    odour_condition = request.form.get("odour_condition", "").strip().upper()
    food_condition_check = request.form.get("food_condition_check", "").strip().upper()
    packaging_condition = request.form.get("packaging_condition", "").strip().upper()
    storage_handling_condition = request.form.get("storage_handling_condition", "").strip().upper()
    quantity_check = request.form.get("quantity_check", "").strip().upper()
    contamination_check = request.form.get("contamination_check", "").strip().upper()

    valid_checks = (
        odour_condition in ("PASS", "FAIL")
        and food_condition_check in ("PASS", "FAIL")
        and packaging_condition in ("ACCEPTABLE", "NOT_ACCEPTABLE")
        and storage_handling_condition in ("ACCEPTABLE", "NOT_ACCEPTABLE")
        and quantity_check in ("PASS", "FAIL")
        and contamination_check in ("PASS", "FAIL")
    )

    if not valid_checks:
        flash("Complete all six verification checks correctly.", "danger")
        return redirect(url_for("ngo.recovery_management"))

    physically_verified_raw = request.form.get("physically_verified_quantity", "")
    accepted_raw = request.form.get("accepted_quantity", "")
    rejection_reason = request.form.get("rejection_reason", "").strip()
    remarks = request.form.get("remarks", "").strip()

    representative_confirmation = (
        request.form.get("representative_confirmation", "").strip()
    )
    representative_confirmation_text = (
        request.form.get("representative_confirmation_text", "").strip()
    )

    # Keep the name and phone of the person who attended on-site.
    representative_name = request.form.get("representative_name", "").strip()
    representative_phone = request.form.get("representative_phone", "").strip()

    if not representative_confirmation_text and representative_name:
        representative_confirmation_text = (
            f"{representative_name} ({representative_phone})"
        )

    identity_confirmed = request.form.get("identity_confirmed") == "1"
    information_confirmed = request.form.get("information_confirmed") == "1"

    if not identity_confirmed or not information_confirmed:
        flash(
            "Confirm the donor's identity and the batch details before "
            "submitting the verification.",
            "danger",
        )
        return _redirect_recovery()

    all_checks_passed = (
        odour_condition == "PASS"
        and food_condition_check == "PASS"
        and packaging_condition == "ACCEPTABLE"
        and storage_handling_condition == "ACCEPTABLE"
        and quantity_check == "PASS"
        and contamination_check == "PASS"
    )

    try:
        physically_verified_quantity = parse_decimal(
            physically_verified_raw,
            "physically verified quantity",
        )
        accepted_quantity = (
            parse_decimal(accepted_raw, "accepted quantity")
            if accepted_raw.strip()
            else Decimal("0")
        )
    except ValueError as error:
        flash(str(error), "danger")
        return _redirect_recovery()

    if physically_verified_quantity <= 0:
        flash("The physically verified quantity must be greater than zero.", "danger")
        return _redirect_recovery()

    if all_checks_passed and accepted_quantity <= 0:
        flash("Enter a valid quantity that the NGO will accept.", "danger")
        return _redirect_recovery()

    if not all_checks_passed and not rejection_reason:
        rejection_reason = "One or more mandatory on-site verification checks failed."

    cursor = get_cursor()

    try:
        cursor.execute(
            """
            SELECT
                rm.match_id,
                rm.food_submission_id,
                rm.ngo_id,
                rm.requirement_id,
                rm.match_status,
                rm.accepted_quantity AS previously_accepted_quantity,
                fs.quantity,
                fs.quantity_unit,
                fs.available_until
            FROM recovery_matches rm
            JOIN food_submissions fs
                ON fs.food_submission_id = rm.food_submission_id
            WHERE rm.match_id = %s
              AND rm.ngo_id = %s
            FOR UPDATE
            """,
            (match_id, ngo_id),
        )

        match_data = row_to_dict(cursor.fetchone(), cursor)

        if not match_data:
            flash("Recovery match not found.", "danger")
            return _redirect_recovery()

        if match_data["match_status"] != "ASSIGNED":
            flash("This recovery is not awaiting on-site verification.", "warning")
            return _redirect_recovery()

        if match_has_collection(cursor, match_id):
            flash(
                "Pickup has already been recorded, so this recovery can't be verified again.",
                "warning",
            )
            return _redirect_recovery()

        if (
            match_data.get("available_until")
            and match_data["available_until"] < datetime.now()
        ):
            raise ValueError("The recovery window has expired.")

        original_quantity = Decimal(str(match_data["quantity"] or 0))
        quantity_unit = match_data["quantity_unit"]

        if physically_verified_quantity > original_quantity:
            raise ValueError(
                "The physically verified quantity cannot exceed the declared quantity."
            )

        if all_checks_passed:
            if accepted_quantity > physically_verified_quantity:
                raise ValueError(
                    "The accepted quantity cannot exceed the physically verified quantity."
                )

            # Existing allocation from other matches. The current match's
            # accepted quantity is excluded because it is being re-verified.
            cursor.execute(
                """
                SELECT COALESCE(SUM(
                    CASE
                        WHEN match_status IN ('ASSIGNED', 'COMPLETED')
                        THEN COALESCE(accepted_quantity, 0)
                        ELSE 0
                    END
                ), 0) AS allocated_quantity
                FROM recovery_matches
                WHERE food_submission_id = %s
                  AND match_id <> %s
                """,
                (match_data["food_submission_id"], match_id),
            )

            allocated_data = row_to_dict(cursor.fetchone(), cursor) or {}
            allocated_quantity = Decimal(
                str(allocated_data.get("allocated_quantity") or 0)
            )

            current_assignment = Decimal(
                str(match_data.get("previously_accepted_quantity") or 0)
            )

            remaining_for_this_match = max(
                Decimal("0"),
                original_quantity - allocated_quantity,
            )

            if accepted_quantity > remaining_for_this_match:
                raise ValueError(
                    "The accepted quantity exceeds the quantity still available for recovery."
                )

        representative_id = get_or_create_active_representative(
            cursor,
            ngo_id,
        )["representative_id"]

        cursor.execute(
            """
            SELECT COALESCE(MAX(verification_attempt_no), 0) + 1
                AS next_attempt
            FROM verification_records
            WHERE match_id = %s AND ngo_id = %s
            """,
            (match_id, ngo_id),
        )

        attempt_data = row_to_dict(cursor.fetchone(), cursor) or {}
        verification_attempt_no = int(attempt_data.get("next_attempt") or 1)

        decision = "ACCEPT_AND_COLLECT" if all_checks_passed else "REJECT"

        # These column names match the supplied verification_records schema.
        # The additional information-confirmation fields have defaults.
        cursor.execute(
            """
            INSERT INTO verification_records (
                verification_code,
                food_submission_id,
                match_id,
                ngo_id,
                representative_id,
                verification_attempt_no,
                source_identity_confirmed,
                submitted_batch_information_confirmed,
                odour_condition,
                food_condition_check,
                packaging_condition,
                storage_handling_condition,
                quantity_check,
                contamination_check,
                physically_verified_quantity,
                accepted_quantity,
                quantity_unit,
                decision,
                rejection_reason,
                representative_confirmation,
                representative_confirmation_text,
                remarks,
                verification_datetime
            )
            VALUES (
                %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s, %s, %s, %s, NOW()
            )
            """,
            (
                generate_verification_code(),
                match_data["food_submission_id"],
                match_id,
                ngo_id,
                representative_id,
                verification_attempt_no,
                1 if identity_confirmed else 0,
                1 if information_confirmed else 0,
                odour_condition,
                food_condition_check,
                packaging_condition,
                storage_handling_condition,
                quantity_check,
                contamination_check,
                physically_verified_quantity,
                accepted_quantity if all_checks_passed else Decimal("0"),
                quantity_unit,
                decision,
                rejection_reason or None,
                1 if representative_confirmation in {"1", "yes", "YES", "true", "TRUE"} else 0,
                representative_confirmation_text or None,
                remarks or None,
            ),
        )

        if all_checks_passed:
            cursor.execute(
                """
                UPDATE recovery_matches
                SET accepted_quantity = %s,
                    decision_notes = %s
                WHERE match_id = %s AND ngo_id = %s
                """,
                (accepted_quantity, remarks or None, match_id, ngo_id),
            )

            refresh_food_status(cursor, match_data["food_submission_id"])
            refresh_requirement_status(cursor, match_data["requirement_id"])

            create_ngo_notification(
                cursor,
                ngo_id,
                "Verification passed",
                (
                    f"On-site verification for recovery #{match_id} "
                    "passed all six mandatory checks. Pickup can now be confirmed."
                ),
                "VERIFICATION_PASSED",
                match_id,
            )

        else:
            cursor.execute(
                """
                UPDATE recovery_matches
                SET match_status = 'FAILED',
                    decision_at = NOW(),
                    decision_notes = %s
                WHERE match_id = %s
                  AND ngo_id = %s
                  AND match_status = 'ASSIGNED'
                """,
                (rejection_reason, match_id, ngo_id),
            )

            refresh_food_status(cursor, match_data["food_submission_id"])
            refresh_requirement_status(cursor, match_data["requirement_id"])

            create_ngo_notification(
                cursor,
                ngo_id,
                "Verification failed",
                (
                    f"On-site verification for recovery #{match_id} "
                    "failed. Pickup is disabled for this recovery."
                ),
                "VERIFICATION_FAILED",
                match_id,
            )

        mysql.connection.commit()

        if all_checks_passed:
            flash("Verification passed. You can now confirm pickup.", "success")
        else:
            flash(
                "Verification failed. Pickup has been disabled for this recovery.",
                "danger",
            )

        return _redirect_recovery()

    except ValueError as error:
        mysql.connection.rollback()
        flash(str(error), "warning")
        return _redirect_recovery()

    except Exception:
        mysql.connection.rollback()
        current_app.logger.exception("NGO on-site verification failed")
        flash("Unable to save the verification. Check the application log.", "danger")
        return _redirect_recovery()

    finally:
        cursor.close()


# ============================================================
# CONFIRM PICKUP
# ============================================================

@ngo_bp.route("/confirm-pickup/<int:match_id>", methods=["POST"])
@ngo_required
def confirm_pickup(match_id):
    ngo_id = session["ngo_id"]
    notes = request.form.get("notes", "").strip()
    cursor = get_cursor()

    try:
        cursor.execute(
            """
            SELECT
                rm.match_id,
                rm.food_submission_id,
                rm.ngo_id,
                rm.match_status,
                rm.accepted_quantity,
                fs.quantity_unit,
                fs.available_until
            FROM recovery_matches rm
            JOIN food_submissions fs
                ON fs.food_submission_id = rm.food_submission_id
            WHERE rm.match_id = %s
              AND rm.ngo_id = %s
            FOR UPDATE
            """,
            (match_id, ngo_id),
        )

        match_data = row_to_dict(cursor.fetchone(), cursor)

        if not match_data:
            flash("Recovery match not found.", "danger")
            return _redirect_recovery()

        if match_data["match_status"] != "ASSIGNED":
            flash("This recovery is not ready for pickup.", "warning")
            return _redirect_recovery()

        if (
            match_data.get("available_until")
            and match_data["available_until"] < datetime.now()
        ):
            raise ValueError("The recovery window has expired.")

        verification = get_latest_verification(cursor, match_id)

        if not verification or not verification_checks_passed(verification):
            flash(
                "Pickup is disabled because the latest verification did not pass every mandatory check.",
                "danger",
            )
            return _redirect_recovery()

        accepted_quantity = Decimal(
            str(verification.get("accepted_quantity") or 0)
        )

        if accepted_quantity <= 0:
            raise ValueError("A valid accepted quantity is required before pickup.")

        representative_id = get_or_create_active_representative(
            cursor,
            ngo_id,
        )["representative_id"]

        verification_id = verification["verification_id"]

        if match_has_collection(cursor, match_id):
            flash("Pickup has already been recorded for this recovery.", "info")
            return _redirect_recovery()

        collection_code = generate_collection_code()

        # Actual collection_records schema uses handover_notes.
        cursor.execute(
            """
            INSERT INTO collection_records (
                collection_code,
                food_submission_id,
                verification_id,
                ngo_id,
                representative_id,
                collected_quantity,
                quantity_unit,
                collection_datetime,
                handover_confirmation,
                handover_notes,
                status
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, NOW(), 1, %s, 'COLLECTED')
            """,
            (
                collection_code,
                match_data["food_submission_id"],
                verification_id,
                ngo_id,
                representative_id,
                accepted_quantity,
                match_data["quantity_unit"],
                notes or None,
            ),
        )

        refresh_food_status(cursor, match_data["food_submission_id"])

        create_ngo_notification(
            cursor,
            ngo_id,
            "Pickup confirmed",
            (
                f"Pickup for recovery #{match_id} has been recorded. "
                f"Collected quantity: {accepted_quantity:g} "
                f"{match_data['quantity_unit']}. You can now record distribution."
            ),
            "PICKUP_CONFIRMED",
            match_id,
        )

        mysql.connection.commit()
        flash(f"Pickup confirmed. Collection code: {collection_code}", "success")
        return _redirect_recovery()

    except ValueError as error:
        mysql.connection.rollback()
        flash(str(error), "warning")
        return _redirect_recovery()

    except Exception:
        mysql.connection.rollback()
        current_app.logger.exception("NGO pickup confirmation failed")
        flash("Unable to confirm pickup. Check the application log.", "danger")
        return _redirect_recovery()

    finally:
        cursor.close()


# ============================================================
# RECORD FOOD DISTRIBUTION
# ============================================================

@ngo_bp.route("/confirm-distribution/<int:match_id>", methods=["POST"])
@ngo_required
def confirm_distribution(match_id):
    ngo_id = session["ngo_id"]

    try:
        distributed_quantity = parse_decimal(
            request.form.get("distributed_quantity"),
            "distribution quantity",
        )
    except ValueError as error:
        flash(str(error), "danger")
        return _redirect_recovery()

    recipient_count = request.form.get("recipient_count", type=int)
    distribution_notes = request.form.get("distribution_notes", "").strip()
    cursor = get_cursor()

    try:
        cursor.execute(
            """
            SELECT
                rm.match_id,
                rm.food_submission_id,
                rm.ngo_id,
                rm.match_status,
                fs.quantity_unit
            FROM recovery_matches rm
            JOIN food_submissions fs
                ON fs.food_submission_id = rm.food_submission_id
            WHERE rm.match_id = %s
              AND rm.ngo_id = %s
            FOR UPDATE
            """,
            (match_id, ngo_id),
        )

        match_data = row_to_dict(cursor.fetchone(), cursor)

        if not match_data:
            flash("Recovery match not found.", "danger")
            return _redirect_recovery()

        cursor.execute(
            """
            SELECT cr.*
            FROM collection_records cr
            JOIN verification_records vr
                ON vr.verification_id = cr.verification_id
            WHERE vr.match_id = %s
              AND cr.ngo_id = %s
              AND cr.status = 'COLLECTED'
            ORDER BY cr.collection_datetime DESC, cr.collection_id DESC
            LIMIT 1
            FOR UPDATE
            """,
            (match_id, ngo_id),
        )

        collection = row_to_dict(cursor.fetchone(), cursor)

        if not collection:
            flash("Confirm pickup before recording distribution.", "warning")
            return _redirect_recovery()

        collection_id = collection["collection_id"]
        collected_quantity = Decimal(str(collection["collected_quantity"] or 0))

        cursor.execute(
            """
            SELECT COALESCE(SUM(distributed_quantity), 0)
                AS distributed_so_far
            FROM distribution_records
            WHERE collection_id = %s
              AND ngo_id = %s
              AND status IN ('DISTRIBUTED', 'PARTIALLY_DISTRIBUTED')
            """,
            (collection_id, ngo_id),
        )

        distribution_data = row_to_dict(cursor.fetchone(), cursor) or {}
        distributed_so_far = Decimal(
            str(distribution_data.get("distributed_so_far") or 0)
        )
        remaining_quantity = max(
            Decimal("0"),
            collected_quantity - distributed_so_far,
        )

        if remaining_quantity <= 0:
            flash("The entire collected quantity has already been distributed.", "info")
            return _redirect_recovery()

        if distributed_quantity <= 0 or distributed_quantity > remaining_quantity:
            raise ValueError(
                "Enter a distribution quantity greater than zero and no greater than the remaining collected quantity."
            )

        if recipient_count is None or recipient_count <= 0:
            raise ValueError("Enter a valid number of recipients.")

        new_total_distributed = distributed_so_far + distributed_quantity
        fully_distributed = new_total_distributed >= collected_quantity

        distribution_status = (
            "DISTRIBUTED" if fully_distributed else "PARTIALLY_DISTRIBUTED"
        )

        distribution_code = generate_distribution_code()

        # Actual distribution_records schema uses distribution_notes
        # and requires distribution_confirmation.
        cursor.execute(
            """
            INSERT INTO distribution_records (
                distribution_code,
                food_submission_id,
                collection_id,
                ngo_id,
                distributed_quantity,
                quantity_unit,
                recipient_count,
                distribution_datetime,
                distribution_notes,
                distribution_confirmation,
                status
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, NOW(), %s, 1, %s)
            """,
            (
                distribution_code,
                match_data["food_submission_id"],
                collection_id,
                ngo_id,
                distributed_quantity,
                match_data["quantity_unit"],
                recipient_count,
                distribution_notes or None,
                distribution_status,
            ),
        )

        remaining_after_distribution = max(
            Decimal("0"),
            collected_quantity - new_total_distributed,
        )

        if fully_distributed:
            cursor.execute(
                """
                UPDATE recovery_matches
                SET match_status = 'COMPLETED',
                    decision_at = NOW()
                WHERE match_id = %s
                  AND ngo_id = %s
                  AND match_status = 'ASSIGNED'
                """,
                (match_id, ngo_id),
            )

            notification_title = "Distribution completed"
            notification_message = (
                f"Recovery #{match_id} has been fully distributed. "
                f"Quantity in this entry: {distributed_quantity:g} "
                f"{match_data['quantity_unit']}. Recipients: {recipient_count}."
            )
            notification_type = "DISTRIBUTION_COMPLETED"

        else:
            notification_title = "Partial distribution recorded"
            notification_message = (
                f"Distribution for recovery #{match_id} has been recorded. "
                f"Quantity in this entry: {distributed_quantity:g} "
                f"{match_data['quantity_unit']}. Recipients: {recipient_count}. "
                f"Remaining collected balance: {remaining_after_distribution:g} "
                f"{match_data['quantity_unit']}."
            )
            notification_type = "PARTIAL_DISTRIBUTION"

        refresh_food_status(cursor, match_data["food_submission_id"])

        create_ngo_notification(
            cursor,
            ngo_id,
            notification_title,
            notification_message,
            notification_type,
            match_id,
        )

        mysql.connection.commit()

        if fully_distributed:
            flash("Distribution completed successfully.", "success")
        else:
            flash(
                f"Partial distribution recorded. Remaining quantity: "
                f"{remaining_after_distribution:g} {match_data['quantity_unit']}.",
                "success",
            )

        return _redirect_recovery()

    except ValueError as error:
        mysql.connection.rollback()
        flash(str(error), "warning")
        return _redirect_recovery()

    except Exception:
        mysql.connection.rollback()
        current_app.logger.exception("NGO distribution recording failed")
        flash("Unable to record distribution. Check the application log.", "danger")
        return _redirect_recovery()

    finally:
        cursor.close()


# ============================================================
# RECOVERY MANAGEMENT
# ============================================================

@ngo_bp.route("/recovery-management", methods=["GET"])
@ngo_required
def recovery_management():
    ngo_id = session["ngo_id"]
    cursor = get_cursor()

    try:
        cursor.execute(
            """
            SELECT
                rm.*,
                fs.food_submission_id,
                fs.food_type,
                fs.quantity,
                fs.quantity_unit,
                fs.status AS food_status,
                fs.created_at,
                fs.recovery_id,
                fs.preparation_date,
                fs.preparation_time,
                fs.served_to_customers,
                fs.applicable_consumption_date,
                fs.applicable_consumption_time,
                fs.available_from,
                fs.available_until,
                fs.donor_notes,
                dapp.business_name,
                CONCAT_WS(', ', dapp.address, dapp.city) AS location
            FROM recovery_matches rm
            JOIN food_submissions fs
                ON fs.food_submission_id = rm.food_submission_id
            LEFT JOIN donor_accounts da
                ON da.donor_id = fs.donor_id
            LEFT JOIN donor_applications dapp
                ON dapp.donor_application_id = da.donor_application_id
            WHERE rm.ngo_id = %s
              AND rm.match_status IN (
                  'ASSIGNED', 'COMPLETED', 'FAILED', 'CANCELLED'
              )
            ORDER BY rm.match_id DESC
            """,
            (ngo_id,),
        )

        match_rows = cursor.fetchall()
        recovery_records = []

        for match_row in match_rows:
            recovery = row_to_dict(match_row, cursor)
            match_id = recovery["match_id"]

            verification = get_latest_verification(cursor, match_id)
            recovery["verification"] = verification
            recovery["verification_passed"] = verification_checks_passed(
                verification
            )

            collection = None

            if verification:
                collection = execute_one(
                    cursor,
                    """
                    SELECT *
                    FROM collection_records
                    WHERE verification_id = %s
                      AND ngo_id = %s
                      AND status = 'COLLECTED'
                    ORDER BY collection_datetime DESC, collection_id DESC
                    LIMIT 1
                    """,
                    (verification["verification_id"], ngo_id),
                )

            recovery["collection"] = collection
            distributed_quantity = Decimal("0")

            if collection:
                distribution_data = execute_one(
                    cursor,
                    """
                    SELECT COALESCE(SUM(distributed_quantity), 0)
                        AS distributed_quantity
                    FROM distribution_records
                    WHERE collection_id = %s
                      AND ngo_id = %s
                      AND status IN ('DISTRIBUTED', 'PARTIALLY_DISTRIBUTED')
                    """,
                    (collection["collection_id"], ngo_id),
                ) or {}

                distributed_quantity = Decimal(
                    str(distribution_data.get("distributed_quantity") or 0)
                )

            recovery["distributed_quantity"] = distributed_quantity

            collected_quantity = Decimal(
                str((collection or {}).get("collected_quantity") or 0)
            )

            recovery["quantity_remaining"] = max(
                Decimal("0"),
                collected_quantity - distributed_quantity,
            )

            recovery_records.append(recovery)

        return render_template(
            "recovery_management.html",
            recovery_records=recovery_records,
            recoveries=recovery_records,
            matches=recovery_records,
        )

    except Exception:
        current_app.logger.exception("NGO recovery management failed")
        flash("Unable to load recovery management.", "danger")
        return redirect(url_for("ngo.dashboard"))

    finally:
        cursor.close()


# ============================================================
# BATCH VERIFICATIONS
# ============================================================

@ngo_bp.route("/batch-verifications", methods=["GET"])
@ngo_required
def batch_verifications():
    ngo_id = session["ngo_id"]
    cursor = get_cursor()

    try:
        # Removed da.business_name because the column was confirmed
        # missing in the current database.
        cursor.execute(
            """
            SELECT
                rm.*,
                fs.food_submission_id,
                fs.food_type,
                fs.quantity,
                fs.quantity_unit,
                fs.status AS food_status,
                fs.created_at
            FROM recovery_matches rm
            JOIN food_submissions fs
                ON fs.food_submission_id = rm.food_submission_id
            WHERE rm.ngo_id = %s
              AND rm.match_status = 'ASSIGNED'
              AND fs.status NOT IN (
                  'CANCELLED', 'EXPIRED', 'VERIFICATION_FAILED'
              )
            ORDER BY rm.match_id DESC
            """,
            (ngo_id,),
        )

        match_rows = cursor.fetchall()
        verification_records = []

        for match_row in match_rows:
            record = row_to_dict(match_row, cursor)
            verification = get_latest_verification(
                cursor,
                record["match_id"],
            )

            record["verification"] = verification
            record["verification_passed"] = verification_checks_passed(
                verification
            )
            record["pickup_authorized"] = record["verification_passed"]
            verification_records.append(record)

        return render_template(
            "ngo_batch_verifications.html",
            verification_records=verification_records,
            verifications=verification_records,
            records=verification_records,
        )

    except Exception:
        current_app.logger.exception("NGO batch verifications failed")
        flash("Unable to load batch verifications.", "danger")
        return _redirect_recovery()

    finally:
        cursor.close()


# ============================================================
# NGO NOTIFICATIONS
# ============================================================

@ngo_bp.route("/notifications", methods=["GET"])
@ngo_required
def notifications():
    ngo_id = session["ngo_id"]
    cursor = get_cursor()

    try:
        notification_rows = execute_all(
            cursor,
            """
            SELECT *
            FROM ngo_notifications
            WHERE ngo_id = %s
            ORDER BY is_read ASC, created_at DESC, notification_id DESC
            """,
            (ngo_id,),
        )

        unread_data = execute_one(
            cursor,
            """
            SELECT COUNT(*) AS unread_count
            FROM ngo_notifications
            WHERE ngo_id = %s AND is_read = 0
            """,
            (ngo_id,),
        ) or {}

        return render_template(
            "ngo_notifications.html",
            notifications=notification_rows,
            unread_count=int(unread_data.get("unread_count") or 0),
        )

    except Exception:
        current_app.logger.exception("Unable to load NGO notifications")
        flash("Unable to load notifications.", "danger")
        return _redirect_recovery()

    finally:
        cursor.close()


@ngo_bp.route(
    "/notifications/<int:notification_id>/read",
    methods=["POST"],
)
@ngo_required
def mark_notification_read(notification_id):
    ngo_id = session["ngo_id"]
    cursor = get_cursor()

    try:
        cursor.execute(
            """
            UPDATE ngo_notifications
            SET is_read = 1, read_at = NOW()
            WHERE notification_id = %s
              AND ngo_id = %s
              AND is_read = 0
            """,
            (notification_id, ngo_id),
        )

        mysql.connection.commit()
        flash("Notification marked as read.", "success")

    except Exception:
        mysql.connection.rollback()
        current_app.logger.exception("Unable to mark NGO notification as read")
        flash("Unable to update the notification.", "danger")

    finally:
        cursor.close()

    return redirect(url_for("ngo.notifications"))


@ngo_bp.route("/notifications/read-all", methods=["POST"])
@ngo_required
def mark_all_notifications_read():
    ngo_id = session["ngo_id"]
    cursor = get_cursor()

    try:
        cursor.execute(
            """
            UPDATE ngo_notifications
            SET is_read = 1, read_at = NOW()
            WHERE ngo_id = %s AND is_read = 0
            """,
            (ngo_id,),
        )

        mysql.connection.commit()
        flash("All notifications have been marked as read.", "success")

    except Exception:
        mysql.connection.rollback()
        current_app.logger.exception(
            "Unable to mark all NGO notifications as read"
        )
        flash("Unable to update notifications.", "danger")

    finally:
        cursor.close()

    return redirect(url_for("ngo.notifications"))


# ============================================================
# NGO PROFILE
# ============================================================

@ngo_bp.route("/profile", methods=["GET"])
@ngo_required
def profile():
    ngo_id = session["ngo_id"]
    cursor = get_cursor()

    try:
        # Explicit aliases prevent duplicate column names from
        # overwriting each other in the resulting dictionary.
        ngo = execute_one(
            cursor,
            """
            SELECT
                na.*,
                napp.ngo_name,
                napp.registered_address,
                napp.city,
                napp.state,
                napp.postal_code,
                napp.authorized_representative_name,
                napp.phone AS application_phone,
                napp.email AS application_email,
                napp.application_status
            FROM ngo_accounts AS na
            JOIN ngo_applications AS napp
                ON napp.ngo_application_id = na.ngo_application_id
            WHERE na.ngo_id = %s
            LIMIT 1
            """,
            (ngo_id,),
        )

        if not ngo:
            flash("NGO profile not found.", "danger")
            return redirect(url_for("ngo.dashboard"))

        return render_template(
            "ngo_profile.html",
            ngo=ngo,
            profile=ngo,
        )

    except Exception:
        mysql.connection.rollback()
        current_app.logger.exception("NGO profile loading failed")
        flash("Unable to load NGO profile. Check the terminal error.", "danger")
        return redirect(url_for("ngo.dashboard"))

    finally:
        cursor.close()