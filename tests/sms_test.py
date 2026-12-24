import io, json, os, urllib.error, urllib.request
os.environ["OTP_DELIVERY"] = "fast2sms"; os.environ["FAST2SMS_API_KEY"] = "test-key-123"
from app import create_app
import app.otp as otp

app = create_app()
results = []
def check(desc, ok, detail=""):
    results.append(ok); print(("PASS " if ok else "FAIL ") + desc + ("" if ok else f" -> {detail}"))

class Cursor:
    def __init__(self): self.sql = []
    def execute(self, sql, args=()): self.sql.append(" ".join(sql.split())[:40])
    def fetchone(self): return None

class Resp(io.BytesIO):
    def __enter__(self): return self
    def __exit__(self, *a): return False

sent = {}
def fake_ok(req, timeout):
    sent.update(url=req.full_url, headers=dict(req.header_items()), body=json.loads(req.data), timeout=timeout, method=req.get_method())
    return Resp(json.dumps({"return": True, "request_id": "abc", "message": ["SMS sent successfully."]}).encode())

with app.app_context():
    urllib.request.urlopen = fake_ok
    cur = Cursor()
    otp.issue_code(cur, "DONOR_ACTIVATION", 7, "+91 98765 43210")
    check("Sends a POST to the Fast2SMS endpoint", sent["url"] == "https://www.fast2sms.com/dev/bulkV2" and sent["method"] == "POST")
    check("Sends the API key in the authorization header", sent["headers"].get("Authorization") == "test-key-123", sent["headers"])
    check("Uses the OTP route with a 6-digit code", sent["body"]["route"] == "otp" and len(sent["body"]["variables_values"]) == 6 and sent["body"]["variables_values"].isdigit())
    check("Sends the 10-digit number", sent["body"]["numbers"] == "9876543210", sent["body"]["numbers"])
    check("Has a timeout", sent["timeout"] == 10)
    check("Saves the code after a successful send", any("INSERT INTO otp_challenges" in s for s in cur.sql), cur.sql)

    def run_failure(fake, label):
        urllib.request.urlopen = fake
        cur = Cursor()
        try:
            otp.issue_code(cur, "DONOR_ACTIVATION", 7, "9876543210")
            check(label, False, "no error raised")
        except otp.OtpError as e:
            saved = any("INSERT" in s or "UPDATE" in s for s in cur.sql)
            check(label, str(e) == otp.SEND_FAILED_MESSAGE and not saved, (str(e), cur.sql))

    def wrong_key(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b'{"return":false,"message":"Invalid Authentication"}'))
    def refused(req, timeout):
        return Resp(json.dumps({"return": False, "message": "Insufficient balance"}).encode())
    def offline(req, timeout):
        raise urllib.error.URLError("timed out")
    run_failure(wrong_key, "Wrong API key: user sees a clear message and nothing is saved")
    run_failure(refused, "Fast2SMS refuses (e.g. no balance): clear message, nothing saved")
    run_failure(offline, "Network down or timeout: clear message, nothing saved")

for env, expect in [({"OTP_DELIVERY": "fast2sms", "FAST2SMS_API_KEY": ""}, "FAST2SMS_API_KEY"), ({"OTP_DELIVERY": "sms"}, "must be")]:
    os.environ.update(env)
    try:
        create_app(); check(f"Startup refuses bad setting {env}", False, "started")
    except RuntimeError as e:
        check(f"Startup refuses bad setting {env}", expect in str(e), e)
print("TOTAL", sum(results), "of", len(results))
