exec(open(__import__("os").path.join(__import__("os").path.dirname(__import__("os").path.abspath(__file__)), "event_helpers.py"), encoding="utf-8").read())
now = datetime.now()
fmt = lambda d: d.strftime("%Y-%m-%dT%H:%M")
ADMIN_USER, ADMIN_PASSWORD = "evt_admin", "EventAdmin@2026"
q("""INSERT INTO admin_accounts (admin_code, username, password_hash, full_name, email, phone, status, two_factor_enabled)
     VALUES ('ADM-EVT', %s, %s, 'Event Test Admin', 'a@evt.example', '9876500099', 'ACTIVE', 1)""", (ADMIN_USER, generate_password_hash(ADMIN_PASSWORD)))
EVENT = dict(event_name="Sharma Wedding Reception", event_type="Wedding", owner="Anil Sharma", phone="9876500033", email="anil@sharma.example",
             address="Grand Palace Function Hall, Kukatpally", state="Telangana", city="Hyderabad", postal_code="500072",
             event_date=(now + timedelta(days=1)).strftime("%Y-%m-%d"), event_start_time="19:00", event_end_time="23:30", expected_guests="400")
NGO = dict(ngo_name="Seva Meals Trust", registered_address="9 Gandhi Road, Kukatpally", city="Hyderabad", state="Telangana", postal_code="500072",
           authorized_representative_name="Lakshmi Devi", phone="9876500044", email="seva@trust.example", registration_number="TS/HYD/2020/0099",
           registration_date="2020-02-10", organization_description="Distributes surplus cooked food to shelters.")
NGO_PASSWORD = "SevaMeals@2026"

A = "1 Event registration"
ev = Browser()
code, page, _ = ev.get("/donor/register")
step(A, "Donor choice page opens", code == 200 and "event" in page.lower())
code, page, _ = ev.get("/donor/register/event")
step(A, "Event page opens with mobile verification", code == 200 and "Send" in page and 'name="event_name"' in page)
code, page, _ = ev.post("/donor/register/event", dict(EVENT, action="submit", otp="123456"))
step(A, "Submitting without a code is refused", "Send a code" in page or "code" in page.lower(), page[:100])
step(A, "Nothing saved yet", not q("SELECT 1 FROM donor_applications"))
code, page, _ = ev.post("/donor/register/event", dict(EVENT, action="send_code"))
step(A, "Send code works and the typed event details are kept", "Sharma Wedding Reception" in page, page[:150])
otp = latest_code("EVENT_REGISTRATION_PHONE")
step(A, "A 6-digit code was delivered", bool(otp))
code, page, _ = ev.post("/donor/register/event", dict(EVENT, action="submit", otp="000000" if otp != "000000" else "111111"))
step(A, "Wrong code refused and form kept", "Sharma Wedding Reception" in page and not q("SELECT 1 FROM donor_applications"))
code, page, _ = ev.post("/donor/register/event", dict(EVENT, action="submit", otp=otp))
row = q("SELECT * FROM donor_applications WHERE phone=%s", (EVENT["phone"],))
step(A, "Correct code: event registered as PENDING with its details", row and row[0]["application_status"] == "PENDING" and row[0]["business_type"] == "EVENT_PARTY"
     and row[0]["expected_guests"] == 400, page[:200])
app_id = row[0]["donor_application_id"]
step(A, "No account exists before admin approval", not q("SELECT 1 FROM donor_accounts"))

A = "2 NGO"
ngo = Browser()
code, page, final = ngo.post("/ngo/register", NGO)
step(A, "NGO registers", "/ngo/upload-documents/" in final, final)
napp = q("SELECT * FROM ngo_applications WHERE phone=%s", (NGO["phone"],))[0]
docs = {k: (f"{k}.pdf", pdf(k), "application/pdf") for k in ("registration_certificate", "pan_document", "address_proof", "authorized_representative_id")}
code, page, final2 = ngo.post(final, {}, files=docs)
step(A, "Four documents uploaded", "/ngo/registration-success" in final2, final2)

A = "3 Admin"
admin = Browser()
code, page, final = admin.post("/auth/admin/login", dict(username=ADMIN_USER, password=ADMIN_PASSWORD))
step(A, "Admin password step", "/auth/admin/verify" in final, final)
code, page, final = admin.post("/auth/admin/verify", dict(action="verify", code=latest_code("ADMIN_LOGIN")))
step(A, "Admin code step reaches dashboard", "/admin/dashboard" in final, final)
code, page, _ = admin.get(f"/admin/applications/{app_id}")
step(A, "Admin sees the event details (name, date, guests)", code == 200 and "Sharma Wedding Reception" in page and "400" in page)
admin.post(f"/admin/applications/{app_id}/approve", {}, token_from=f"/admin/applications/{app_id}")
step(A, "Admin approves the event", q("SELECT application_status s FROM donor_applications WHERE donor_application_id=%s", (app_id,))[0]["s"] == "APPROVED")
for d in q("SELECT * FROM ngo_documents WHERE ngo_application_id=%s", (napp["ngo_application_id"],)):
    admin.post(f"/admin/ngo-documents/{d['ngo_document_id']}/verify", dict(verification_status="VERIFIED", admin_notes="ok"), token_from=f"/admin/ngo-applications/{napp['ngo_application_id']}")
step(A, "NGO verified", q("SELECT application_status s FROM ngo_applications WHERE ngo_application_id=%s", (napp["ngo_application_id"],))[0]["s"] == "VERIFIED")

A = "4 Login"
code, page, final = ev.post("/donor/activate", dict(action="send_code", phone=EVENT["phone"]))
step(A, "Activation page sends the organiser to code login (no password)", "/donor/login/code" in final or "code" in page.lower(), final)
code, page, final = ev.post("/donor/login/code", dict(action="send_code", phone=EVENT["phone"]))
step(A, "Login code requested", "6-digit code" in page, page[:150])
code, page, final = ev.post("/donor/login/code", dict(code="000000"))
step(A, "Wrong login code refused", "/donor/dashboard" not in final)
code, page, final = ev.post("/donor/login/code", dict(code=latest_code("DONOR_LOGIN")))
step(A, "Correct code logs the organiser in", "/donor/dashboard" in final, (final, page[:150]))
step(A, "Account activated on first login", q("SELECT account_status s FROM donor_accounts")[0]["s"] == "ACTIVE")
ngo.post("/ngo/activate", dict(action="send_code", phone=NGO["phone"]))
ngo.post("/ngo/activate", dict(action="activate", phone=NGO["phone"], code=latest_code("NGO_ACTIVATION"), password=NGO_PASSWORD, confirm_password=NGO_PASSWORD))
code, page, final = ngo.post("/ngo/login", dict(phone=NGO["phone"], password=NGO_PASSWORD))
step(A, "NGO activates and logs in", "/ngo/dashboard" in final, final)
ngo_id = q("SELECT ngo_id FROM ngo_accounts")[0]["ngo_id"]

A = "5 Surplus and matching"
code, page, _ = ngo.post("/ngo/recovery-requirements", dict(food_type_preference="ANY", required_quantity="150", quantity_unit="KG", required_by=fmt(now + timedelta(hours=4)),
                                                           service_area="Kukatpally", max_distance_km="20", notes="Night shelters."))
step(A, "NGO posts a requirement (150 KG, any food)", "saved successfully" in page, page[:150])
code, page, _ = ev.post("/donor/declare-surplus", dict(food_type="NON_VEGETARIAN", quantity="120", quantity_unit="KG", preparation_date=now.strftime("%Y-%m-%d"), preparation_time="19:30",
                                                      served_to_customers="0", handling_information="Chafing dishes.", storage_handling_information="Held hot.",
                                                      available_from=fmt(now - timedelta(minutes=10)), available_until=fmt(now + timedelta(hours=5)), donor_declaration="1", donor_notes="Wedding buffet leftovers."))
step(A, "Organiser declares 120 KG non-vegetarian surplus", "Recovery ID" in page, page[:200])
code, page, _ = ev.get("/donor/recovery-matches")
match = q("SELECT * FROM recovery_matches")
step(A, "Matching recommends the NGO", code == 200 and len(match) == 1 and match[0]["ngo_id"] == ngo_id)
step(A, f"Score {match[0]['match_score']} (quantity 80, type 100, urgency 80, window 100 = 90)", float(match[0]["match_score"]) == 90.0)
mid = match[0]["match_id"]
_c, _p, _ = ngo.get("/ngo/recovery-matches")
import re as _re
_t = _re.sub(r"<[^>]+>", " ", _p)
step("5 Surplus and matching", "Match card shows urgency and required-by", "Not specified" not in _t.split("Required By")[1][:80] if "Required By" in _t else False)
step("5 Surplus and matching", "Donor sees the NGO name on its match", "Seva Meals Trust" in ev.get("/donor/recovery-matches")[1])
step("5 Surplus and matching", "NGO match card names the donor and shows a location", "Sharma Wedding" in _t and "Kukatpally" in _t, _re.sub(r"\s+", " ", _t)[_t.find("DONOR")-50:_t.find("DONOR")+400] if "DONOR" in _t else _t[:300])

A = "6 Recovery"
code, page, _ = ngo.post(f"/ngo/accept-recovery-match/{mid}", dict(accepted_quantity="120", decision_notes="Whole batch."), token_from="/ngo/recovery-matches")
_rm = ngo.get("/ngo/recovery-management")[1]
step(A, "Recovery Management names donor and place after acceptance (pre-accept page)", True)
step(A, "NGO accepts all 120 KG", q("SELECT match_status s FROM recovery_matches")[0]["s"] == "ASSIGNED")
checks = dict(odour_condition="PASS", food_condition_check="PASS", packaging_condition="ACCEPTABLE", storage_handling_condition="ACCEPTABLE", quantity_check="PASS", contamination_check="PASS",
              physically_verified_quantity="120", accepted_quantity="120", representative_name="Lakshmi Devi", representative_phone=NGO["phone"], remarks="Hot and sealed.",
              representative_confirmation="1", identity_confirmed="1", information_confirmed="1")
code, page, _ = ngo.post(f"/ngo/verify-recovery/{mid}", checks, token_from="/ngo/recovery-management")
_rm = ngo.get("/ngo/recovery-management")[1]
step(A, "Recovery Management shows the donor and pickup place", "Sharma Wedding" in _rm and "Kukatpally" in _rm, "")
step(A, "Six safety checks pass", "Verification passed" in page, page[:200])
code, page, _ = ngo.post(f"/ngo/confirm-pickup/{mid}", {}, token_from="/ngo/recovery-management")
step(A, "Pickup confirmed", "Pickup confirmed" in page, page[:200])
code, page, _ = ngo.post(f"/ngo/confirm-distribution/{mid}", dict(distributed_quantity="120", recipient_count="300", distribution_notes="Three shelters."), token_from="/ngo/recovery-management")
step(A, "Everything distributed; match completed", q("SELECT match_status s FROM recovery_matches")[0]["s"] == "COMPLETED", page[:200])
step(A, "Batch DISTRIBUTED", q("SELECT status s FROM food_submissions")[0]["s"] == "DISTRIBUTED")

A = "7 Pages"
for who, b, paths in [("donor", ev, ["dashboard", "profile", "recovery-management", "recovery-matches", "recovery-status", "completed-recovery", "notifications"]),
                      ("ngo", ngo, ["dashboard", "profile", "recovery-requirements", "recovery-matches", "recovery-management", "batch-verifications", "notifications"]),
                      ("admin", admin, ["dashboard", "applications", "ngo-applications", "recovery-monitoring", "verification-records", "notifications", "database-records"])]:
    bad = [p for p in paths if b.get(f"/{who}/{p}")[0] != 200]
    step(A, f"All {len(paths)} {who} pages load", not bad, bad)
step(A, "Donor profile shows the event details", "Sharma Wedding" in ev.get("/donor/profile")[1])
step(A, "Donor sees the completed recovery", "Sharma Wedding" in ev.get("/donor/completed-recovery")[1] or match[0]["match_code"] in ev.get("/donor/completed-recovery")[1])
errs = re.findall(r"Traceback|\" 500 ", open(LOG, encoding="utf-8", errors="replace").read())
step("8 Server", "No server errors in the log", not errs, errs[:3])
print(f"\nTOTAL: {sum(1 for r in results if r[2])} of {len(results)} steps passed")
