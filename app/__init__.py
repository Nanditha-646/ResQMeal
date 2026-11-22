import os
import time

import click
from flask import Flask, render_template, request, send_from_directory
from dotenv import load_dotenv

from app.db import init_mysql, mysql
from app.security import init_security

from app.routes.auth import auth_bp
from app.routes.admin import admin_bp
from app.routes.donor import donor_bp
from app.routes.ngo import ngo_bp, expire_overdue_recoveries


load_dotenv()

# Pages run the expiry check at most this often, per process.
EXPIRY_INTERVAL_SECONDS = 60
_last_expiry_run = 0.0


def run_expiry(app):
    cursor = mysql.connection.cursor()

    try:
        expired = expire_overdue_recoveries(cursor)
        mysql.connection.commit()
        return expired

    except Exception:
        mysql.connection.rollback()
        app.logger.exception("Expiring overdue recoveries failed")
        return 0

    finally:
        cursor.close()


def create_app():

    app = Flask(
        __name__,
        template_folder="templates",
        static_folder="static"
    )

    app.config["SECRET_KEY"] = os.getenv(
        "SECRET_KEY"
    )

    # Four documents of up to 10 MB each, plus form fields.
    app.config["MAX_CONTENT_LENGTH"] = 45 * 1024 * 1024

    app.config["OTP_DELIVERY"] = os.getenv("OTP_DELIVERY", "console")
    app.config["FAST2SMS_API_KEY"] = os.getenv("FAST2SMS_API_KEY", "")

    if app.config["OTP_DELIVERY"] not in ("console", "fast2sms"):
        raise RuntimeError("OTP_DELIVERY must be 'console' or 'fast2sms'.")

    if app.config["OTP_DELIVERY"] == "fast2sms" and not app.config["FAST2SMS_API_KEY"]:
        raise RuntimeError("Set FAST2SMS_API_KEY in .env to send codes by SMS.")

    init_mysql(app)
    init_security(app)

    app.register_blueprint(auth_bp)
    app.register_blueprint(admin_bp)
    app.register_blueprint(donor_bp)
    app.register_blueprint(ngo_bp)

    @app.before_request
    def expire_overdue():
        global _last_expiry_run

        if request.method != "GET" or request.blueprint not in {"donor", "ngo", "admin"}:
            return

        if time.monotonic() - _last_expiry_run < EXPIRY_INTERVAL_SECONDS:
            return

        _last_expiry_run = time.monotonic()
        run_expiry(app)

    @app.cli.command("expire-recoveries")
    def expire_recoveries_command():
        """Close recoveries whose availability window has ended."""
        click.echo(f"Checked {run_expiry(app)} overdue batches.")

    # ---- Installable phone app (PWA) ----

    @app.route("/manifest.webmanifest")
    def manifest():
        return send_from_directory(
            app.static_folder,
            "manifest.webmanifest",
            mimetype="application/manifest+json",
        )

    @app.route("/service-worker.js")
    def service_worker():
        # Served from the site root so it covers every page.
        response = send_from_directory(
            app.static_folder,
            "service-worker.js",
            mimetype="application/javascript",
        )
        response.headers["Cache-Control"] = "no-cache"
        return response

    @app.route("/offline")
    def offline():
        return render_template("offline.html")

    @app.route("/")
    def home():
        return render_template(
            "index.html"
        )

    return app
