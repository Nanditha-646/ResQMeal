from functools import wraps
from datetime import datetime
import random
import string
import secrets
import logging
import math
import re

from flask import (
    Blueprint,
    abort,
    render_template,
    request,
    redirect,
    url_for,
    session,
    flash,
)

from werkzeug.security import (
    generate_password_hash,
    check_password_hash,
)

from app.db import mysql
from app.otp import issue_code, verify_code, OtpError
from app.security import (
    login_lock_minutes,
    record_login_failure,
    clear_login_failures,
)
from app.validation import normalize_phone, is_valid_email


donor_bp = Blueprint("donor", __name__, url_prefix="/donor")
logger = logging.getLogger(__name__)


# =========================================================
# DONOR LOGIN CHECK
# =========================================================

def donor_required(view_function):
    @wraps(view_function)
    def wrapped_view(*args, **kwargs):
        if not session.get("donor_authenticated"):
            return redirect(url_for("donor.login"))

        return view_function(*args, **kwargs)

    return wrapped_view


# =========================================================
# NGO NOTIFICATION HELPERS
# =========================================================

def create_match_notification(
    cursor,
    ngo_id,
    match_id,
    match_code,
    recovery_id,
    food_type,
    quantity,
    quantity_unit,
    match_score,
):
    """
    Create a recovery recommendation notification only if one
    does not already exist for this NGO and match.
    """
    cursor.execute(
        """
        SELECT notification_id
        FROM ngo_notifications
        WHERE ngo_id = %s
          AND related_match_id = %s
          AND notification_type = 'RECOVERY_RECOMMENDATION'
        LIMIT 1
        """,
        (ngo_id, match_id),
    )

    if cursor.fetchone():
        return False

    title = "New Recovery Recommendation"

    message = (
        "A food recovery opportunity has been recommended for your NGO. "
        f"Recovery ID: {recovery_id}. "
        f"Food type: {food_type}. "
        f"Available quantity: {quantity} {quantity_unit}. "
        f"Match code: {match_code}. "
        f"Compatibility score: {match_score}%. "
        "Please review this opportunity in Recovery Matches. "
        "The recommendation is subject to availability and on-site verification."
    )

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
        VALUES (
            %s,
            'RECOVERY_RECOMMENDATION',
            %s,
            %s,
            %s,
            0,
            NOW()
        )
        """,
        (
            ngo_id,
            title,
            message,
            match_id,
        ),
    )

    return True



def score_requirement(food, requirement, now):
    """
    Score how well one NGO requirement fits a food batch, from 0 to 100.
    Returns None when the NGO can't use the food at all.
    """
    preference = requirement["food_type_preference"]

    # Hard rules: an NGO can't use food of the wrong type, and
    # quantities in different units can't be compared.
    if preference not in ("ANY", food["food_type"]):
        return None

    if requirement["quantity_unit"] != food["quantity_unit"]:
        return None

    quantity_score = 0.0
    food_type_score = 100.0
    urgency_score = 0.0
    availability_score = 0.0

    # Quantity compatibility.
    required_quantity = float(requirement["required_quantity"])
    food_quantity = float(food["quantity"])

    if required_quantity > 0 and food_quantity >= required_quantity:
        quantity_score = 100.0

    elif required_quantity > 0 and food_quantity > 0:
        quantity_score = round(
            food_quantity / required_quantity * 100,
            2,
        )

    # Urgency score.
    required_by = requirement["required_by"]

    hours_remaining = (
        required_by - now
    ).total_seconds() / 3600

    if hours_remaining <= 0:
        urgency_score = 0.0
    elif hours_remaining <= 2:
        urgency_score = 100.0
    elif hours_remaining <= 6:
        urgency_score = 80.0
    elif hours_remaining <= 12:
        urgency_score = 60.0
    elif hours_remaining <= 24:
        urgency_score = 40.0
    else:
        urgency_score = 20.0

    # Availability compatibility.
    availability_start = food["available_from"]
    availability_end = food["available_until"]

    if availability_start <= required_by <= availability_end:
        availability_score = 100.0
    elif required_by > availability_end:
        # Still usable, but the NGO must collect before the window ends,
        # which is earlier than it needs the food.
        availability_score = 70.0
    else:
        availability_score = 0.0

    distance_km = None

    # Preserve the existing weighted matching formula.
    match_score = round(
        quantity_score * 0.30
        + food_type_score * 0.30
        + urgency_score * 0.20
        + availability_score * 0.20,
        2,
    )

    reasons = []

    if quantity_score >= 100:
        reasons.append(
            "quantity requirement is fully compatible"
        )
    else:
        reasons.append(
            "available quantity partially meets the requirement"
        )

    reasons.append(
        "food type preference is compatible"
    )

    if urgency_score >= 80:
        reasons.append(
            "recovery requirement is time-sensitive"
        )
    elif urgency_score >= 40:
        reasons.append(
            "recovery requirement has moderate urgency"
        )
    else:
        reasons.append(
            "recovery requirement has lower urgency"
        )

    if availability_score == 100:
        reasons.append(
            "food is available at the required recovery time"
        )
    elif availability_score == 70:
        reasons.append(
            "food must be collected before its window ends, "
            "earlier than the required time"
        )
    else:
        reasons.append(
            "food becomes available only after the required time"
        )

    return {
        "requirement": requirement,
        "match_score": match_score,
        "quantity_score": quantity_score,
        "food_type_score": food_type_score,
        "urgency_score": urgency_score,
        "availability_score": availability_score,
        "distance_km": distance_km,
        "recommendation_reason": "; ".join(reasons),
    }


# =========================================================
# DONOR REGISTRATION
# =========================================================

DONOR_TYPES = {
    "hotel": "HOTEL",
    "restaurant": "RESTAURANT",
    "event": "EVENT_PARTY",
}

HOTEL_CATEGORIES = [
    ("BUDGET", "Budget"),
    ("THREE_STAR", "3 star"),
    ("FOUR_STAR", "4 star"),
    ("FIVE_STAR", "5 star"),
]

SERVICE_TYPES = [
    ("DINE_IN", "Dine-in"),
    ("TAKEAWAY", "Takeaway"),
    ("BOTH", "Dine-in and takeaway"),
]

EVENT_TYPES = [
    (name, name)
    for name in ("Wedding", "Birthday", "Corporate", "Religious", "Other")
]

FSSAI_PATTERN = re.compile(r"^\d{14}$")
POSTAL_CODE_PATTERN = re.compile(r"^\d{6}$")


def parse_count(value, label, minimum):
    if not value:
        return None

    if not value.isdigit() or int(value) < minimum:
        raise ValueError(f"Enter a valid {label}.")

    return int(value)


def read_donor_details(business_type, include_phone=True):
    """
    Read and check the registration fields for one donor type.
    Returns the values to save, or raises ValueError with a message.
    """
    field = lambda name: request.form.get(name, "").strip()

    values = {
        "owner": field("owner"),
        "email": field("email"),
        "address": field("address"),
        "city": field("city"),
        "state": field("state"),
        "postal_code": field("postal_code"),
        "business_name": field("business_name"),
        "year_established": None,
        "hotel_category": None,
        "room_count": None,
        "banquet_capacity": None,
        "cuisine_type": None,
        "seating_capacity": None,
        "service_type": None,
        "fssai_license_number": None,
        "event_name": None,
        "event_type": None,
        "event_date": None,
        "event_start_time": None,
        "event_end_time": None,
        "expected_guests": None,
    }

    is_event = business_type == "EVENT_PARTY"
    owner_label = "organiser name" if is_event else "owner or manager name"

    if not values["owner"]:
        raise ValueError(f"Enter the {owner_label}.")

    if include_phone:
        values["phone"] = normalize_phone(field("phone"))

    if not is_valid_email(values["email"]):
        raise ValueError("Enter a valid email address.")

    if not values["address"] or not values["state"] or not values["city"]:
        raise ValueError("Enter the address, state and city.")

    if values["postal_code"] and not POSTAL_CODE_PATTERN.match(values["postal_code"]):
        raise ValueError("Enter a valid 6-digit postal code.")

    if is_event:
        values["event_name"] = field("event_name")
        values["event_type"] = field("event_type")

        if not values["event_name"]:
            raise ValueError("Enter the event name.")

        if values["event_type"] not in dict(EVENT_TYPES):
            raise ValueError("Select the event type.")

        try:
            values["event_date"] = datetime.strptime(field("event_date"), "%Y-%m-%d").date()
            values["event_start_time"] = datetime.strptime(field("event_start_time"), "%H:%M").time()
            values["event_end_time"] = datetime.strptime(field("event_end_time"), "%H:%M").time()
        except ValueError:
            raise ValueError("Enter the event date, start time and end time.")

        if values["event_date"] < datetime.now().date():
            raise ValueError("The event date can't be in the past.")

        if values["event_start_time"] == values["event_end_time"]:
            raise ValueError("The end time must be different from the start time.")

        values["expected_guests"] = parse_count(field("expected_guests"), "number of guests", 1)

        if values["expected_guests"] is None:
            raise ValueError("Enter the expected number of guests.")

        # Event donors have no business, so the event name is shown as their name.
        values["business_name"] = values["event_name"]
        return values

    business = "hotel" if business_type == "HOTEL" else "restaurant"

    if not values["business_name"]:
        raise ValueError(f"Enter the {business} name.")

    year = field("year_established")

    if year:
        if not year.isdigit() or not 1800 <= int(year) <= datetime.now().year:
            raise ValueError("Enter a valid year established.")
        values["year_established"] = int(year)

    values["fssai_license_number"] = field("fssai_license_number")

    if not FSSAI_PATTERN.match(values["fssai_license_number"]):
        raise ValueError("Enter the 14-digit FSSAI licence number.")

    if business_type == "HOTEL":
        values["hotel_category"] = field("hotel_category")

        if values["hotel_category"] not in dict(HOTEL_CATEGORIES):
            raise ValueError("Select the hotel category.")

        values["room_count"] = parse_count(field("room_count"), "number of rooms", 1)

        if values["room_count"] is None:
            raise ValueError("Enter the number of rooms.")

        values["banquet_capacity"] = parse_count(field("banquet_capacity"), "banquet capacity", 0)

    else:
        values["cuisine_type"] = field("cuisine_type")
        values["service_type"] = field("service_type")

        if not values["cuisine_type"]:
            raise ValueError("Enter the cuisine type.")

        values["seating_capacity"] = parse_count(field("seating_capacity"), "seating capacity", 1)

        if values["seating_capacity"] is None:
            raise ValueError("Enter the seating capacity.")

        if values["service_type"] not in dict(SERVICE_TYPES):
            raise ValueError("Select the service type.")

    return values


def generate_application_code(cursor):
    for _ in range(20):
        candidate = "APP-" + "".join(
            random.choices(
                string.ascii_uppercase + string.digits,
                k=8,
            )
        )

        cursor.execute(
            """
            SELECT donor_application_id
            FROM donor_applications
            WHERE application_code = %s
            LIMIT 1
            """,
            (candidate,),
        )

        if not cursor.fetchone():
            return candidate

    raise Exception("Unable to generate a unique application code.")


def phone_already_registered(cursor, phone, email):
    cursor.execute(
        """
        SELECT donor_application_id
        FROM donor_applications
        WHERE REPLACE(phone, ' ', '') = %s OR email = %s
        LIMIT 1
        """,
        (phone, email),
    )

    return cursor.fetchone() is not None


@donor_bp.route("/register")
def register():
    return render_template("donor_register_choose.html")


@donor_bp.route("/register/<donor_type>", methods=["GET", "POST"])
def register_type(donor_type):

    business_type = DONOR_TYPES.get(donor_type)

    if not business_type:
        abort(404)

    is_event = business_type == "EVENT_PARTY"
    code_phone = session.get("event_code_phone") if is_event else None

    def show_form(code_sent=False):
        return render_template(
            "donor_registration.html",
            donor_type=donor_type,
            hotel_categories=HOTEL_CATEGORIES,
            service_types=SERVICE_TYPES,
            event_types=EVENT_TYPES,
            code_sent=code_sent,
            today=datetime.now().date().isoformat(),
            current_year=datetime.now().year,
        )

    if request.method == "GET":
        return show_form()

    action = request.form.get("action", "submit")
    cursor = None

    try:
        cursor = mysql.connection.cursor()

        # Event organisers prove their mobile number before submitting.
        if is_event and action == "send_code":
            phone = normalize_phone(request.form.get("phone", ""))

            if phone_already_registered(cursor, phone, ""):
                raise ValueError(
                    "An application with this mobile number already exists."
                )

            try:
                issue_code(cursor, "EVENT_REGISTRATION_PHONE", int(phone), phone)
            except OtpError as error:
                flash(str(error), "error")
                return show_form(code_sent=code_phone == phone)

            mysql.connection.commit()
            session["event_code_phone"] = phone

            flash("We sent a 6-digit code to your mobile number.", "success")
            return show_form(code_sent=True)

        values = read_donor_details(business_type)
        phone = values["phone"]
        code_sent = is_event and code_phone == phone

        if phone_already_registered(cursor, phone, values["email"]):
            raise ValueError(
                "An application with this mobile number or email already exists."
            )

        if is_event:
            if not code_sent:
                raise ValueError("Send a code to your mobile number and enter it before submitting.")

            try:
                verify_code(
                    cursor,
                    "EVENT_REGISTRATION_PHONE",
                    int(phone),
                    request.form.get("otp", ""),
                )
            except OtpError as error:
                mysql.connection.commit()
                flash(str(error), "error")
                return show_form(code_sent=True)

        cursor.execute(
            """
            INSERT INTO donor_applications (
                application_code,
                business_name,
                business_type,
                owner,
                phone,
                email,
                address,
                city,
                state,
                postal_code,
                year_established,
                hotel_category,
                room_count,
                banquet_capacity,
                cuisine_type,
                seating_capacity,
                service_type,
                fssai_license_number,
                event_name,
                event_type,
                event_date,
                event_start_time,
                event_end_time,
                expected_guests,
                application_status
            )
            VALUES (
                %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s, %s,
                'PENDING'
            )
            """,
            (
                generate_application_code(cursor),
                values["business_name"],
                business_type,
                values["owner"],
                phone,
                values["email"],
                values["address"],
                values["city"],
                values["state"],
                values["postal_code"] or None,
                values["year_established"],
                values["hotel_category"],
                values["room_count"],
                values["banquet_capacity"],
                values["cuisine_type"],
                values["seating_capacity"],
                values["service_type"],
                values["fssai_license_number"],
                values["event_name"],
                values["event_type"],
                values["event_date"],
                values["event_start_time"],
                values["event_end_time"],
                values["expected_guests"],
            ),
        )

        mysql.connection.commit()
        session.pop("event_code_phone", None)

        if is_event:
            flash(
                "Your event is registered and your mobile number is verified. "
                "After the ResQMeal team approves it, log in with your mobile number and a code.",
                "success",
            )
        else:
            flash(
                "Registration submitted successfully. "
                "Your application is now pending Admin verification.",
                "success",
            )

        return redirect(url_for("donor.register"))

    except ValueError as error:
        if mysql.connection:
            mysql.connection.rollback()

        flash(str(error), "error")

        try:
            posted_phone = normalize_phone(request.form.get("phone", ""))
        except ValueError:
            posted_phone = None

        return show_form(code_sent=bool(is_event and code_phone and code_phone == posted_phone))

    except Exception:
        if mysql.connection:
            mysql.connection.rollback()

        logger.exception("Donor registration failed")
        flash("Unable to submit the registration. Please try again.", "error")
        return show_form()

    finally:
        if cursor:
            cursor.close()


# =========================================================
# EVENT / PARTY MOBILE VERIFICATION
# =========================================================

@donor_bp.route("/event-mobile-verification", methods=["GET", "POST"])
def event_mobile_verification():

    application_id = session.get("event_application_id")

    if not application_id:
        flash("No event verification session was found.", "error")
        return redirect(url_for("donor.register"))

    cursor = None

    try:
        cursor = mysql.connection.cursor()

        cursor.execute(
            """
            SELECT
                donor_application_id,
                application_code,
                business_name,
                phone,
                application_status
            FROM donor_applications
            WHERE donor_application_id = %s
            LIMIT 1
            """,
            (application_id,),
        )

        application = cursor.fetchone()

        if not application:
            flash("Application could not be found.", "error")
            return redirect(url_for("donor.register"))

        if request.method == "POST":

            if application["application_status"] != "PENDING_MOBILE_VERIFICATION":
                session.pop("event_application_id", None)
                flash("This mobile number is already verified.", "success")
                return redirect(url_for("donor.register"))

            try:
                if request.form.get("action") == "resend":
                    issue_code(
                        cursor,
                        "EVENT_REGISTRATION",
                        application_id,
                        application["phone"],
                    )
                    flash("A new code has been sent.", "success")

                else:
                    verify_code(
                        cursor,
                        "EVENT_REGISTRATION",
                        application_id,
                        request.form.get("otp", ""),
                    )

                    cursor.execute(
                        """
                        UPDATE donor_applications
                        SET application_status = 'PENDING'
                        WHERE donor_application_id = %s
                          AND application_status = 'PENDING_MOBILE_VERIFICATION'
                        """,
                        (application_id,),
                    )

                    mysql.connection.commit()
                    session.pop("event_application_id", None)

                    flash(
                        "Mobile number verified successfully. "
                        "Your application has been submitted for Admin verification.",
                        "success",
                    )

                    return redirect(url_for("donor.register"))

            except OtpError as error:
                flash(str(error), "error")

            # Keeps the attempt count or the new code.
            mysql.connection.commit()
            return redirect(url_for("donor.event_mobile_verification"))

        return render_template(
            "event_mobile_verification.html",
            application=application,
        )

    except Exception:
        if mysql.connection:
            mysql.connection.rollback()

        logger.exception("Event mobile verification failed")

        return (
            "Unable to verify the mobile number. Please try again.",
            500,
        )

    finally:
        if cursor:
            cursor.close()


# =========================================================
# DONOR ACCOUNT ACTIVATION
# =========================================================

@donor_bp.route("/activate", methods=["GET", "POST"])
def activate():

    if request.method == "GET":
        return render_template(
            "donor_activation.html",
            code_phone=session.get("donor_activation_phone"),
        )

    action = request.form.get("action", "activate")

    try:
        phone = normalize_phone(request.form.get("phone", ""))
    except ValueError as error:
        flash(str(error), "error")
        return redirect(url_for("donor.activate"))

    cursor = None

    try:
        cursor = mysql.connection.cursor()

        cursor.execute(
            """
            SELECT
                da.donor_id,
                da.account_status,
                da.donor_code,
                dapp.donor_application_id,
                dapp.application_status,
                dapp.business_type,
                dapp.phone,
                dapp.business_name
            FROM donor_accounts da
            INNER JOIN donor_applications dapp
                ON da.donor_application_id = dapp.donor_application_id
            WHERE REPLACE(dapp.phone, ' ', '') = %s
            LIMIT 1
            """,
            (phone,),
        )

        donor = cursor.fetchone()

        if not donor:
            flash(
                "No donor account was found for this mobile number.",
                "error",
            )
            return redirect(url_for("donor.activate"))

        if donor["business_type"] == "EVENT_PARTY":
            flash(
                "Event organisers don't create a password. Log in with a code instead.",
                "success",
            )
            return redirect(url_for("donor.code_login"))

        if donor["application_status"] != "APPROVED":
            flash(
                "Your application has not been approved by Admin yet.",
                "error",
            )
            return redirect(url_for("donor.activate"))

        if donor["account_status"] == "ACTIVE":
            flash(
                "This donor account is already active. Please use Donor Login.",
                "error",
            )
            return redirect(url_for("donor.login"))

        if donor["account_status"] != "PENDING":
            flash(
                "This donor account cannot currently be activated.",
                "error",
            )
            return redirect(url_for("donor.activate"))

        # Step 1: prove the person owns the registered phone number.
        if action == "send_code":
            issue_code(
                cursor,
                "DONOR_ACTIVATION",
                donor["donor_application_id"],
                phone,
            )
            mysql.connection.commit()

            session["donor_activation_phone"] = phone
            flash("We sent a 6-digit code to your registered mobile number.", "success")
            return redirect(url_for("donor.activate"))

        # Step 2: the code and the new password together.
        new_password = request.form.get("new_password", "")
        confirm_password = request.form.get("confirm_password", "")

        if not new_password or not confirm_password:
            flash("Both password fields are required.", "error")
            return redirect(url_for("donor.activate"))

        if new_password != confirm_password:
            flash("Passwords do not match.", "error")
            return redirect(url_for("donor.activate"))

        if len(new_password) < 8:
            flash("Password must contain at least 8 characters.", "error")
            return redirect(url_for("donor.activate"))

        verify_code(
            cursor,
            "DONOR_ACTIVATION",
            donor["donor_application_id"],
            request.form.get("code", ""),
        )

        cursor.execute(
            """
            UPDATE donor_accounts
            SET password_hash = %s,
                account_status = 'ACTIVE',
                activated_at = NOW()
            WHERE donor_id = %s
            """,
            (
                generate_password_hash(new_password),
                donor["donor_id"],
            ),
        )

        mysql.connection.commit()
        session.pop("donor_activation_phone", None)

        flash(
            "Donor account activated successfully. "
            "You can now log in using your registered mobile number and password.",
            "success",
        )

        return redirect(url_for("donor.login"))

    except OtpError as error:
        mysql.connection.commit()
        flash(str(error), "error")
        return redirect(url_for("donor.activate"))

    except Exception:
        if mysql.connection:
            mysql.connection.rollback()

        logger.exception("Donor activation failed")

        flash("Unable to activate the account. Please try again.", "error")
        return redirect(url_for("donor.activate"))

    finally:
        if cursor:
            cursor.close()


# =========================================================
# DONOR LOGIN
# =========================================================

@donor_bp.route("/login", methods=["GET", "POST"])
def login():

    if session.get("donor_authenticated"):
        return redirect(url_for("donor.dashboard"))

    message = ""

    if request.method == "POST":

        password = request.form.get("password", "")

        try:
            phone = normalize_phone(request.form.get("phone", ""))
        except ValueError:
            phone = ""

        if not phone or not password:
            message = "Enter your registered 10-digit mobile number and password."

        else:
            cursor = None
            throttle_key = f"donor:{phone}"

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
                            da.donor_id,
                            da.donor_code,
                            da.username,
                            da.password_hash,
                            da.account_status,
                            dapp.business_name,
                            dapp.business_type,
                            dapp.phone,
                            dapp.application_status
                        FROM donor_accounts da
                        INNER JOIN donor_applications dapp
                            ON da.donor_application_id = dapp.donor_application_id
                        WHERE REPLACE(dapp.phone, ' ', '') = %s
                        LIMIT 1
                        """,
                        (phone,),
                    )

                    donor = cursor.fetchone()

                    if donor and donor["business_type"] == "EVENT_PARTY":
                        message = (
                            "Event organisers log in with a code. "
                            "Use \"Log in with a code\" below."
                        )

                    elif donor and donor["account_status"] == "PENDING":
                        message = (
                            "Your donor account is pending activation. "
                            "Please activate your account first."
                        )

                    elif (
                        not donor
                        or not donor["password_hash"]
                        or not check_password_hash(donor["password_hash"], password)
                    ):
                        record_login_failure(cursor, throttle_key)
                        mysql.connection.commit()
                        message = "Invalid mobile number or password."

                    elif donor["application_status"] != "APPROVED":
                        message = (
                            "Your donor application has not been approved."
                        )

                    elif donor["account_status"] != "ACTIVE":
                        message = "This donor account is not active."

                    else:
                        clear_login_failures(cursor, throttle_key)

                        session.clear()

                        session["donor_authenticated"] = True
                        session["donor_id"] = donor["donor_id"]
                        session["donor_code"] = donor["donor_code"]
                        session["donor_username"] = donor["username"]
                        session["donor_business_name"] = donor["business_name"]

                        cursor.execute(
                            """
                            UPDATE donor_accounts
                            SET last_login_at = NOW()
                            WHERE donor_id = %s
                            """,
                            (donor["donor_id"],),
                        )

                        mysql.connection.commit()

                        return redirect(url_for("donor.dashboard"))

            except Exception:
                logger.exception("Donor login failed")
                message = "Login could not be completed. Please try again."

            finally:
                if cursor:
                    cursor.close()

    return render_template(
        "donor_login.html",
        message=message,
    )


# =========================================================
# DECLARE SURPLUS
# =========================================================

@donor_bp.route("/declare-surplus", methods=["GET", "POST"])
@donor_required
def declare_surplus():

    if request.method == "GET":
        return render_template("declare_surplus.html")

    food_type = request.form.get("food_type", "").strip()
    quantity_value = request.form.get("quantity", "").strip()
    quantity_unit = request.form.get("quantity_unit", "").strip()
    preparation_date = request.form.get("preparation_date", "").strip()
    preparation_time = request.form.get("preparation_time", "").strip()

    served_to_customers = request.form.get(
        "served_to_customers", ""
    ).strip()

    handling_information = request.form.get(
        "handling_information", ""
    ).strip()

    storage_handling_information = request.form.get(
        "storage_handling_information", ""
    ).strip()

    applicable_consumption_date = request.form.get(
        "applicable_consumption_date", ""
    ).strip()

    applicable_consumption_time = request.form.get(
        "applicable_consumption_time", ""
    ).strip()

    available_from = request.form.get("available_from", "").strip()
    available_until = request.form.get("available_until", "").strip()
    donor_declaration = request.form.get("donor_declaration")
    donor_notes = request.form.get("donor_notes", "").strip()

    if food_type not in ("VEGETARIAN", "NON_VEGETARIAN"):
        flash("Please select a valid food type.", "error")
        return redirect(url_for("donor.declare_surplus"))

    if quantity_unit not in ("KG", "LITRES", "PIECES"):
        flash("Please select a valid quantity unit.", "error")
        return redirect(url_for("donor.declare_surplus"))

    try:
        quantity = float(quantity_value)
    except (TypeError, ValueError):
        flash("Please enter a valid quantity.", "error")
        return redirect(url_for("donor.declare_surplus"))

    if not math.isfinite(quantity):
        flash("Please enter a valid quantity.", "error")
        return redirect(url_for("donor.declare_surplus"))

    if quantity <= 0:
        flash("Quantity must be greater than zero.", "error")
        return redirect(url_for("donor.declare_surplus"))

    if served_to_customers not in ("0", "1"):
        flash(
            "Please specify whether the food was served to customers.",
            "error",
        )
        return redirect(url_for("donor.declare_surplus"))

    if donor_declaration != "1":
        flash(
            "You must confirm the donor declaration before submitting.",
            "error",
        )
        return redirect(url_for("donor.declare_surplus"))

    if not preparation_date or not preparation_time:
        flash(
            "Preparation date and preparation time are required.",
            "error",
        )
        return redirect(url_for("donor.declare_surplus"))

    if not available_from or not available_until:
        flash(
            "Availability start and end times are required.",
            "error",
        )
        return redirect(url_for("donor.declare_surplus"))

    try:
        datetime.strptime(preparation_date, "%Y-%m-%d")
        datetime.strptime(preparation_time, "%H:%M")

        available_from_dt = datetime.strptime(
            available_from,
            "%Y-%m-%dT%H:%M",
        )

        available_until_dt = datetime.strptime(
            available_until,
            "%Y-%m-%dT%H:%M",
        )

        if available_until_dt <= available_from_dt:
            flash(
                "Available-until time must be later than available-from time.",
                "error",
            )
            return redirect(url_for("donor.declare_surplus"))

        if available_until_dt <= datetime.now():
            flash(
                "Available-until time must be in the future.",
                "error",
            )
            return redirect(url_for("donor.declare_surplus"))

        if applicable_consumption_date and applicable_consumption_time:
            datetime.strptime(
                applicable_consumption_date,
                "%Y-%m-%d",
            )
            datetime.strptime(
                applicable_consumption_time,
                "%H:%M",
            )

        elif applicable_consumption_date or applicable_consumption_time:
            flash(
                "Please provide both applicable consumption date and time.",
                "error",
            )
            return redirect(url_for("donor.declare_surplus"))

    except ValueError:
        flash(
            "Please enter valid date and time values.",
            "error",
        )
        return redirect(url_for("donor.declare_surplus"))

    cursor = None

    try:
        cursor = mysql.connection.cursor()

        recovery_id = None

        for _ in range(20):
            candidate = "REC-" + secrets.token_hex(5).upper()

            cursor.execute(
                """
                SELECT food_submission_id
                FROM food_submissions
                WHERE recovery_id = %s
                LIMIT 1
                """,
                (candidate,),
            )

            if not cursor.fetchone():
                recovery_id = candidate
                break

        if not recovery_id:
            raise Exception("Unable to generate a unique recovery ID.")

        cursor.execute(
            """
            INSERT INTO food_submissions (
                recovery_id,
                donor_id,
                food_type,
                quantity,
                quantity_unit,
                preparation_date,
                preparation_time,
                served_to_customers,
                handling_information,
                storage_handling_information,
                applicable_consumption_date,
                applicable_consumption_time,
                available_from,
                available_until,
                donor_declaration,
                donor_notes,
                status
            )
            VALUES (
                %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s,
                %s, 'SUBMITTED'
            )
            """,
            (
                recovery_id,
                session.get("donor_id"),
                food_type,
                quantity,
                quantity_unit,
                preparation_date,
                preparation_time,
                int(served_to_customers),
                handling_information or None,
                storage_handling_information or None,
                applicable_consumption_date or None,
                applicable_consumption_time or None,
                available_from_dt,
                available_until_dt,
                1,
                donor_notes or None,
            ),
        )

        mysql.connection.commit()

        flash(
            f"Surplus food declared successfully. Recovery ID: {recovery_id}",
            "success",
        )

        return redirect(url_for("donor.declare_surplus"))

    except Exception as error:
        if mysql.connection:
            mysql.connection.rollback()

        logger.exception("Surplus declaration failed")

        flash(
            "Unable to declare surplus. Please try again.",
            "error",
        )

        return redirect(url_for("donor.declare_surplus"))

    finally:
        if cursor:
            cursor.close()


# =========================================================
# RECOVERY MANAGEMENT
# =========================================================

@donor_bp.route("/recovery-management")
@donor_required
def recovery_management():

    donor_id = session.get("donor_id")

    if not donor_id:
        session.clear()
        return redirect(url_for("donor.login"))

    cursor = None

    try:
        cursor = mysql.connection.cursor()

        cursor.execute(
            """
            SELECT
                food_submission_id,
                recovery_id,
                food_type,
                quantity,
                quantity_unit,
                preparation_date,
                preparation_time,
                served_to_customers,
                handling_information,
                storage_handling_information,
                applicable_consumption_date,
                applicable_consumption_time,
                available_from,
                available_until,
                donor_declaration,
                donor_notes,
                status,
                created_at,
                updated_at
            FROM food_submissions
            WHERE donor_id = %s
            ORDER BY created_at DESC
            """,
            (donor_id,),
        )

        recovery_records = cursor.fetchall()

        return render_template(
            "recovery_management.html",
            recovery_records=recovery_records,
        )

    except Exception as error:
        logger.exception("Donor Recovery Management failed")

        return (
            "Unable to load Recovery Management. Please try again."
        ), 500

    finally:
        if cursor:
            cursor.close()


# =========================================================
# RECOVERY MATCHING
# =========================================================

@donor_bp.route("/recovery-matches")
@donor_required
def recovery_matches():

    donor_id = session.get("donor_id")

    if not donor_id:
        session.clear()
        return redirect(url_for("donor.login"))

    cursor = None

    try:
        cursor = mysql.connection.cursor()

        # Find the donor's latest active food submission.
        cursor.execute(
            """
            SELECT
                food_submission_id,
                recovery_id,
                food_type,
                quantity,
                quantity_unit,
                available_from,
                available_until,
                status
            FROM food_submissions
            WHERE donor_id = %s
              AND status IN (
                  'SUBMITTED',
                  'MATCHING',
                  'VERIFICATION_PENDING',
                  'VERIFIED',
                  'COLLECTED'
              )
              AND available_until >= NOW()
            ORDER BY created_at DESC
            LIMIT 1
            """,
            (donor_id,),
        )

        food = cursor.fetchone()

        if not food:
            return render_template(
                "recovery_matches.html",
                food=None,
                matches=[],
            )

        # Load active NGO requirements.
        cursor.execute(
            """
            SELECT
                r.requirement_id,
                r.ngo_id,
                r.food_type_preference,
                r.required_quantity,
                r.quantity_unit,
                r.required_by,
                r.service_area,
                r.max_distance_km,
                r.requirement_status,
                r.notes,
                na.ngo_code,
                na.account_status,
                napp.ngo_name
            FROM ngo_recovery_requirements r
            INNER JOIN ngo_accounts na
                ON r.ngo_id = na.ngo_id
            LEFT JOIN ngo_applications napp
                ON napp.ngo_application_id = na.ngo_application_id
            WHERE r.requirement_status = 'ACTIVE'
              AND na.account_status = 'ACTIVE'
              AND r.required_by >= NOW()
            ORDER BY r.required_by ASC
            """
        )

        requirements = cursor.fetchall()
        matches = []
        now = datetime.now()
        best_by_ngo = {}

        for requirement in requirements:
            candidate = score_requirement(food, requirement, now)

            if candidate is None:
                continue

            current_best = best_by_ngo.get(requirement["ngo_id"])

            # One match per NGO and batch, using its best-fitting requirement.
            if (
                current_best is None
                or candidate["match_score"] > current_best["match_score"]
            ):
                best_by_ngo[requirement["ngo_id"]] = candidate

        for candidate in best_by_ngo.values():

            requirement = candidate["requirement"]
            match_score = candidate["match_score"]

            # Find this NGO's existing match for the batch.
            cursor.execute(
                """
                SELECT
                    match_id,
                    match_code,
                    match_status
                FROM recovery_matches
                WHERE food_submission_id = %s
                  AND ngo_id = %s
                ORDER BY match_id DESC
                LIMIT 1
                """,
                (
                    food["food_submission_id"],
                    requirement["ngo_id"],
                ),
            )

            existing_match = cursor.fetchone()

            match_code = None
            match_id = None
            should_notify = False

            if existing_match:

                match_code = existing_match["match_code"]
                match_id = existing_match["match_id"]
                current_status = existing_match["match_status"]

                # A declined or failed match is finished for this NGO.
                if current_status in ("DECLINED", "FAILED", "CANCELLED"):
                    continue

                # Refresh only recommendations that have not progressed.
                if current_status == "RECOMMENDED":

                    cursor.execute(
                        """
                        UPDATE recovery_matches
                        SET
                            requirement_id = %s,
                            match_score = %s,
                            quantity_compatibility_score = %s,
                            food_type_compatibility_score = %s,
                            distance_km = %s,
                            urgency_score = %s,
                            availability_score = %s,
                            recommendation_reason = %s,
                            generated_at = NOW()
                        WHERE match_id = %s
                        """,
                        (
                            requirement["requirement_id"],
                            match_score,
                            candidate["quantity_score"],
                            candidate["food_type_score"],
                            candidate["distance_km"],
                            candidate["urgency_score"],
                            candidate["availability_score"],
                            candidate["recommendation_reason"],
                            match_id,
                        ),
                    )

                    # Repair a missing notification without duplicates.
                    should_notify = True

            else:

                # Generate a unique match code.
                for _ in range(20):

                    candidate_match_code = (
                        "MAT-" + secrets.token_hex(5).upper()
                    )

                    cursor.execute(
                        """
                        SELECT match_id
                        FROM recovery_matches
                        WHERE match_code = %s
                        LIMIT 1
                        """,
                        (candidate_match_code,),
                    )

                    if not cursor.fetchone():
                        match_code = candidate_match_code
                        break

                if not match_code:
                    raise Exception(
                        "Unable to generate a unique recovery match code."
                    )

                cursor.execute(
                    """
                    INSERT INTO recovery_matches (
                        match_code,
                        food_submission_id,
                        ngo_id,
                        requirement_id,
                        match_score,
                        quantity_compatibility_score,
                        food_type_compatibility_score,
                        distance_km,
                        urgency_score,
                        availability_score,
                        match_status,
                        recommendation_reason
                    )
                    VALUES (
                        %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s,
                        'RECOMMENDED',
                        %s
                    )
                    """,
                    (
                        match_code,
                        food["food_submission_id"],
                        requirement["ngo_id"],
                        requirement["requirement_id"],
                        match_score,
                        candidate["quantity_score"],
                        candidate["food_type_score"],
                        candidate["distance_km"],
                        candidate["urgency_score"],
                        candidate["availability_score"],
                        candidate["recommendation_reason"],
                    ),
                )

                match_id = cursor.lastrowid
                should_notify = True

            # Create a notification for a new recommendation or repair
            # a missing notification for an existing recommendation.
            if should_notify and match_id:

                create_match_notification(
                    cursor=cursor,
                    ngo_id=requirement["ngo_id"],
                    match_id=match_id,
                    match_code=match_code,
                    recovery_id=food["recovery_id"],
                    food_type=food["food_type"],
                    quantity=food["quantity"],
                    quantity_unit=food["quantity_unit"],
                    match_score=match_score,
                )

            matches.append(
                {
                    "match_code": match_code,
                    "requirement_id": requirement["requirement_id"],
                    "ngo_id": requirement["ngo_id"],
                    "ngo_code": requirement["ngo_code"],
                    "ngo_name": requirement.get("ngo_name"),
                    "food_type_preference": requirement[
                        "food_type_preference"
                    ],
                    "required_quantity": requirement["required_quantity"],
                    "quantity_unit": requirement["quantity_unit"],
                    "required_by": requirement["required_by"],
                    "service_area": requirement["service_area"],
                    "max_distance_km": requirement["max_distance_km"],
                    "match_score": match_score,
                    "quantity_compatibility_score": candidate["quantity_score"],
                    "food_type_compatibility_score": candidate["food_type_score"],
                    "distance_km": candidate["distance_km"],
                    "urgency_score": candidate["urgency_score"],
                    "availability_score": candidate["availability_score"],
                    "recommendation_reason": candidate["recommendation_reason"],
                }
            )

        # Mark the food submission as matching when an NGO can use it.
        if matches:
            cursor.execute(
                """
                UPDATE food_submissions
                SET status = 'MATCHING'
                WHERE food_submission_id = %s
                  AND status = 'SUBMITTED'
                """,
                (food["food_submission_id"],),
            )

        mysql.connection.commit()

        matches.sort(
            key=lambda item: item["match_score"],
            reverse=True,
        )

        return render_template(
            "recovery_matches.html",
            food=food,
            matches=matches,
        )

    except Exception as error:
        if mysql.connection:
            mysql.connection.rollback()

        logger.exception("Recovery match generation failed")

        return (
            "Unable to generate recovery matches. Please try again."
        ), 500

    finally:
        if cursor:
            cursor.close()


# =========================================================
# DONOR DASHBOARD
# =========================================================

@donor_bp.route("/dashboard")
@donor_required
def dashboard():

    return render_template(
        "donor_dashboard.html",
        donor_username=session.get("donor_username"),
        donor_code=session.get("donor_code"),
    )


# =========================================================
# DONOR PROFILE
# =========================================================

@donor_bp.route("/profile")
@donor_required
def profile():

    donor_id = session.get("donor_id")

    if not donor_id:
        session.clear()
        return redirect(url_for("donor.login"))

    cursor = None

    try:
        cursor = mysql.connection.cursor()

        cursor.execute(
            """
            SELECT
                da.donor_id,
                da.donor_code,
                da.username,
                da.account_status,
                da.activated_at,
                da.last_login_at,
                dapp.application_code,
                dapp.business_name,
                dapp.business_type,
                dapp.owner,
                dapp.phone,
                dapp.email,
                dapp.address,
                dapp.city,
                dapp.state,
                dapp.postal_code,
                dapp.year_established,
                dapp.food_service_since_year,
                dapp.event_name,
                dapp.event_type,
                dapp.event_date,
                dapp.application_status,
                dapp.submitted_at,
                dapp.reviewed_at
            FROM donor_accounts da
            INNER JOIN donor_applications dapp
                ON da.donor_application_id = dapp.donor_application_id
            WHERE da.donor_id = %s
            LIMIT 1
            """,
            (donor_id,),
        )

        donor = cursor.fetchone()

        if not donor:
            session.clear()

            flash(
                "Donor account information could not be found.",
                "error",
            )

            return redirect(url_for("donor.login"))

        return render_template(
            "donor_profile.html",
            donor=donor,
        )

    except Exception as error:
        logger.exception("Donor profile loading failed")

        return (
            "Unable to load the donor profile. Please try again.",
            500,
        )

    finally:
        if cursor:
            cursor.close()


# =========================================================
# DONOR LOGOUT
# =========================================================

@donor_bp.route("/logout", methods=["POST"])
def logout():

    session.clear()

    return redirect(url_for("donor.login"))


# =========================================================
# DONOR RECOVERY STATUS
# =========================================================

@donor_bp.route("/recovery-status")
@donor_required
def recovery_status():

    donor_id = session.get("donor_id")
    cursor = None

    try:
        cursor = mysql.connection.cursor()

        cursor.execute(
            """
            SELECT
                fs.food_submission_id,
                fs.recovery_id,
                fs.food_type,
                fs.quantity,
                fs.quantity_unit,
                fs.status AS food_status,
                fs.available_from,
                fs.available_until,
                fs.created_at,
                fs.updated_at,
                rm.match_code,
                rm.match_status,
                rm.accepted_quantity,
                rm.generated_at,
                rm.assigned_at,
                rm.decision_at,
                rm.decision_notes
            FROM food_submissions fs
            LEFT JOIN recovery_matches rm
                ON rm.food_submission_id = fs.food_submission_id
            WHERE fs.donor_id = %s
            ORDER BY fs.created_at DESC, rm.generated_at DESC
            """,
            (donor_id,),
        )

        recovery_records = cursor.fetchall()

        return render_template(
            "donor_recovery_status.html",
            recovery_records=recovery_records,
        )

    except Exception as error:
        logger.exception("Donor Recovery Status loading failed")

        return (
            "Unable to load Recovery Status. Please try again."
        ), 500

    finally:
        if cursor:
            cursor.close()


# =========================================================
# DONOR COMPLETED RECOVERY
# =========================================================

@donor_bp.route("/completed-recovery")
@donor_required
def completed_recovery():

    donor_id = session.get("donor_id")
    cursor = None

    try:
        cursor = mysql.connection.cursor()

        cursor.execute(
            """
            SELECT
                fs.food_submission_id,
                fs.recovery_id,
                fs.food_type,
                fs.quantity,
                fs.quantity_unit,
                fs.status AS food_status,
                fs.created_at,
                fs.updated_at,
                rm.match_code,
                rm.match_status,
                rm.accepted_quantity,
                rm.decision_at,
                rm.decision_notes
            FROM food_submissions fs
            INNER JOIN recovery_matches rm
                ON rm.food_submission_id = fs.food_submission_id
            WHERE fs.donor_id = %s
              AND rm.match_status = 'COMPLETED'
            ORDER BY rm.decision_at DESC, rm.created_at DESC
            """,
            (donor_id,),
        )

        completed_records = cursor.fetchall()

        return render_template(
            "donor_completed_recovery.html",
            completed_records=completed_records,
        )

    except Exception as error:
        logger.exception("Donor Completed Recovery loading failed")

        return (
            "Unable to load Completed Recovery. Please try again."
        ), 500

    finally:
        if cursor:
            cursor.close()


# =========================================================
# DONOR NOTIFICATIONS
# =========================================================

@donor_bp.route("/notifications")
@donor_required
def notifications():

    donor_id = session.get("donor_id")
    cursor = None

    try:
        cursor = mysql.connection.cursor()

        cursor.execute(
            """
            SELECT
                fs.recovery_id,
                fs.food_type,
                fs.quantity,
                fs.quantity_unit,
                fs.status AS food_status,
                fs.updated_at,
                rm.match_code,
                rm.match_status,
                rm.accepted_quantity,
                rm.generated_at,
                rm.assigned_at,
                rm.decision_at,
                rm.decision_notes
            FROM food_submissions fs
            LEFT JOIN recovery_matches rm
                ON rm.food_submission_id = fs.food_submission_id
            WHERE fs.donor_id = %s
            ORDER BY
                COALESCE(
                    rm.decision_at,
                    rm.assigned_at,
                    rm.generated_at,
                    fs.updated_at
                ) DESC
            LIMIT 100
            """,
            (donor_id,),
        )

        notifications_list = cursor.fetchall()

        return render_template(
            "donor_notifications.html",
            notifications=notifications_list,
        )

    except Exception as error:
        logger.exception("Donor notifications loading failed")

        return (
            "Unable to load Notifications. Please try again."
        ), 500

    finally:
        if cursor:
            cursor.close()


# =========================================================
# DONOR APPLICATION CORRECTIONS
# =========================================================

@donor_bp.route("/update-application", methods=["GET", "POST"])
def update_application_access():
    """Prove the registered phone number before editing an application."""
    pending_id = session.get("donor_update_pending_id")

    if request.method == "GET":
        return render_template(
            "code_flow.html",
            page_title="Update Donor Application",
            heading="Update your donor application",
            intro=(
                "If the ResQMeal team asked you to correct your application, "
                "we'll send a 6-digit code to your registered mobile number."
            ),
            phone_url=url_for("donor.update_application_access"),
            code_url=url_for("donor.update_application_access"),
            code_sent=bool(pending_id),
            back_url=url_for("donor.login"),
            back_label="← Back to Donor Login",
        )

    cursor = None

    try:
        cursor = mysql.connection.cursor()

        if request.form.get("action") == "send_code":
            phone = normalize_phone(request.form.get("phone", ""))

            cursor.execute(
                """
                SELECT donor_application_id, application_status
                FROM donor_applications
                WHERE REPLACE(phone, ' ', '') = %s
                LIMIT 1
                """,
                (phone,),
            )

            application = cursor.fetchone()

            if (
                not application
                or application["application_status"] != "CORRECTION_REQUIRED"
            ):
                flash(
                    "No application waiting for corrections was found for this number.",
                    "error",
                )
                return redirect(url_for("donor.update_application_access"))

            issue_code(
                cursor,
                "DONOR_APPLICATION_ACCESS",
                application["donor_application_id"],
                phone,
            )
            mysql.connection.commit()

            session["donor_update_pending_id"] = application["donor_application_id"]
            flash("We sent a 6-digit code to your mobile number.", "success")
            return redirect(url_for("donor.update_application_access"))

        if not pending_id:
            flash("Request a verification code first.", "error")
            return redirect(url_for("donor.update_application_access"))

        verify_code(
            cursor,
            "DONOR_APPLICATION_ACCESS",
            pending_id,
            request.form.get("code", ""),
        )
        mysql.connection.commit()

        session.pop("donor_update_pending_id", None)
        session["donor_update_application_id"] = pending_id

        return redirect(url_for("donor.update_application"))

    except OtpError as error:
        mysql.connection.commit()
        flash(str(error), "error")
        return redirect(url_for("donor.update_application_access"))

    except ValueError as error:
        flash(str(error), "error")
        return redirect(url_for("donor.update_application_access"))

    except Exception:
        if mysql.connection:
            mysql.connection.rollback()

        logger.exception("Donor application access failed")
        flash("Something went wrong. Please try again.", "error")
        return redirect(url_for("donor.update_application_access"))

    finally:
        if cursor:
            cursor.close()


@donor_bp.route("/update-application/edit", methods=["GET", "POST"])
def update_application():

    application_id = session.get("donor_update_application_id")

    if not application_id:
        flash("Verify your mobile number to update your application.", "error")
        return redirect(url_for("donor.update_application_access"))

    cursor = None

    try:
        cursor = mysql.connection.cursor()

        cursor.execute(
            """
            SELECT *
            FROM donor_applications
            WHERE donor_application_id = %s
            LIMIT 1
            """,
            (application_id,),
        )

        application = cursor.fetchone()

        if not application or application["application_status"] != "CORRECTION_REQUIRED":
            session.pop("donor_update_application_id", None)
            flash("This application is not waiting for corrections.", "error")
            return redirect(url_for("donor.login"))

        if request.method == "GET":
            return render_template(
                "donor_update_application.html",
                application=application,
                hotel_categories=HOTEL_CATEGORIES,
                service_types=SERVICE_TYPES,
                event_types=EVENT_TYPES,
            )

        try:
            values = read_donor_details(
                application["business_type"],
                include_phone=False,
            )
        except ValueError as error:
            flash(str(error), "error")
            return redirect(url_for("donor.update_application"))

        cursor.execute(
            """
            SELECT donor_application_id
            FROM donor_applications
            WHERE email = %s
              AND donor_application_id <> %s
            LIMIT 1
            """,
            (values["email"], application_id),
        )

        if cursor.fetchone():
            flash("Another application already uses this email.", "error")
            return redirect(url_for("donor.update_application"))

        cursor.execute(
            """
            UPDATE donor_applications
            SET business_name = %s,
                owner = %s,
                email = %s,
                address = %s,
                city = %s,
                state = %s,
                postal_code = %s,
                year_established = %s,
                hotel_category = %s,
                room_count = %s,
                banquet_capacity = %s,
                cuisine_type = %s,
                seating_capacity = %s,
                service_type = %s,
                fssai_license_number = %s,
                event_name = %s,
                event_type = %s,
                event_date = %s,
                event_start_time = %s,
                event_end_time = %s,
                expected_guests = %s,
                application_status = 'PENDING'
            WHERE donor_application_id = %s
              AND application_status = 'CORRECTION_REQUIRED'
            """,
            (
                values["business_name"],
                values["owner"],
                values["email"],
                values["address"],
                values["city"],
                values["state"],
                values["postal_code"] or None,
                values["year_established"],
                values["hotel_category"],
                values["room_count"],
                values["banquet_capacity"],
                values["cuisine_type"],
                values["seating_capacity"],
                values["service_type"],
                values["fssai_license_number"],
                values["event_name"],
                values["event_type"],
                values["event_date"],
                values["event_start_time"],
                values["event_end_time"],
                values["expected_guests"],
                application_id,
            ),
        )

        mysql.connection.commit()
        session.pop("donor_update_application_id", None)

        flash(
            "Your corrected application has been sent for Admin review.",
            "success",
        )
        return redirect(url_for("donor.login"))

    except Exception:
        if mysql.connection:
            mysql.connection.rollback()

        logger.exception("Donor application update failed")
        flash("Unable to save your changes. Please try again.", "error")
        return redirect(url_for("donor.update_application"))

    finally:
        if cursor:
            cursor.close()


# =========================================================
# EVENT ORGANISER CODE LOGIN
# =========================================================

@donor_bp.route("/login/code", methods=["GET", "POST"])
def code_login():
    """Event organisers log in with their mobile number and a one-time code."""
    pending_id = session.get("donor_code_login_id")

    if request.method == "GET":
        return render_template(
            "code_flow.html",
            page_title="Event Organiser Login",
            heading="Log in with a code",
            intro=(
                "For event and party organisers. We'll send a 6-digit code "
                "to the mobile number you registered with."
            ),
            phone_url=url_for("donor.code_login"),
            code_url=url_for("donor.code_login"),
            code_sent=bool(pending_id),
            back_url=url_for("donor.login"),
            back_label="← Back to Donor Login",
        )

    cursor = None

    try:
        cursor = mysql.connection.cursor()

        if request.form.get("action") == "send_code":
            phone = normalize_phone(request.form.get("phone", ""))

            cursor.execute(
                """
                SELECT
                    da.donor_id,
                    da.account_status,
                    dapp.application_status,
                    dapp.business_type
                FROM donor_accounts da
                INNER JOIN donor_applications dapp
                    ON da.donor_application_id = dapp.donor_application_id
                WHERE REPLACE(dapp.phone, ' ', '') = %s
                LIMIT 1
                """,
                (phone,),
            )

            donor = cursor.fetchone()

            if (
                not donor
                or donor["business_type"] != "EVENT_PARTY"
                or donor["application_status"] != "APPROVED"
                or donor["account_status"] not in ("ACTIVE", "PENDING")
            ):
                flash(
                    "No approved event registration was found for this number.",
                    "error",
                )
                return redirect(url_for("donor.code_login"))

            issue_code(cursor, "DONOR_LOGIN", donor["donor_id"], phone)
            mysql.connection.commit()

            session["donor_code_login_id"] = donor["donor_id"]
            flash("We sent a 6-digit code to your mobile number.", "success")
            return redirect(url_for("donor.code_login"))

        if not pending_id:
            flash("Request a verification code first.", "error")
            return redirect(url_for("donor.code_login"))

        verify_code(cursor, "DONOR_LOGIN", pending_id, request.form.get("code", ""))

        cursor.execute(
            """
            SELECT
                da.donor_id,
                da.donor_code,
                da.username,
                dapp.business_name
            FROM donor_accounts da
            INNER JOIN donor_applications dapp
                ON da.donor_application_id = dapp.donor_application_id
            WHERE da.donor_id = %s
            LIMIT 1
            """,
            (pending_id,),
        )

        donor = cursor.fetchone()

        # The first code login activates an event organiser's account.
        cursor.execute(
            """
            UPDATE donor_accounts
            SET account_status = 'ACTIVE',
                activated_at = COALESCE(activated_at, NOW()),
                last_login_at = NOW()
            WHERE donor_id = %s
              AND account_status IN ('ACTIVE', 'PENDING')
            """,
            (pending_id,),
        )

        mysql.connection.commit()

        session.clear()
        session["donor_authenticated"] = True
        session["donor_id"] = donor["donor_id"]
        session["donor_code"] = donor["donor_code"]
        session["donor_username"] = donor["username"]
        session["donor_business_name"] = donor["business_name"]

        return redirect(url_for("donor.dashboard"))

    except OtpError as error:
        mysql.connection.commit()
        flash(str(error), "error")
        return redirect(url_for("donor.code_login"))

    except ValueError as error:
        flash(str(error), "error")
        return redirect(url_for("donor.code_login"))

    except Exception:
        if mysql.connection:
            mysql.connection.rollback()

        logger.exception("Event organiser code login failed")
        flash("Login could not be completed. Please try again.", "error")
        return redirect(url_for("donor.code_login"))

    finally:
        if cursor:
            cursor.close()
