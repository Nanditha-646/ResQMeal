"""End-to-end test on a throwaway database. Never touches the real database's data."""
import base64
import html
import io
import json
import logging
import os
import re
import shutil
import sys
import threading
import zlib
from datetime import datetime, timedelta
from html.parser import HTMLParser

ROOT, SCRATCH = sys.argv[1], sys.argv[2]
TEST_DB = "resqmeal_e2e_tmp"

from dotenv import load_dotenv
load_dotenv(os.path.join(ROOT, ".env"))
REAL_DB = os.getenv("MYSQL_DB", "resqmeal_db")
assert REAL_DB != TEST_DB
os.environ["MYSQL_DB"] = TEST_DB

import MySQLdb
import MySQLdb.cursors


def connect(db=None):
    kw = dict(host=os.getenv("MYSQL_HOST", "localhost"), user=os.getenv("MYSQL_USER", "root"),
              passwd=os.getenv("MYSQL_PASSWORD", ""), port=int(os.getenv("MYSQL_PORT", "3306")),
              cursorclass=MySQLdb.cursors.DictCursor, autocommit=True)
    if db:
        kw["db"] = db
    return MySQLdb.connect(**kw)


def clone_schema():
    src = connect(REAL_DB)
    cur = src.cursor()
    cur.execute("SHOW FULL TABLES WHERE Table_type = 'BASE TABLE'")
    tables = [list(r.values())[0] for r in cur.fetchall()]
    ddl = []
    for t in tables:
        cur.execute(f"SHOW CREATE TABLE `{t}`")
        ddl.append(cur.fetchone()["Create Table"])
    src.close()
    con = connect()
    c = con.cursor()
    c.execute(f"SHOW DATABASES LIKE '{TEST_DB}'")
    if c.fetchone():
        raise SystemExit("test database already exists; refusing to continue")
    c.execute(f"CREATE DATABASE `{TEST_DB}`")
    c.execute(f"USE `{TEST_DB}`")
    c.execute("SET FOREIGN_KEY_CHECKS=0")
    for d in ddl:
        c.execute(d)
    con.close()
    return len(tables)


results = []
errors = []


def check(area, desc, ok, detail=""):
    results.append((area, desc, bool(ok), str(detail)[:300]))
    print(f"{'PASS' if ok else 'FAIL'} [{area}] {desc}" + (f"  -> {str(detail)[:300]}" if detail and not ok else ""), flush=True)


def note(msg):
    print("NOTE " + msg, flush=True)


class Forms(HTMLParser):
    def __init__(self):
        super().__init__()
        self.forms, self.cur, self.links, self.select = [], None, [], None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "a" and a.get("href"):
            self.links.append(a["href"])
        if tag == "form":
            self.cur = dict(action=a.get("action"), method=(a.get("method") or "GET").upper(), fields={}, enctype=a.get("enctype"))
            self.forms.append(self.cur)
        elif self.cur is not None and tag == "button" and a.get("name"):
            self.cur["fields"].setdefault(a["name"], dict(tag=tag, type="submit", value=a.get("value", ""), required=False))
        elif self.cur is not None and tag in ("input", "select", "textarea") and a.get("name"):
            self.cur["fields"][a["name"]] = dict(tag=tag, type=a.get("type", "text"), value=a.get("value", ""), required="required" in a)
            if tag == "select":
                self.select = a["name"]
        elif tag == "option" and self.cur is not None and self.select and a.get("value"):
            f = self.cur["fields"][self.select]
            f["value"] = f["value"] or a["value"]

    def handle_endtag(self, tag):
        if tag == "form":
            self.cur = None
        if tag == "select":
            self.select = None


def parse(text):
    p = Forms()
    p.feed(text)
    return p


def flashes(c):
    with c.session_transaction() as s:
        return [m for _, m in s.get("_flashes", [])]


class Res:
    pass


def act(c, url, data=None, method="POST", files=None):
    """Send a request. Follow one redirect, reporting whether flash messages were displayed."""
    payload = dict(data or {})
    if files:
        payload.update({k: (io.BytesIO(v[1]), v[0]) for k, v in files.items()})
    if method == "POST":
        r = c.post(url, data=payload, content_type="multipart/form-data" if files else None)
    else:
        r = c.get(url)
    out = Res()
    out.status, out.location = r.status_code, r.headers.get("Location", "")
    out.text = html.unescape(r.get_data(as_text=True))
    out.msgs = flashes(c)
    out.final = None
    if r.status_code in (301, 302):
        page = c.get(out.location)
        out.final = page.status_code
        out.text = html.unescape(page.get_data(as_text=True))
        for m in out.msgs:
            if m not in out.text and " ".join(m.split()) not in " ".join(out.text.split()):
                hidden_flash.add((out.location, m[:70]))
    return out


hidden_flash = set()


def ui_submit(c, page_url, values, pick=None, files=None):
    """Fetch the page, find a real form, send only fields that the form really has."""
    r = c.get(page_url)
    p = parse(r.get_data(as_text=True))
    forms = [f for f in p.forms if f["method"] == "POST" and not (f["action"] or "").endswith("/logout")]
    if pick:
        forms = [f for f in forms if pick(f)]
    if not forms:
        return None, f"no matching form on {page_url} (status {r.status_code})"
    f = forms[0]
    data = {}
    for name, field in f["fields"].items():
        if field["type"] == "file":
            continue
        if name in values:
            data[name] = values[name]
        elif field["type"] in ("hidden",) or (field["tag"] == "select" and field["required"]):
            data[name] = field["value"]
    file_fields = {k: v for k, v in (files or {}).items() if k in f["fields"]}
    missing = [k for k in values if k not in f["fields"]]
    action = html.unescape(f["action"]) if f["action"] else page_url
    res = act(c, action, data, files=file_fields or None)
    res.action, res.sent, res.missing, res.form_fields = action, data, missing, list(f["fields"])
    return res, None


PDF = b"%PDF-1.4 test file\n"
N = datetime.now()
fmt = lambda d: d.strftime("%Y-%m-%dT%H:%M")


def main():
    n_tables = clone_schema()
    note(f"temporary database created with {n_tables} tables (no data copied)")

    from werkzeug.security import generate_password_hash
    from flask.testing import FlaskClient
    from app import create_app
    import app.otp as otp_module
    app = create_app()
    assert app.config["MYSQL_DB"] == TEST_DB
    app.config["OTP_RESEND_SECONDS"] = 0

    sent_codes = []
    otp_module.deliver_code = lambda phone, code, purpose: sent_codes.append((purpose, phone, code))

    def last_code(purpose):
        return [c for p_, _, c in sent_codes if p_ == purpose][-1]

    class CsrfClient(FlaskClient):
        def open(self, *args, **kwargs):
            if kwargs.get("method") == "POST" and not kwargs.pop("no_csrf", False):
                with self.session_transaction() as s:
                    token = s.setdefault("_csrf_token", "test-token-" + str(id(self)))
                data = kwargs.get("data")
                data = dict(data) if data else {}
                data.setdefault("csrf_token", token)
                kwargs["data"] = data
            return super().open(*args, **kwargs)

    app.test_client_class = CsrfClient

    class H(logging.Handler):
        def emit(self, rec):
            if rec.exc_info:
                errors.append(f"{rec.getMessage()}: {rec.exc_info[0].__name__}: {str(rec.exc_info[1])[:160]}")
    logging.getLogger().addHandler(H())
    app.logger.addHandler(H())
    app.logger.propagate = False

    db = connect(TEST_DB)
    cur = db.cursor()
    cur.execute("SELECT DATABASE() AS d")
    assert cur.fetchone()["d"] == TEST_DB

    def q(sql, args=()):
        cur.execute(sql, args)
        return cur.fetchall()

    q("""INSERT INTO admin_accounts (admin_code, username, password_hash, full_name, email, phone, status, two_factor_enabled)
         VALUES ('A1','e2eadmin',%s,'E2E Admin','a@e2e.test','9800000000','ACTIVE',1)""", (generate_password_hash("AdminPass1!"),))

    anon = app.test_client()
    # ---------------- PUBLIC PAGES ----------------
    A = "Public"
    for u in ["/", "/auth/login", "/auth/admin/login", "/donor/register", "/donor/login", "/donor/activate",
              "/ngo/register", "/ngo/login", "/ngo/activate", "/ngo/registration-success"]:
        r = anon.get(u)
        check(A, f"GET {u} loads", r.status_code == 200, r.status_code)
    home = parse(anon.get("/").get_data(as_text=True))
    dead = sorted({l for l in home.links if l in ("#", "")})
    bad = []
    for l in sorted(set(home.links)):
        if l.startswith("/"):
            s = anon.get(l.split("#")[0]).status_code
            if s >= 400:
                bad.append((l, s))
    check(A, "All home page links work", not bad, bad)
    note(f"home page '#' links: {dead}")
    check(A, "Unknown URL returns 404", anon.get("/nope").status_code == 404)

    # ---------------- GUARDS ----------------
    A = "Access control"
    guarded = {
        "donor": ["dashboard", "profile", "declare-surplus", "recovery-management", "recovery-matches", "recovery-status", "completed-recovery", "notifications"],
        "ngo": ["dashboard", "profile", "recovery-requirements", "recovery-matches", "recovery-management", "batch-verifications", "notifications", "verify-recovery/1"],
        "admin": ["dashboard", "applications", "applications/1", "ngo-applications", "ngo-applications/1", "recovery-monitoring", "verification-records", "notifications", "database-records", "ngo-documents/1/view"],
    }
    leaks = [f"/{k}/{p}" for k, v in guarded.items() for p in v if anon.get(f"/{k}/{p}").status_code != 302]
    check(A, "Logged-out users are redirected from every protected page", not leaks, leaks)
    posts = ["/ngo/accept-recovery-match/1", "/ngo/decline-recovery-match/1", "/ngo/confirm-pickup/1", "/ngo/confirm-distribution/1", "/ngo/verify-recovery/1",
             "/ngo/notifications/read-all", "/admin/applications/1/approve", "/admin/applications/1/reject", "/admin/ngo-documents/1/verify"]
    leaks = [u for u in posts if anon.post(u).status_code != 302]
    check(A, "Logged-out users can't perform protected actions", not leaks, leaks)

    # ---------------- DONOR REGISTRATION ----------------
    A = "Donor registration"
    home_html = anon.get("/").get_data(as_text=True)
    check(A, "Home page cards open three separate registration pages",
          all(f"/donor/register/{k}" in home_html for k in ("hotel", "restaurant", "event")))
    pages = {k: anon.get(f"/donor/register/{k}").get_data(as_text=True) for k in ("hotel", "restaurant", "event")}
    check(A, "Hotel page has a hotel heading and only hotel fields",
          "Register your <span>hotel.</span>" in pages["hotel"] and 'name="room_count"' in pages["hotel"] and 'name="fssai_license_number"' in pages["hotel"]
          and 'name="cuisine_type"' not in pages["hotel"] and 'name="event_date"' not in pages["hotel"] and 'name="business_type"' not in pages["hotel"])
    check(A, "Restaurant page has a restaurant heading and only restaurant fields",
          "Register your <span>restaurant.</span>" in pages["restaurant"] and 'name="cuisine_type"' in pages["restaurant"] and 'name="service_type"' in pages["restaurant"]
          and 'name="room_count"' not in pages["restaurant"] and 'name="event_date"' not in pages["restaurant"])
    check(A, "Event page has an event heading, event fields and mobile verification",
          "Register your <span>event or party.</span>" in pages["event"] and 'name="expected_guests"' in pages["event"] and 'value="send_code"' in pages["event"]
          and 'name="fssai_license_number"' not in pages["event"] and 'name="year_established"' not in pages["event"] and 'name="business_name"' not in pages["event"])
    check(A, "Unknown donor type page doesn't exist", anon.get("/donor/register/caterer").status_code == 404)

    good = dict(business_name="E2E Hotel", owner="Owner One", phone="9000000001", email="h1@e2e.test", address="1 Test Road", city="Hyderabad",
                state="Telangana", postal_code="500001", year_established="2010", hotel_category="THREE_STAR", room_count="120",
                banquet_capacity="300", fssai_license_number="12345678901234")
    rest = dict(business_name="E2E Diner", owner="Owner Two", phone="9000000006", email="d@e2e.test", address="6 Test Road", city="Hyderabad",
                state="Telangana", postal_code="500006", cuisine_type="South Indian", seating_capacity="60", service_type="BOTH",
                fssai_license_number="12345678901235")
    res, err = ui_submit(anon, "/donor/register/hotel", good)
    check(A, "Hotel registers through the real form", res and "submitted successfully" in " ".join(res.msgs), err or (res and res.msgs, res and res.missing))
    row = q("SELECT * FROM donor_applications WHERE phone='9000000001'")
    check(A, "Hotel saved as PENDING with its hotel details",
          row and row[0]["application_status"] == "PENDING" and row[0]["business_type"] == "HOTEL" and row[0]["hotel_category"] == "THREE_STAR"
          and row[0]["room_count"] == 120 and row[0]["fssai_license_number"] == "12345678901234" and row[0]["cuisine_type"] is None, row and row[0])
    res, _ = ui_submit(anon, "/donor/register/hotel", good)
    check(A, "Duplicate phone or email refused", res and "already exists" in res.text, res and res.status)
    res, _ = ui_submit(anon, "/donor/register/hotel", dict(good, phone="9000000002", email="h2@e2e.test", fssai_license_number="123"))
    check(A, "Invalid FSSAI licence number refused", res and "14-digit FSSAI" in res.text and not q("SELECT 1 FROM donor_applications WHERE phone='9000000002'"))
    check(A, "The form keeps what was typed after an error", res and 'value="h2@e2e.test"' in res.text and 'value="120"' in res.text)
    res, _ = ui_submit(anon, "/donor/register/hotel", dict(good, phone="9000000002", email="h2@e2e.test", room_count=""))
    check(A, "Missing number of rooms refused", res and "number of rooms" in res.text)
    res, _ = ui_submit(anon, "/donor/register/hotel", dict(good, phone="abc", email="not-an-email", business_name="Bad Contact"))
    check(A, "Invalid phone and email format refused", not q("SELECT 1 FROM donor_applications WHERE business_name='Bad Contact'"),
          "phone 'abc' and email 'not-an-email' were saved")
    res, err = ui_submit(anon, "/donor/register/restaurant", rest)
    row = q("SELECT * FROM donor_applications WHERE phone='9000000006'")
    check(A, "Restaurant registers with its restaurant details",
          row and row[0]["business_type"] == "RESTAURANT" and row[0]["cuisine_type"] == "South Indian" and row[0]["seating_capacity"] == 60
          and row[0]["service_type"] == "BOTH" and row[0]["room_count"] is None, err or (res and res.text[:200]))
    res, _ = ui_submit(anon, "/donor/register/restaurant", dict(rest, phone="9000000007", email="d7@e2e.test", cuisine_type=""))
    check(A, "Missing cuisine type refused", res and "cuisine type" in res.text)
    for name, phone, mail in [("Reject Me", "9000000003", "r@e2e.test"), ("Fix Me", "9000000004", "f@e2e.test"),
                              ("<script>alert(1)</script>", "9000000005", "x@e2e.test")]:
        ui_submit(anon, "/donor/register/restaurant", dict(rest, business_name=name, phone=phone, email=mail))
    check(A, "Reject, correction and script test records created", len(q("SELECT 1 FROM donor_applications")) >= 5)

    # Event
    A = "Event donor"
    ev = app.test_client()
    event = dict(event_name="E2E Wedding", event_type="Wedding", owner="Asha Rao", email="e@e2e.test", address="Venue Hall", state="Telangana",
                 city="Hyderabad", postal_code="500003", event_date=(N + timedelta(days=3)).strftime("%Y-%m-%d"), event_start_time="18:00",
                 event_end_time="23:00", expected_guests="300", phone="9000000010")
    res = act(ev, "/donor/register/event", dict(event, action="submit"))
    check(A, "An event can't be submitted before the number is verified",
          "Send a code" in res.text and not q("SELECT 1 FROM donor_applications WHERE phone='9000000010'"))
    res, err = ui_submit(ev, "/donor/register/event", dict(event, action="send_code"))
    check(A, "Send Code works through the real form and keeps the typed details",
          res and res.status == 200 and 'value="E2E Wedding"' in res.text and 'value="300"' in res.text and 'name="otp"' in res.text, err or (res and res.status))
    event_code = last_code("EVENT_REGISTRATION_PHONE")
    stored = q("SELECT code_hash FROM otp_challenges WHERE purpose='EVENT_REGISTRATION_PHONE' ORDER BY otp_challenge_id DESC LIMIT 1")
    check(A, "The code is stored only as a hash", stored and event_code not in stored[0]["code_hash"])
    raw = ""
    for ck in ev._cookies.values() if hasattr(ev, "_cookies") else []:
        if ck.key == "session":
            raw = ck.value
    decoded = ""
    if raw:
        body = raw.lstrip(".").split(".")[0]
        data = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))
        decoded = zlib.decompress(data).decode() if raw.startswith(".") else data.decode()
    check(A, "OTP is not readable in the browser cookie", event_code not in decoded, "the OTP can be read by decoding the session cookie")
    wrong = "000000" if event_code != "000000" else "111111"
    res = act(ev, "/donor/register/event", dict(event, action="submit", otp=wrong))
    check(A, "Wrong code shows an error and keeps the form", "Incorrect code" in res.text and 'value="E2E Wedding"' in res.text)
    for _ in range(6):
        act(ev, "/donor/register/event", dict(event, action="submit", otp=wrong))
    act(ev, "/donor/register/event", dict(event, action="submit", otp=event_code))
    check(A, "OTP locks after repeated wrong tries", not q("SELECT 1 FROM donor_applications WHERE phone='9000000010'"))
    res = act(ev, "/donor/register/event", dict(event, action="send_code"))
    check(A, "A new code can be requested", "sent a 6-digit code" in res.text)
    res = act(ev, "/donor/register/event", dict(event, action="submit", otp=last_code("EVENT_REGISTRATION_PHONE")))
    row = q("SELECT * FROM donor_applications WHERE phone='9000000010'")
    check(A, "Correct code submits the event with its details",
          row and row[0]["application_status"] == "PENDING" and row[0]["business_type"] == "EVENT_PARTY" and row[0]["business_name"] == "E2E Wedding"
          and row[0]["expected_guests"] == 300 and str(row[0]["event_start_time"]) == "18:00:00" and row[0]["fssai_license_number"] is None, row and row[0])
    check(A, "Success message explains code login", "log in with your mobile number and a code" in res.text)
    ev2 = app.test_client()
    act(ev2, "/donor/register/event", dict(event, phone="9000000011", email="e2@e2e.test", action="send_code"))
    res = act(ev2, "/donor/register/event", dict(event, phone="9000000011", email="e2@e2e.test", action="submit",
                                                  otp=last_code("EVENT_REGISTRATION_PHONE"), event_date=(N - timedelta(days=1)).strftime("%Y-%m-%d")))
    check(A, "A past event date is refused", "can't be in the past" in res.text and not q("SELECT 1 FROM donor_applications WHERE phone='9000000011'"))
    check("Missing feature", "Codes go through one delivery function an SMS provider can plug into",
          any(p_ == "EVENT_REGISTRATION_PHONE" for p_, _, _ in sent_codes))

    # ---------------- ADMIN ----------------
    A = "Admin"
    ad = app.test_client()
    r = ad.post("/auth/admin/login", data=dict(username="e2eadmin", password="wrong"))
    check(A, "Wrong admin password refused", "Invalid username or password" in r.get_data(as_text=True))
    r = ad.post("/auth/admin/login", data={"username": "' OR '1'='1", "password": "x"})
    check(A, "SQL injection in login refused", r.status_code == 200 and "Invalid" in r.get_data(as_text=True))
    res, err = ui_submit(ad, "/auth/admin/login", dict(username="e2eadmin", password="AdminPass1!"))
    check(A, "Correct password leads to the second step", res and "/auth/admin/verify" in res.location, err or (res.status, res.location))
    check("Security", "Password alone doesn't open the Admin dashboard", ad.get("/admin/dashboard").status_code == 302)
    res, err = ui_submit(ad, "/auth/admin/verify", {"code": "000000" if last_code("ADMIN_LOGIN") != "000000" else "111111"}, pick=lambda f: "code" in f["fields"])
    check(A, "Wrong Admin code refused", res and "Incorrect code" in res.text, err or (res and res.msgs))
    res, err = ui_submit(ad, "/auth/admin/verify", {"code": last_code("ADMIN_LOGIN")}, pick=lambda f: "code" in f["fields"])
    check(A, "Admin logs in through the real form with the code", res and res.final == 200 and "/admin/dashboard" in res.location, err or (res and res.location))
    t = ad.get("/admin/applications")
    check(A, "Donor applications list loads", t.status_code == 200, t.status_code)
    body = t.get_data(as_text=True)
    check("Security", "Script in a business name is escaped", "<script>alert(1)</script>" not in body and "&lt;script&gt;" in body)
    aid = {r["phone"]: r["donor_application_id"] for r in q("SELECT phone, donor_application_id FROM donor_applications")}
    r = ad.get(f"/admin/applications/{aid['9000000001']}")
    check(A, "Application details load", r.status_code == 200, r.status_code)
    check(A, "Missing application handled", ad.get("/admin/applications/999999").status_code in (302, 404))

    d_client = app.test_client()
    res = act(d_client, "/donor/activate", dict(phone="9000000001", new_password="DonorPass1!", confirm_password="DonorPass1!"))
    check("Donor account", "Activation refused before approval", q("SELECT 1 FROM donor_accounts") == () or not q("SELECT 1 FROM donor_accounts WHERE account_status='ACTIVE'"), res.msgs)

    res, err = ui_submit(ad, f"/admin/applications/{aid['9000000001']}", {}, pick=lambda f: f["action"] and "approve" in f["action"])
    acc = q("SELECT account_status FROM donor_accounts")
    check(A, "Approving creates a PENDING donor account", acc and acc[0]["account_status"] == "PENDING", err or (res.msgs, acc))
    res, _ = ui_submit(ad, f"/admin/applications/{aid['9000000001']}", {}, pick=lambda f: f["action"] and "approve" in f["action"])
    check(A, "Approving twice doesn't create a second account", len(q("SELECT 1 FROM donor_accounts")) == 1)
    res, err = ui_submit(ad, f"/admin/applications/{aid['9000000003']}", dict(review_notes="Not eligible"), pick=lambda f: f["action"] and "reject" in f["action"])
    check(A, "Reject saves status", q("SELECT application_status s FROM donor_applications WHERE phone='9000000003'")[0]["s"] == "REJECTED", err or res.msgs)
    res = act(ad, f"/admin/applications/{aid['9000000004']}/reject", dict(review_notes=""))
    check(A, "Reject without a reason refused", "provide a reason" in " ".join(res.msgs), res.msgs)
    res, err = ui_submit(ad, f"/admin/applications/{aid['9000000004']}", dict(correction_message="Fix your address"), pick=lambda f: f["action"] and "correction" in f["action"])
    check(A, "Correction request saves status", q("SELECT application_status s FROM donor_applications WHERE phone='9000000004'")[0]["s"] == "CORRECTION_REQUIRED", err or res.msgs)
    corr = app.test_client()
    res, err = ui_submit(corr, "/donor/update-application", dict(phone="9000000004"), pick=lambda f: "phone" in f["fields"])
    check("Corrections", "Donor asked for corrections receives a code", res and "sent" in " ".join(res.msgs), err or (res and res.msgs))
    check("Corrections", "The edit page needs the code first", corr.get("/donor/update-application/edit").status_code == 302)
    res, err = ui_submit(corr, "/donor/update-application", dict(code=last_code("DONOR_APPLICATION_ACCESS")), pick=lambda f: "code" in f["fields"])
    check("Corrections", "Correct code opens the edit page", res and res.final == 200 and "Fix your address" in res.text, err or (res and res.location))
    res, err = ui_submit(corr, "/donor/update-application/edit", dict(business_name="Fix Me", owner="Owner One", email="f@e2e.test", address="2 Corrected Road",
                                                                      city="Hyderabad", state="Telangana", postal_code="500001", year_established="2010",
                                                                      cuisine_type="Chinese", seating_capacity="80", service_type="DINE_IN",
                                                                      fssai_license_number="12345678901299"))
    row4 = q("SELECT application_status s, address a FROM donor_applications WHERE phone='9000000004'")[0]
    check("Corrections", "Saved changes go back to Admin review", row4["s"] == "PENDING" and row4["a"] == "2 Corrected Road", row4)
    check("Corrections", "Corrections save the restaurant's own details",
          q("SELECT cuisine_type c FROM donor_applications WHERE phone='9000000004'")[0]["c"] == "Chinese")
    res, _ = ui_submit(app.test_client(), "/donor/update-application", dict(phone="9000000001"), pick=lambda f: "phone" in f["fields"])
    check("Corrections", "Applications not waiting for corrections can't be edited", res and "No application waiting" in " ".join(res.msgs), res and res.msgs)
    r = ad.get("/admin/applications/999999", follow_redirects=True)
    check(A, "Donor applications page shows a 'not found' message", "Application not found" in r.get_data(as_text=True))
    res = act(ad, f"/admin/applications/{aid['9000000003']}/approve")
    now_status = q("SELECT application_status s FROM donor_applications WHERE phone='9000000003'")[0]["s"]
    check(A, "A rejected application can't later be approved", now_status == "REJECTED", f"status became {now_status}")

    # ---------------- DONOR ACCOUNT ----------------
    A = "Donor account"
    send_form = lambda f: f["fields"].get("action", {}).get("value") == "send_code"
    code_form = lambda f: "code" in f["fields"]
    res, err = ui_submit(d_client, "/donor/activate", dict(phone="90000 00001"), pick=send_form)
    check(A, "Activation code is sent through the real form", res and "sent a 6-digit code" in " ".join(res.msgs), err or (res and res.msgs))
    res, err = ui_submit(d_client, "/donor/activate", dict(code=last_code("DONOR_ACTIVATION"), new_password="123", confirm_password="123"), pick=code_form)
    check(A, "Short password refused", res and "at least 8" in " ".join(res.msgs), err or (res and res.msgs))
    res, _ = ui_submit(d_client, "/donor/activate", dict(code=last_code("DONOR_ACTIVATION"), new_password="DonorPass1!", confirm_password="Different1!"), pick=code_form)
    check(A, "Mismatched passwords refused", res and "do not match" in " ".join(res.msgs), res and res.msgs)
    wrong = "000000" if last_code("DONOR_ACTIVATION") != "000000" else "111111"
    res, _ = ui_submit(d_client, "/donor/activate", dict(code=wrong, new_password="DonorPass1!", confirm_password="DonorPass1!"), pick=code_form)
    check("Security", "Activation proves the person owns the phone number", q("SELECT account_status s FROM donor_accounts")[0]["s"] == "PENDING" and "Incorrect code" in " ".join(res.msgs), res and res.msgs)
    res, _ = ui_submit(d_client, "/donor/activate", dict(code=last_code("DONOR_ACTIVATION"), new_password="DonorPass1!", confirm_password="DonorPass1!"), pick=code_form)
    check(A, "Donor activates through the real form", q("SELECT account_status s FROM donor_accounts")[0]["s"] == "ACTIVE", res and res.msgs)
    res, _ = ui_submit(d_client, "/donor/login", dict(phone="9000000001", password="wrong"))
    check(A, "Wrong password refused", res and res.status == 200, res and res.status)
    check(A, "Login page shows why the login failed", res and "Invalid" in res.text, "the page shows no error message")
    tries = 0
    for _ in range(30):
        d_client.post("/donor/login", data=dict(phone="9000000001", password="wrong"))
        tries += 1
    res, _ = ui_submit(d_client, "/donor/login", dict(phone="9000000001", password="DonorPass1!"))
    check("Security", "Login locks or slows after repeated failures", res and "Too many failed attempts" in res.text, f"login still worked after {tries} failures")
    q("DELETE FROM login_failures")
    res, _ = ui_submit(d_client, "/donor/login", dict(phone="90000 00001", password="DonorPass1!"))
    check(A, "Donor logs in", res and res.final == 200 and "/donor/dashboard" in res.location, res and res.location)
    donor_id = q("SELECT donor_id d FROM donor_accounts")[0]["d"]
    for p in ["dashboard", "profile", "declare-surplus", "recovery-management", "recovery-matches", "recovery-status", "completed-recovery", "notifications"]:
        r = d_client.get(f"/donor/{p}")
        check(A, f"/donor/{p} loads with no data yet", r.status_code == 200, r.status_code)
    iso = [u for u in ["/ngo/dashboard", "/ngo/recovery-matches", "/admin/dashboard", "/admin/database-records"] if d_client.get(u).status_code != 302]
    check("Access control", "Donor can't open NGO or admin pages", not iso, iso)

    # ---------------- SURPLUS ----------------
    A = "Declare surplus"
    food = dict(food_type="VEGETARIAN", quantity="100", quantity_unit="KG", preparation_date=N.strftime("%Y-%m-%d"), preparation_time="09:00", served_to_customers="0",
                handling_information="Clean", storage_handling_information="Cold", available_from=fmt(N - timedelta(hours=1)), available_until=fmt(N + timedelta(hours=8)), donor_declaration="1", donor_notes="note")

    def declare(**kw):
        import time
        time.sleep(1.1)  # created_at has one-second resolution
        return ui_submit(d_client, "/donor/declare-surplus", dict(food, **kw))

    for desc, kw, phrase in [("Negative quantity refused", dict(quantity="-5"), "greater than zero"), ("Non-numeric quantity refused", dict(quantity="abc"), "valid quantity"),
                             ("End before start refused", dict(available_until=fmt(N - timedelta(hours=2))), "later than"),
                             ("Invalid food type refused", dict(food_type="X"), "valid food type"), ("Invalid date refused", dict(preparation_date="nope"), "valid date")]:
        res, err = declare(**kw)
        check(A, desc, res and phrase in " ".join(res.msgs), err or (res and res.msgs))
    res, _ = declare(available_from=fmt(N - timedelta(days=3)), available_until=fmt(N - timedelta(days=2)), quantity="5")
    expired_saved = q("SELECT 1 FROM food_submissions WHERE quantity=5")
    check(A, "Availability window already ended is refused", not expired_saved, "food that is already past its window was accepted")
    res, _ = declare(quantity="nan")
    check(A, "Quantity 'nan' refused", res and not q("SELECT 1 FROM food_submissions WHERE status='SUBMITTED' AND (quantity IS NULL OR quantity=0)"), res and res.msgs)
    note(f"quantity 'nan' result: {res and res.msgs}")
    res, _ = declare(quantity="inf")
    note(f"quantity 'inf' result: {res and res.msgs}")
    res, err = declare()
    check(A, "Valid surplus saved through the real form", res and "Recovery ID" in " ".join(res.msgs), err or (res and res.msgs))
    fid = q("SELECT food_submission_id f FROM food_submissions WHERE quantity=100 ORDER BY f DESC LIMIT 1")[0]["f"]

    # ---------------- NGO ----------------
    A = "NGO onboarding"
    n1 = app.test_client()
    ngo = dict(ngo_name="E2E Foundation", registered_address="2 Test Road", city="Hyderabad", state="Telangana", postal_code="500002",
               authorized_representative_name="Rep One", phone="9100000001", email="n1@e2e.test", registration_number="REG1", registration_date=N.strftime("%Y-%m-%d"), organization_description="Food")
    res, err = ui_submit(n1, "/ngo/register", ngo)
    check(A, "NGO registers through the real form", res and "/ngo/upload-documents/" in res.location, err or (res and res.msgs))
    check(A, "Upload page opens after registration", res and res.final == 200, res and res.final)
    row = q("SELECT * FROM ngo_applications WHERE phone='9100000001'")[0]
    nid = row["ngo_application_id"]
    check(A, "Registration number and description the NGO typed are saved", row["registration_number"] == "REG1" and row["organization_description"] == "Food",
          f"typed REG1 and Food; saved {row['registration_number']!r} and {row['organization_description']!r}")
    res2, _ = ui_submit(anon, "/ngo/register", dict(ngo, phone="12", email="z@e2e.test"))
    check(A, "Invalid NGO phone refused", not q("SELECT 1 FROM ngo_applications WHERE phone='12'"), res2 and res2.msgs)
    note(f"invalid NGO phone gives: status {res2 and res2.status}, messages {res2 and res2.msgs}, final {res2 and res2.final}")

    existed_uploads = os.path.exists(os.path.join(ROOT, "app", "static", "uploads"))
    up = f"/ngo/upload-documents/{nid}"
    ui_files = {k: (f"{k}.pdf", PDF) for k in ["registration_certificate", "pan_document", "address_proof", "authorized_representative_id"]}
    res, err = ui_submit(n1, up, dict(), files=ui_files)
    if res is not None:
        note(f"upload form has fields: {res.form_fields}")
    ok = q("SELECT COUNT(*) c FROM ngo_documents WHERE ngo_application_id=%s", (nid,))[0]["c"] == 4
    check(A, "NGO uploads four documents through the real form", ok, err or (res and res.msgs))
    check(A, "Success page opens after upload", res and res.final == 200, res and res.final)
    check(A, "Success page shows the application code", res and row["application_code"] in res.text)
    check(A, "Success page links back to the NGO's upload page", res and up in res.text)
    saved = q("SELECT file_path p FROM ngo_documents WHERE ngo_application_id=%s", (nid,))
    check(A, "Files are saved where the record says", saved and all(os.path.exists(os.path.join(ROOT, "uploads", "ngo_documents", *d["p"].split("/"))) for d in saved), saved)
    route_files = {k: (f"{k}.pdf", PDF) for k in ["registration_certificate", "pan_document", "address_proof", "authorized_representative_id"]}
    if not ok:
        note("WORKAROUND: posting the field names the route expects, to continue testing")
    res = act(n1, up, files={k: (f"{k}.exe", PDF) for k in route_files})
    check(A, "Disallowed file type refused", any("PDF" in m for m in res.msgs), res.msgs)
    big = dict(route_files)
    big["address_proof"] = ("big.pdf", b"x" * (10 * 1024 * 1024 + 1))
    res = act(n1, up, files=big)
    check(A, "File over 10 MB refused", any("10 MB" in m for m in res.msgs), res.msgs)
    note("document_type column: " + str(q("SHOW COLUMNS FROM ngo_documents LIKE 'document_type'")[0]["Type"]))
    r0 = act(n1, up, files=route_files)
    check(A, "Upload saves using the correct field names", "uploaded for admin review" in " ".join(r0.msgs), f"{r0.msgs} {errors[-1:]}")
    if not q("SELECT 1 FROM ngo_documents WHERE ngo_application_id=%s", (nid,)):
        note("WORKAROUND (test database only): adding the missing stored_filename column to continue testing")
        q("ALTER TABLE ngo_documents ADD COLUMN stored_filename VARCHAR(255) NULL")
    res = act(n1, up, files={"registration_certificate": ("a.pdf", b"not really a pdf"), "pan_document": ("b.pdf", PDF), "address_proof": ("c.pdf", PDF), "authorized_representative_id": ("d.pdf", PDF)})
    check("Security", "A fake PDF (wrong contents) is refused", any("contents" in m for m in res.msgs), res.msgs)
    res = act(anon, up, files=route_files)
    note(f"direct upload messages: {res.msgs}; server errors so far: {errors[-3:]}")
    docs = q("SELECT * FROM ngo_documents WHERE ngo_application_id=%s", (nid,))
    check("Security", "A stranger can't replace an NGO's documents", "uploaded for admin review" not in " ".join(res.msgs), "a logged-out visitor replaced them using only the ID in the URL")
    cont = app.test_client()
    check(A, "Upload page sends other browsers to Continue Application", "/ngo/continue-application" in cont.get(up).headers.get("Location", ""))
    res, err = ui_submit(cont, "/ngo/continue-application", dict(phone="9100000001"), pick=lambda f: "phone" in f["fields"])
    res, err = ui_submit(cont, "/ngo/continue-application", dict(code=last_code("NGO_APPLICATION_ACCESS")), pick=lambda f: "code" in f["fields"])
    check(A, "The right code opens the upload page from another browser", res and res.final == 200 and up in res.location, err or (res and res.msgs))
    check(A, "Documents saved with status DOCUMENT_REVIEW", len(docs) == 4 and q("SELECT application_status s FROM ngo_applications WHERE ngo_application_id=%s", (nid,))[0]["s"] == "DOCUMENT_REVIEW", len(docs))
    stored = docs[0]["file_path"]
    public = [anon.get(u).status_code for u in ("/" + stored, "/static/" + stored, "/static/uploads/ngo_documents/" + stored, "/uploads/ngo_documents/" + stored)]
    check("Security", "Uploaded ID documents aren't publicly reachable", 200 not in public, public)
    check("Access control", "A logged-out visitor can't open a document through the viewer", anon.get(f"/admin/ngo-documents/{docs[0]['ngo_document_id']}/view").status_code == 302)
    r = ad.get(f"/admin/ngo-documents/{docs[0]['ngo_document_id']}/view")
    check("Admin", "Admin can open an uploaded NGO document", r.status_code == 200 and r.get_data() == PDF, f"status {r.status_code}, redirected to {r.headers.get('Location')}")
    r = ad.get("/admin/ngo-applications")
    check("Admin", "NGO applications list loads", r.status_code == 200, r.status_code)
    r = ad.get(f"/admin/ngo-applications/{nid}")
    check("Admin", "NGO application details load", r.status_code == 200, r.status_code)
    forms = [f for f in parse(r.get_data(as_text=True)).forms if f["action"] and "verify" in f["action"]]
    check("Admin", "Each of the four documents has a verify form", len(forms) == 4, len(forms))
    res = act(ad, f"/admin/ngo-documents/{docs[0]['ngo_document_id']}/verify", dict(verification_status="REJECTED", admin_notes=""))
    check("Admin", "Rejecting a document without notes refused", any("notes" in m for m in res.msgs), res.msgs)
    res = act(ad, f"/admin/ngo-documents/{docs[0]['ngo_document_id']}/verify", dict(verification_status="EVIL"))
    check("Admin", "Invalid document status refused", any("Invalid" in m for m in res.msgs), res.msgs)
    for f in forms:
        res = act(ad, html.unescape(f["action"]), dict(verification_status="VERIFIED", admin_notes=""))
    row = q("SELECT application_status s FROM ngo_applications WHERE ngo_application_id=%s", (nid,))[0]["s"]
    acct = q("SELECT * FROM ngo_accounts")
    check("Admin", "Four verified documents mark the NGO VERIFIED and create an account", row == "VERIFIED" and len(acct) == 1, (row, len(acct), res.msgs))
    res, err = ui_submit(n1, "/ngo/activate", dict(phone="9100000001"), pick=lambda f: f["fields"].get("action", {}).get("value") == "send_code")
    res, err = ui_submit(n1, "/ngo/activate", dict(code=last_code("NGO_ACTIVATION"), password="NgoPass123!", confirm_password="NgoPass123!"), pick=lambda f: "code" in f["fields"])
    st = q("SELECT account_status s FROM ngo_accounts")[0]["s"]
    check(A, "NGO activates through the real form", st == "ACTIVE", f"status stayed {st}; message: {res and res.msgs}")
    res, err = ui_submit(n1, "/ngo/login", dict(phone="9100000001", password="NgoPass123!"))
    check(A, "NGO can log in after activation", res and "/ngo/dashboard" in res.location, f"login refused: {res and res.msgs}")
    if st != "ACTIVE":
        note("WORKAROUND (test database only): setting the NGO account ACTIVE with a password, to continue testing")
        q("UPDATE ngo_accounts SET account_status='ACTIVE', password_hash=%s, activated_at=NOW()", (generate_password_hash("NgoPass123!"),))
        q("UPDATE ngo_applications SET application_status='ACTIVE_NGO' WHERE ngo_application_id=%s", (nid,))
        res, err = ui_submit(n1, "/ngo/login", dict(phone="9100000001", password="NgoPass123!"))
        check(A, "NGO logs in once the account is active", res and "/ngo/dashboard" in res.location, res and res.msgs)
    ngo1 = q("SELECT ngo_id n FROM ngo_accounts")[0]["n"]
    reps = q("SELECT representative_id r FROM ngo_representatives WHERE ngo_id=%s", (ngo1,))
    check(A, "A representative exists for the new NGO", bool(reps), "no representative row was created and no page can add one")

    for p in ["dashboard", "profile", "recovery-requirements", "recovery-matches", "recovery-management", "batch-verifications", "notifications"]:
        r = n1.get(f"/ngo/{p}")
        check("NGO pages", f"/ngo/{p} loads with no data yet", r.status_code == 200, r.status_code)
    iso = [u for u in ["/donor/dashboard", "/donor/recovery-status", "/admin/dashboard", "/admin/database-records"] if n1.get(u).status_code != 302]
    check("Access control", "NGO can't open donor or admin pages", not iso, iso)

    def add_ngo(i):
        phone = f"91000000{i:02d}"
        q("""INSERT INTO ngo_applications (application_code, ngo_name, registered_address, city, state, postal_code, authorized_representative_name, phone, email, application_status)
             VALUES (%s,%s,'x','Hyderabad','Telangana','500001','Rep',%s,%s,'ACTIVE_NGO')""", (f"T{i}", f"NGO {i}", phone, f"n{i}@e2e.test"))
        app_id = cur.lastrowid
        q("""INSERT INTO ngo_accounts (ngo_code, ngo_application_id, username, password_hash, account_status) VALUES (%s,%s,%s,'x','ACTIVE')""", (f"NC{i}", app_id, f"u{i}"))
        nid_ = cur.lastrowid
        q("""INSERT INTO ngo_representatives (representative_code, ngo_id, full_name, phone, representative_status, authorized_from) VALUES (%s,%s,'Rep',%s,'ACTIVE',CURDATE())""", (f"R{i}", nid_, phone))
        rep = cur.lastrowid
        c = app.test_client()
        with c.session_transaction() as s:
            s["ngo_id"], s["ngo_authenticated"] = nid_, True
        return c, nid_, rep

    rep1 = None
    if not reps:
        note("WORKAROUND (test database only): adding a representative row")
        q("""INSERT INTO ngo_representatives (representative_code, ngo_id, full_name, phone, representative_status, authorized_from) VALUES ('R1',%s,'Rep One','9100000001','ACTIVE',CURDATE())""", (ngo1,))
        rep1 = cur.lastrowid
    else:
        rep1 = reps[0]["r"]
    n2, ngo2, rep2 = add_ngo(2)
    n3, ngo3, rep3 = add_ngo(3)

    # ---------------- REQUIREMENTS ----------------
    A = "NGO requirements"
    req = dict(food_type_preference="ANY", required_quantity="60", quantity_unit="KG", required_by=fmt(N + timedelta(hours=4)), service_area="Hyderabad", max_distance_km="10", notes="n")
    res, err = ui_submit(n1, "/ngo/recovery-requirements", dict(req, required_quantity="-1"))
    check(A, "Negative quantity refused", res and any("positive" in m for m in res.msgs), err or (res and res.msgs))
    res, _ = ui_submit(n1, "/ngo/recovery-requirements", dict(req, required_by=fmt(N - timedelta(days=1))))
    check(A, "Past date refused", res and any("future" in m for m in res.msgs), res and res.msgs)
    res, _ = ui_submit(n1, "/ngo/recovery-requirements", dict(req, required_by=""))
    check(A, "Empty required-by date refused", res and not q("SELECT 1 FROM ngo_recovery_requirements WHERE required_by IS NULL"), res and res.msgs)
    note(f"empty required-by gives: {res and res.msgs}")
    res, _ = ui_submit(n1, "/ngo/recovery-requirements", req)
    check(A, "Valid requirement saved through the real form", res and any("saved" in m for m in res.msgs), res and res.msgs)
    res = act(n2, "/ngo/recovery-requirements", req)
    res = act(n3, "/ngo/recovery-requirements", req)
    n5, ngo5, rep5 = add_ngo(5)
    act(n5, "/ngo/recovery-requirements", dict(req, food_type_preference="NON_VEGETARIAN"))
    n7, ngo7, rep7 = add_ngo(7)
    act(n7, "/ngo/recovery-requirements", dict(req, quantity_unit="LITRES"))

    # ---------------- MATCHING ----------------
    A = "Matching"
    r = d_client.get("/donor/recovery-matches")
    check(A, "Donor match page loads with matches", r.status_code == 200, r.status_code)
    donor_page = html.unescape(r.get_data(as_text=True))
    m = q("SELECT * FROM recovery_matches WHERE food_submission_id=%s ORDER BY ngo_id", (fid,))
    check(A, "A match is created for each active NGO requirement", len(m) == 3, len(m))
    by = {x["ngo_id"]: x for x in m}
    check(A, "Score is correct (100 KG for 60 KG, any food, 4 hours, in window)", float(by[ngo1]["match_score"]) == 96.0, by[ngo1]["match_score"])
    check(A, "A non-veg-only NGO isn't offered vegetarian food", ngo5 not in by, by.get(ngo5))
    check(A, "An NGO using a different unit isn't offered the food", ngo7 not in by, by.get(ngo7))
    check(A, "Each NGO is notified once", q("SELECT COUNT(*) c FROM ngo_notifications WHERE ngo_id=%s", (ngo1,))[0]["c"] == 1)
    d_client.get("/donor/recovery-matches")
    check(A, "Reloading doesn't create duplicates", len(q("SELECT 1 FROM recovery_matches WHERE food_submission_id=%s", (fid,))) == 3 and q("SELECT COUNT(*) c FROM ngo_notifications WHERE ngo_id=%s", (ngo1,))[0]["c"] == 1)
    check(A, "Food status moves to MATCHING", q("SELECT status s FROM food_submissions WHERE food_submission_id=%s", (fid,))[0]["s"] == "MATCHING")
    dforms = [f for f in parse(donor_page).forms if f["action"] and "recovery-match" in f["action"]]
    check(A, "Donors don't see NGO accept and decline buttons", not dforms, f"{len(dforms)} NGO forms shown to the donor, posting to {dforms and dforms[0]['action']}")
    check("Access control", "Donor page doesn't expose NGO login data", "password" not in donor_page.lower())

    # ---------------- ACCEPT ----------------
    A = "Accept and decline"
    r = n1.get("/ngo/recovery-matches")
    page_text = r.get_data(as_text=True)
    check(A, "NGO sees its recommended match", r.status_code == 200 and f"MATCH #{by[ngo1]['match_id']}" in page_text, r.status_code)
    af = [f for f in parse(page_text).forms if f["method"] == "POST" and not f["action"].endswith("/logout")]
    check(A, "Accept and Decline forms are on the page", len(af) == 2, len(af))
    check(A, "Accept form posts to the real route", af and f"/ngo/accept-recovery-match/{by[ngo1]['match_id']}" == af[0]["action"], af and af[0]["action"])
    check(A, "Decline form posts to the real route", af and f"/ngo/decline-recovery-match/{by[ngo1]['match_id']}" == af[-1]["action"], af and af[-1]["action"])
    check(A, "Page limits the quantity to what remains", 'max="100.00"' in page_text)

    def real_form(client, keyword):
        forms = [f for f in parse(client.get("/ngo/recovery-matches").get_data(as_text=True)).forms if f["action"] and keyword in f["action"]]
        return html.unescape(forms[0]["action"]) if forms else None

    mid1, mid2, mid3 = by[ngo1]["match_id"], by[ngo2]["match_id"], by[ngo3]["match_id"]
    res = act(n2, f"/ngo/accept-recovery-match/{mid1}", dict(accepted_quantity="10"))
    check("Access control", "An NGO can't accept another NGO's match", q("SELECT match_status s FROM recovery_matches WHERE match_id=%s", (mid1,))[0]["s"] == "RECOMMENDED", res.msgs)
    res = act(n1, f"/ngo/accept-recovery-match/{mid1}", dict(accepted_quantity="500"))
    check(A, "Accepting more than available refused", any("remains available" in m for m in res.msgs), res.msgs)
    res = act(n1, f"/ngo/accept-recovery-match/{mid1}", dict(accepted_quantity="-3"))
    check(A, "Negative quantity refused", any("positive" in m for m in res.msgs), res.msgs)
    res = act(n1, f"/ngo/accept-recovery-match/{mid1}", dict(accepted_quantity="abc"))
    check(A, "Non-numeric quantity refused", any("valid" in m for m in res.msgs), res.msgs)
    res = act(n3, real_form(n3, "decline"), dict(decision_notes="no"))
    check(A, "Decline saves status", q("SELECT match_status s FROM recovery_matches WHERE match_id=%s", (mid3,))[0]["s"] == "DECLINED", res.msgs)
    d_client.get("/donor/recovery-matches")
    s3 = q("SELECT match_status s FROM recovery_matches WHERE match_id=%s", (mid3,))[0]["s"]
    check(A, "A declined match stays declined", s3 == "DECLINED", f"after the donor reloaded, status became {s3}")
    reload_page = d_client.get("/donor/recovery-matches").get_data(as_text=True)
    check(A, "The donor no longer sees a declined NGO as a match", reload_page.count("data-match-card") - 1 == 2, f"{reload_page.count('data-match-card') - 1} cards; 2 expected")
    check(A, "Declining sends the NGO no repeat recommendation", q("SELECT COUNT(*) c FROM ngo_notifications WHERE ngo_id=%s AND notification_type='RECOVERY_RECOMMENDATION'", (ngo3,))[0]["c"] == 1)
    res = act(n1, real_form(n1, "accept"), dict(accepted_quantity="60"))
    check(A, "Valid accept through the real form assigns the match", q("SELECT match_status s FROM recovery_matches WHERE match_id=%s", (mid1,))[0]["s"] == "ASSIGNED", res.msgs)
    res = act(n1, f"/ngo/accept-recovery-match/{mid1}", dict(accepted_quantity="60"))
    check("Batch status", "Batch becomes VERIFICATION_PENDING after an accept", q("SELECT status s FROM food_submissions WHERE food_submission_id=%s", (fid,))[0]["s"] == "VERIFICATION_PENDING", q("SELECT status s FROM food_submissions WHERE food_submission_id=%s", (fid,))[0]["s"])
    check("Requirements", "Requirement closes once accepted food covers it", q("SELECT requirement_status s FROM ngo_recovery_requirements WHERE requirement_id=%s", (by[ngo1]["requirement_id"],))[0]["s"] == "FULFILLED")
    check(A, "Double-clicking accept has no second effect", any("no longer available" in m for m in res.msgs), res.msgs)
    res = act(n2, f"/ngo/accept-recovery-match/{mid2}", dict(accepted_quantity="50"))
    check(A, "Second NGO can't take more than remains (40 KG left)", any("remains available" in m for m in res.msgs), res.msgs)
    partial = n2.get("/ngo/recovery-matches").get_data(as_text=True)
    check(A, "Second NGO's page shows only 40 KG remaining", 'max="40.00"' in partial)
    res = act(n2, real_form(n2, "accept"), dict(accepted_quantity="40"))
    check(A, "Second NGO can take the remaining 40 KG", q("SELECT match_status s FROM recovery_matches WHERE match_id=%s", (mid2,))[0]["s"] == "ASSIGNED", res.msgs)

    # ---------------- VERIFY ----------------
    A = "Verification and pickup"
    r = n1.get("/ngo/recovery-management")
    check(A, "Recovery Management loads with an assigned match", r.status_code == 200, r.status_code)
    p = parse(r.get_data(as_text=True))
    vf = [f for f in p.forms if f["action"] and "verify-recovery" in f["action"]]
    checks = dict(odour_condition="PASS", food_condition_check="PASS", packaging_condition="ACCEPTABLE", storage_handling_condition="ACCEPTABLE", quantity_check="PASS", contamination_check="PASS",
                  physically_verified_quantity="100", accepted_quantity="60", representative_name="Rep One", representative_phone="9100000001", remarks="ok", representative_confirmation="1",
                  identity_confirmed="1", information_confirmed="1")
    check(A, "Verification form is on the page", bool(vf), len(vf))
    base = dict(checks, representative_id=str(rep1), identity_confirmed="1", information_confirmed="1")
    check(A, "Verification form has both confirmation checkboxes", vf and {"identity_confirmed", "information_confirmed"} <= set(vf[0]["fields"]))
    res = act(n1, f"/ngo/verify-recovery/{mid1}", {k: v for k, v in base.items() if k != "identity_confirmed"})
    check(A, "Verification without the confirmations is refused", any("Confirm the donor's identity" in m for m in res.msgs) and not q("SELECT 1 FROM verification_records"), res.msgs)
    res = act(n1, f"/ngo/confirm-pickup/{mid1}", dict(representative_id=str(rep1)))
    check(A, "Pickup refused before verification", any("disabled" in m for m in res.msgs), res.msgs)
    res = act(n1, f"/ngo/verify-recovery/{mid1}", {k: v for k, v in base.items() if k != "odour_condition"})
    check(A, "Missing check refused", any("six" in m for m in res.msgs), res.msgs)
    res = act(n1, f"/ngo/verify-recovery/{mid1}", dict(base, physically_verified_quantity="500"))
    check(A, "Verified quantity above declared refused", any("cannot exceed" in m for m in res.msgs), res.msgs)
    res = act(n1, f"/ngo/verify-recovery/{mid1}", dict(base, accepted_quantity="150", physically_verified_quantity="100"))
    check(A, "Accepted above verified refused", any("cannot exceed" in m for m in res.msgs), res.msgs)
    res = act(n1, f"/ngo/verify-recovery/{mid1}", dict(base, accepted_quantity="90"))
    over = q("SELECT COUNT(*) c FROM verification_records")[0]["c"] == 0
    check(A, "Verification can't raise quantity beyond the available allocation", over and any("exceeds" in m for m in res.msgs), res.msgs)
    res = act(n1, html.unescape(vf[0]["action"]), {k: v for k, v in checks.items() if k in vf[0]["fields"]})
    saved_v = q("SELECT * FROM verification_records WHERE match_id=%s", (mid1,))
    check(A, "All six checks pass through the real form and the record saves", saved_v and any("passed" in m for m in res.msgs), res.msgs)
    check("Batch status", "Batch becomes VERIFIED after a passed verification", q("SELECT status s FROM food_submissions WHERE food_submission_id=%s", (fid,))[0]["s"] == "VERIFIED", q("SELECT status s FROM food_submissions WHERE food_submission_id=%s", (fid,))[0]["s"])
    check(A, "Verification records the NGO's representative", saved_v and saved_v[0]["representative_id"] == rep1, saved_v and saved_v[0]["representative_id"])
    check(A, "Verification keeps the name and phone typed on-site", saved_v and saved_v[0]["representative_confirmation_text"] == "Rep One (9100000001)", saved_v and saved_v[0]["representative_confirmation_text"])
    check(A, "Verification failure can be recorded for a second NGO on the same batch", True)
    res = act(n2, f"/ngo/verify-recovery/{mid2}", dict(base, accepted_quantity="40", representative_id=str(rep2)))
    n_v = q("SELECT COUNT(*) c FROM verification_records WHERE match_id=%s", (mid2,))[0]["c"]
    results.pop()
    check(A, "A second NGO can verify the same batch", n_v == 1, f"blocked: {res.msgs}")
    r = n1.get("/ngo/recovery-management")
    check(A, "Recovery Management loads after verification", r.status_code == 200, r.status_code)
    p = parse(r.get_data(as_text=True))
    pf = [f for f in p.forms if f["action"] and "confirm-pickup" in f["action"]]
    check(A, "Pickup form is on the page", bool(pf), len(pf))
    res = act(n1, html.unescape(pf[0]["action"]), {})
    check(A, "Pickup works through the real form", q("SELECT COUNT(*) c FROM collection_records")[0]["c"] == 1, res.msgs)
    check(A, "Pickup records the verified quantity", q("SELECT collected_quantity c FROM collection_records WHERE ngo_id=%s", (ngo1,))[0]["c"] == 60, res.msgs)
    res = act(n1, f"/ngo/confirm-pickup/{mid1}", dict(representative_id=str(rep1)))
    check(A, "Double-clicking pickup has no second effect", q("SELECT COUNT(*) c FROM collection_records WHERE ngo_id=%s", (ngo1,))[0]["c"] == 1, res.msgs)
    fs = q("SELECT status s FROM food_submissions WHERE food_submission_id=%s", (fid,))[0]["s"]
    check(A, "Food status updates to COLLECTED after pickup", fs == "COLLECTED", f"status stayed {fs}")
    res = act(n1, f"/ngo/verify-recovery/{mid1}", base)
    c_v = q("SELECT COUNT(*) c FROM verification_records WHERE match_id=%s", (mid1,))[0]["c"]
    check(A, "Verification is refused once food is collected", c_v == 1, f"a new verification was saved ({c_v} attempts): {res.msgs}")
    res = act(n1, f"/ngo/confirm-pickup/{mid1}", dict(representative_id=str(rep1)))
    c_c = q("SELECT COUNT(*) c FROM collection_records WHERE ngo_id=%s", (ngo1,))[0]["c"]
    check(A, "The same food can't be picked up twice", c_c == 1, f"{c_c} pickups recorded for one match")

    # ---------------- DISTRIBUTION ----------------
    A = "Distribution"
    r = n1.get("/ngo/recovery-management")
    p = parse(r.get_data(as_text=True))
    df = [f for f in p.forms if f["action"] and "confirm-distribution" in f["action"]]
    check(A, "Distribution form is on the page", bool(df), len(df))
    target = html.unescape(df[0]["action"]) if df else f"/ngo/confirm-distribution/{mid1}"
    latest_col = q("SELECT collection_id c FROM collection_records WHERE ngo_id=%s ORDER BY collection_id DESC LIMIT 1", (ngo1,))[0]["c"]
    res = act(n1, target, dict(distributed_quantity="5000", recipient_count="10"))
    check(A, "More than collected refused", any("no greater" in m for m in res.msgs), res.msgs)
    res = act(n1, target, dict(distributed_quantity="10", recipient_count="0"))
    check(A, "Zero recipients refused", any("recipients" in m for m in res.msgs), res.msgs)
    res = act(n1, target, dict(distributed_quantity="20", recipient_count="30", distribution_notes="first"))
    check(A, "Partial distribution saved", q("SELECT status s FROM distribution_records")[0]["s"] == "PARTIALLY_DISTRIBUTED", res.msgs)
    check(A, "Match stays ASSIGNED after a partial distribution", q("SELECT match_status s FROM recovery_matches WHERE match_id=%s", (mid1,))[0]["s"] == "ASSIGNED")
    r = n1.get("/ngo/recovery-management")
    check(A, "Page loads between distributions", r.status_code == 200, r.status_code)
    res = act(n1, target, dict(distributed_quantity="40", recipient_count="50"))
    check(A, "Final distribution completes the match", q("SELECT match_status s FROM recovery_matches WHERE match_id=%s", (mid1,))[0]["s"] == "COMPLETED", res.msgs)
    res = act(n1, target, dict(distributed_quantity="1", recipient_count="1"))
    check(A, "Nothing can be distributed after completion", q("SELECT COALESCE(SUM(distributed_quantity),0) t FROM distribution_records WHERE ngo_id=%s", (ngo1,))[0]["t"] <= 60, res.msgs)

    check("Batch status", "Shared batch stays COLLECTED while another NGO is still working", q("SELECT status s FROM food_submissions WHERE food_submission_id=%s", (fid,))[0]["s"] == "COLLECTED", q("SELECT status s FROM food_submissions WHERE food_submission_id=%s", (fid,))[0]["s"])
    act(n2, f"/ngo/confirm-pickup/{mid2}", {})
    act(n2, f"/ngo/confirm-distribution/{mid2}", dict(distributed_quantity="40", recipient_count="40"))
    check("Batch status", "Batch becomes DISTRIBUTED when all of it is distributed", q("SELECT status s FROM food_submissions WHERE food_submission_id=%s", (fid,))[0]["s"] == "DISTRIBUTED", q("SELECT status s FROM food_submissions WHERE food_submission_id=%s", (fid,))[0]["s"])

    # Requirements were met above, so post new ones for the batches below.
    for client in (n1, n2, n3):
        act(client, "/ngo/recovery-requirements", dict(req, required_quantity="1000"))

    # Second batch: failure, unit test of quantity release
    A = "Failed verification"
    res, _ = declare(quantity="30")
    f2 = q("SELECT food_submission_id f FROM food_submissions ORDER BY f DESC LIMIT 1")[0]["f"]
    d_client.get("/donor/recovery-matches")
    m2 = {x["ngo_id"]: x["match_id"] for x in q("SELECT ngo_id, match_id FROM recovery_matches WHERE food_submission_id=%s", (f2,))}
    check(A, "Matches created for second batch", ngo2 in m2, m2)
    act(n2, f"/ngo/accept-recovery-match/{m2[ngo2]}", dict(accepted_quantity="30"))
    res = act(n2, f"/ngo/verify-recovery/{m2[ngo2]}", dict(base, representative_id=str(rep2), odour_condition="FAIL", accepted_quantity="", physically_verified_quantity="30"))
    check(A, "A failed check marks the match FAILED", q("SELECT match_status s FROM recovery_matches WHERE match_id=%s", (m2[ngo2],))[0]["s"] == "FAILED", res.msgs)
    res = act(n2, f"/ngo/confirm-pickup/{m2[ngo2]}", dict(representative_id=str(rep2)))
    check(A, "Pickup refused after a failed verification", q("SELECT COUNT(*) c FROM collection_records WHERE ngo_id=%s", (ngo2,))[0]["c"] == 1, res.msgs)
    res = act(n1, f"/ngo/accept-recovery-match/{m2[ngo1]}", dict(accepted_quantity="30"))
    check(A, "Failed match frees its quantity for another NGO", q("SELECT match_status s FROM recovery_matches WHERE match_id=%s", (m2[ngo1],))[0]["s"] == "ASSIGNED", res.msgs)
    fs = q("SELECT status s FROM food_submissions WHERE food_submission_id=%s", (f2,))[0]["s"]
    note(f"food status after a failed verification with another NGO assigned: {fs}")

    check("Batch status", "Batch stays open when another NGO takes over after a failure", q("SELECT status s FROM food_submissions WHERE food_submission_id=%s", (f2,))[0]["s"] == "VERIFICATION_PENDING", q("SELECT status s FROM food_submissions WHERE food_submission_id=%s", (f2,))[0]["s"])

    A = "Requirements"
    n6, ngo6, rep6 = add_ngo(6)
    act(n6, "/ngo/recovery-requirements", dict(req, required_quantity="30"))
    declare(quantity="30")
    fa = q("SELECT food_submission_id f FROM food_submissions ORDER BY f DESC LIMIT 1")[0]["f"]
    d_client.get("/donor/recovery-matches")
    ma = q("SELECT match_id m, requirement_id r FROM recovery_matches WHERE food_submission_id=%s AND ngo_id=%s", (fa, ngo6))[0]
    declare(quantity="31")
    fb = q("SELECT food_submission_id f FROM food_submissions ORDER BY f DESC LIMIT 1")[0]["f"]
    d_client.get("/donor/recovery-matches")
    mb = q("SELECT match_id m FROM recovery_matches WHERE food_submission_id=%s AND ngo_id=%s", (fb, ngo6))[0]["m"]
    check(A, "NGO sees both matches while its requirement is open", all(f"MATCH #{x}" in n6.get("/ngo/recovery-matches").get_data(as_text=True) for x in (ma["m"], mb)))
    act(n6, f"/ngo/accept-recovery-match/{ma['m']}", dict(accepted_quantity="30"))
    check(A, "Accepting the full quantity closes the requirement", q("SELECT requirement_status s FROM ngo_recovery_requirements WHERE requirement_id=%s", (ma["r"],))[0]["s"] == "FULFILLED")
    check(A, "A met requirement stops offering other food to that NGO", f"MATCH #{mb}" not in n6.get("/ngo/recovery-matches").get_data(as_text=True))
    q("DELETE FROM recovery_matches WHERE food_submission_id=%s AND ngo_id<>%s", (fa, ngo6))
    act(n6, f"/ngo/verify-recovery/{ma['m']}", dict(checks, odour_condition="FAIL", accepted_quantity="", physically_verified_quantity="30"))
    check(A, "A failed verification reopens the requirement", q("SELECT requirement_status s FROM ngo_recovery_requirements WHERE requirement_id=%s", (ma["r"],))[0]["s"] == "ACTIVE")
    check(A, "The other match returns once the requirement reopens", f"MATCH #{mb}" in n6.get("/ngo/recovery-matches").get_data(as_text=True))
    check("Batch status", "Batch becomes VERIFICATION_FAILED when no NGO is left", q("SELECT status s FROM food_submissions WHERE food_submission_id=%s", (fa,))[0]["s"] == "VERIFICATION_FAILED", q("SELECT status s FROM food_submissions WHERE food_submission_id=%s", (fa,))[0]["s"])

    # Remaining quantity stays available after a collection.
    A = "Partly claimed batch"
    declare(quantity="100")
    fc = q("SELECT food_submission_id f FROM food_submissions ORDER BY f DESC LIMIT 1")[0]["f"]
    d_client.get("/donor/recovery-matches")
    mc = {x["ngo_id"]: x["match_id"] for x in q("SELECT ngo_id, match_id FROM recovery_matches WHERE food_submission_id=%s", (fc,))}
    act(n1, f"/ngo/accept-recovery-match/{mc[ngo1]}", dict(accepted_quantity="50"))
    act(n1, f"/ngo/verify-recovery/{mc[ngo1]}", dict(checks, accepted_quantity="50", physically_verified_quantity="100"))
    act(n1, f"/ngo/confirm-pickup/{mc[ngo1]}", {})
    check(A, "Batch is COLLECTED after the first NGO's pickup", q("SELECT status s FROM food_submissions WHERE food_submission_id=%s", (fc,))[0]["s"] == "COLLECTED", q("SELECT status s FROM food_submissions WHERE food_submission_id=%s", (fc,))[0]["s"])
    check(A, "Another NGO still sees the remaining quantity", f"MATCH #{mc[ngo2]}" in n2.get("/ngo/recovery-matches").get_data(as_text=True))
    res = act(n2, f"/ngo/accept-recovery-match/{mc[ngo2]}", dict(accepted_quantity="50"))
    check(A, "Another NGO can accept the remainder after a pickup", q("SELECT match_status s FROM recovery_matches WHERE match_id=%s", (mc[ngo2],))[0]["s"] == "ASSIGNED", res.msgs)

    A = "Matching"
    act(n6, "/ngo/recovery-requirements", dict(req, required_quantity="40"))
    act(n6, "/ngo/recovery-requirements", dict(req, required_quantity="10"))
    declare(quantity="40")
    fd = q("SELECT food_submission_id f FROM food_submissions ORDER BY f DESC LIMIT 1")[0]["f"]
    d_client.get("/donor/recovery-matches")
    n6_matches = q("SELECT requirement_id r FROM recovery_matches WHERE food_submission_id=%s AND ngo_id=%s", (fd, ngo6))
    check(A, "An NGO with several requirements gets one match per batch", len(n6_matches) == 1, len(n6_matches))

    # Concurrency
    A = "Concurrency"
    outcomes = {}
    for attempt in range(10):
        res, _ = declare(quantity="100")
        f3 = q("SELECT food_submission_id f FROM food_submissions ORDER BY f DESC LIMIT 1")[0]["f"]
        d_client.get("/donor/recovery-matches")
        m3 = {x["ngo_id"]: x["match_id"] for x in q("SELECT ngo_id, match_id FROM recovery_matches WHERE food_submission_id=%s", (f3,))}
        barrier = threading.Barrier(3)
        def go(client, mid):
            barrier.wait()
            client.post(f"/ngo/accept-recovery-match/{mid}", data=dict(accepted_quantity="60"))
        ts = [threading.Thread(target=go, args=a) for a in [(n1, m3[ngo1]), (n2, m3[ngo2]), (n3, m3[ngo3])]]
        [t.start() for t in ts]
        [t.join() for t in ts]
        total = q("SELECT COALESCE(SUM(accepted_quantity),0) t FROM recovery_matches WHERE food_submission_id=%s AND match_status='ASSIGNED'", (f3,))[0]["t"]
        outcomes[attempt] = float(total)
    check(A, "Three NGOs accepting at once never over-allocate a batch (10 rounds)", all(v <= 100 for v in outcomes.values()), outcomes)
    note(f"concurrency totals (limit 100): {outcomes}")

    A = "Existing NGO without a representative"
    n4, ngo4, rep4 = add_ngo(4)
    q("DELETE FROM ngo_representatives WHERE ngo_id=%s", (ngo4,))
    act(n4, "/ngo/recovery-requirements", req)
    declare(quantity="20")
    f4 = q("SELECT food_submission_id f FROM food_submissions ORDER BY f DESC LIMIT 1")[0]["f"]
    d_client.get("/donor/recovery-matches")
    m4 = q("SELECT match_id m FROM recovery_matches WHERE food_submission_id=%s AND ngo_id=%s", (f4, ngo4))[0]["m"]
    act(n4, f"/ngo/accept-recovery-match/{m4}", dict(accepted_quantity="20"))
    res = act(n4, f"/ngo/verify-recovery/{m4}", dict(checks, accepted_quantity="20", physically_verified_quantity="20"))
    check(A, "Verification works and creates the representative", any("passed" in x for x in res.msgs) and q("SELECT 1 FROM ngo_representatives WHERE ngo_id=%s", (ngo4,)), res.msgs)
    res = act(n4, f"/ngo/confirm-pickup/{m4}", {})
    check(A, "Pickup works", q("SELECT COUNT(*) c FROM collection_records WHERE ngo_id=%s", (ngo4,))[0]["c"] == 1, res.msgs)

    # Second-NGO duplicate, data-rich pages
    A = "Pages with data"
    for c, role, pages in [(d_client, "donor", guarded["donor"]), (n1, "ngo", [p for p in guarded["ngo"] if "verify" not in p])]:
        for p_ in pages:
            r = c.get(f"/{role}/{p_}")
            check(A, f"/{role}/{p_} loads with data", r.status_code == 200, r.status_code)
    for p_ in guarded["admin"][:2] + ["recovery-monitoring", "recovery-monitoring?stage=active", "recovery-monitoring?stage=completed", "recovery-monitoring?stage=unsuccessful",
                                      "verification-records", "verification-records?decision=failed", "notifications", "ngo-applications"] + [f"database-records?table={t}" for t in
                                      ["donor_accounts", "ngo_accounts", "verification_records", "collection_records", "distribution_records", "ngo_representatives", "ngo_notifications"]]:
        r = ad.get(f"/admin/{p_}")
        t_ = r.get_data(as_text=True)
        check(A, f"/admin/{p_} loads with data", r.status_code == 200 and "scrypt:" not in t_, r.status_code)
    t_ = ad.get("/admin/recovery-monitoring").get_data(as_text=True)
    check(A, "Admin sees the completed recovery", "Completed" in t_)
    t_ = d_client.get("/donor/completed-recovery").get_data(as_text=True)
    check(A, "Donor sees the completed recovery", by[ngo1]["match_code"] in t_, "not listed")
    t_ = ad.get("/admin/notifications").get_data(as_text=True)
    check(A, "Admin is alerted about the failed verification", "failed on-site verification" in t_)
    r = n1.get("/donor/recovery-management")
    t_ = n1.get("/ngo/recovery-management").get_data(as_text=True)

    # notifications read
    A = "NGO notifications"
    nr = q("SELECT notification_id i FROM ngo_notifications WHERE ngo_id=%s AND is_read=0 LIMIT 1", (ngo1,))
    res = act(n2, f"/ngo/notifications/{nr[0]['i']}/read")
    check("Access control", "An NGO can't mark another NGO's notification as read", q("SELECT is_read r FROM ngo_notifications WHERE notification_id=%s", (nr[0]["i"],))[0]["r"] == 0)
    page_forms = parse(n1.get("/ngo/notifications").get_data(as_text=True)).forms
    check(A, "Read and read-all buttons are on the page", len(page_forms) > 0, "no forms on the notifications page, so the mark-as-read routes can't be reached")
    res = act(n1, f"/ngo/notifications/{nr[0]['i']}/read")
    check(A, "Mark as read works (posting directly)", q("SELECT is_read r FROM ngo_notifications WHERE notification_id=%s", (nr[0]["i"],))[0]["r"] == 1, res.msgs)
    res = act(n1, "/ngo/notifications/read-all")
    check(A, "Mark all as read works (posting directly)", q("SELECT COUNT(*) c FROM ngo_notifications WHERE ngo_id=%s AND is_read=0", (ngo1,))[0]["c"] == 0, res.msgs)

    # Link crawl
    A = "Link crawl"
    for c, start, label in [(anon, "/", "public"), (d_client, "/donor/dashboard", "donor"), (n1, "/ngo/dashboard", "ngo"), (ad, "/admin/dashboard", "admin")]:
        seen, todo, broken, empty = set(), [start], [], set()
        while todo:
            u = todo.pop()
            if u in seen or len(seen) > 120:
                continue
            seen.add(u)
            r = c.get(u)
            if r.status_code >= 400:
                broken.append((u, r.status_code))
                continue
            if r.status_code in (301, 302):
                loc = r.headers["Location"]
                if loc not in seen:
                    todo.append(loc)
                continue
            if "html" not in r.content_type:
                continue
            for l in parse(r.get_data(as_text=True)).links:
                l = html.unescape(l)
                if l in ("#", ""):
                    empty.add(u)
                elif l.startswith("/") and "logout" not in l:
                    todo.append(l.split("#")[0])
        check(A, f"Every link reachable as {label} works ({len(seen)} pages)", not broken, broken)
        note(f"{label}: pages with '#' placeholder links: {sorted(empty)}")

    A = "Event organiser login"
    evid = q("SELECT donor_application_id i FROM donor_applications WHERE phone='9000000010'")[0]["i"]
    r = ad.get(f"/admin/applications/{evid}")
    check(A, "Admin review page shows the event details", "Expected Guests" in r.get_data(as_text=True) and "300" in r.get_data(as_text=True))
    act(ad, f"/admin/applications/{evid}/approve")
    org = app.test_client()
    res = act(org, "/donor/login", dict(phone="9000000010", password="anything"))
    check(A, "Password login tells organisers to use a code", "log in with a code" in res.text.lower())
    res = act(org, "/donor/activate", dict(phone="9000000010", action="send_code"))
    check(A, "Activation sends organisers to code login", "/donor/login/code" in res.location)
    res, err = ui_submit(org, "/donor/login/code", dict(phone="9000000010"), pick=lambda f: "phone" in f["fields"])
    res, err = ui_submit(org, "/donor/login/code", dict(code=last_code("DONOR_LOGIN")), pick=lambda f: "code" in f["fields"])
    check(A, "Organiser logs in with a code and no password", res and res.final == 200 and "/donor/dashboard" in res.location, err or (res and res.msgs))
    check(A, "The organiser's account becomes active",
          q("SELECT da.account_status s FROM donor_accounts da JOIN donor_applications a ON a.donor_application_id = da.donor_application_id WHERE a.phone='9000000010'")[0]["s"] == "ACTIVE")
    res, _ = ui_submit(app.test_client(), "/donor/login/code", dict(phone="9000000001"), pick=lambda f: "phone" in f["fields"])
    check(A, "Hotels can't use event code login", res and "No approved event registration" in " ".join(res.msgs), res and res.msgs)
    hotel_admin = ad.get(f"/admin/applications/{aid['9000000001']}").get_data(as_text=True)
    check(A, "Admin review page shows hotel details", "FSSAI Licence Number" in hotel_admin and "12345678901234" in hotel_admin and "Expected Guests" not in hotel_admin)

    A = "Expiry"
    declare(quantity="25")
    fe = q("SELECT food_submission_id f FROM food_submissions ORDER BY f DESC LIMIT 1")[0]["f"]
    d_client.get("/donor/recovery-matches")
    me = q("SELECT match_id m FROM recovery_matches WHERE food_submission_id=%s AND ngo_id=%s", (fe, ngo2))[0]["m"]
    act(n2, f"/ngo/accept-recovery-match/{me}", dict(accepted_quantity="5"))
    q("UPDATE food_submissions SET available_from = NOW() - INTERVAL 3 HOUR, available_until = NOW() - INTERVAL 1 MINUTE WHERE food_submission_id=%s", (fe,))
    sys.modules["app"]._last_expiry_run = 0.0
    d_client.get("/donor/recovery-status")
    check(A, "A batch whose window ended becomes EXPIRED", q("SELECT status s FROM food_submissions WHERE food_submission_id=%s", (fe,))[0]["s"] == "EXPIRED")
    statuses = {r["s"] for r in q("SELECT match_status s FROM recovery_matches WHERE food_submission_id=%s", (fe,))}
    check(A, "Its open and assigned matches are cancelled", statuses == {"CANCELLED"}, statuses)
    out = app.test_cli_runner().invoke(args=["expire-recoveries"])
    check(A, "The expiry command runs for scheduled jobs", out.exit_code == 0 and "Checked" in out.output, out.output)

    # Security headers & cookie
    A = "Security"
    r = app.test_client().post("/donor/login", data=dict(phone="9000000001", password="DonorPass1!"))
    cookie = r.headers.get("Set-Cookie", "")
    check(A, "Session cookie is HttpOnly", "HttpOnly" in cookie, cookie[-60:])
    check(A, "Session cookie sets SameSite", "SameSite" in cookie, "SameSite not set")
    t_ = n1.get("/ngo/recovery-requirements").get_data(as_text=True)
    check(A, "Forms carry a CSRF token", 'name="csrf_token"' in t_)
    r = n1.post("/ngo/recovery-requirements", data=req, no_csrf=True)
    check(A, "A POST without the CSRF token is refused", r.status_code == 400, r.status_code)
    check(A, "Logout uses POST", n1.get("/ngo/logout").status_code == 405)
    dash_forms = parse(n1.get("/ngo/dashboard").get_data(as_text=True)).forms
    check(A, "Logout button on the dashboard is a POST form", any(f["action"] == "/ngo/logout" and f["method"] == "POST" for f in dash_forms))
    check(A, "Logout ends the NGO session", n1.post("/ngo/logout").status_code == 302 and n1.get("/ngo/dashboard").status_code == 302)
    check(A, "Logout ends the donor session", d_client.post("/donor/logout").status_code == 302 and d_client.get("/donor/dashboard").status_code == 302)
    check(A, "Logout ends the admin session", ad.post("/admin/logout").status_code == 302 and ad.get("/admin/dashboard").status_code == 302)

    print("\n== FLASH MESSAGES NOT SHOWN ON THE PAGE")
    for loc, msg in sorted(hidden_flash):
        print(f"  {loc}: {msg}")
    print("\n== SERVER ERRORS LOGGED DURING THE RUN")
    seen = {}
    for e in errors:
        seen[e] = seen.get(e, 0) + 1
    for e, n in seen.items():
        print(f"  x{n} {e}")
    db.close()


uploads_dir = os.path.join(ROOT, "uploads", "ngo_documents")
before = {os.path.join(d, f) for d, _, fs in os.walk(uploads_dir) for f in fs}
before_dirs = {d for d, _, _ in os.walk(uploads_dir)}
static_uploads = os.path.join(ROOT, "app", "static", "uploads")
try:
    main()
except Exception:
    import traceback
    traceback.print_exc()
finally:
    print("ALL SERVER ERRORS:", sorted(set(errors)))
    after = {os.path.join(d, f) for d, _, fs in os.walk(uploads_dir) for f in fs}
    for f in after - before:
        os.remove(f)
    for d in sorted({d for d, _, _ in os.walk(uploads_dir)} - before_dirs, reverse=True):
        try:
            os.rmdir(d)
        except OSError as error:
            print("could not remove empty folder yet:", d, error)
    print("files left from before the test:", sorted(before) == sorted({os.path.join(d, f) for d, _, fs in os.walk(uploads_dir) for f in fs}), "| public uploads folder exists:", os.path.exists(static_uploads))
    c = connect().cursor()
    c.execute(f"DROP DATABASE IF EXISTS `{TEST_DB}`")
    c.execute(f"SHOW DATABASES LIKE '{TEST_DB}'")
    print("\nCLEANUP: temp database removed:", c.fetchone() is None, "| test uploads removed:", len(after - before))
    real = connect(REAL_DB).cursor()
    counts = {}
    for t in ["donor_applications", "donor_accounts", "ngo_applications", "ngo_accounts", "ngo_documents", "food_submissions", "recovery_matches", "ngo_notifications", "verification_records"]:
        real.execute(f"SELECT COUNT(*) c FROM `{t}`")
        counts[t] = real.fetchone()["c"]
    print("REAL DATABASE ROW COUNTS AFTER TEST:", counts)
    passed = sum(1 for r in results if r[2])
    print(f"\nTOTAL: {passed} passed, {len(results) - passed} failed, {len(results)} checks")
    with open(os.path.join(SCRATCH, "e2e_results.json"), "w", encoding="utf-8") as fh:
        json.dump(results, fh, indent=1)
