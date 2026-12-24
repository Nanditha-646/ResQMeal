"""Full ResQMeal journey on the running app, through real HTTP requests and real forms."""
import http.cookiejar
import html
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta

import MySQLdb
import MySQLdb.cursors
from dotenv import dotenv_values
from werkzeug.security import generate_password_hash

BASE = "http://127.0.0.1:5055"
LOG = sys.argv[2]
results = []


def step(area, desc, ok, detail=""):
    results.append((area, desc, bool(ok)))
    print(f"{'PASS' if ok else 'FAIL'} [{area}] {desc}" + ("" if ok else f"  -> {str(detail)[:300]}"), flush=True)
    return ok


e = dict(dotenv_values(".env")); e["MYSQL_DB"] = "resqmeal_event_tmp"
db = MySQLdb.connect(host=e.get("MYSQL_HOST", "localhost"), user=e.get("MYSQL_USER", "root"), passwd=e.get("MYSQL_PASSWORD", ""),
                     db=e.get("MYSQL_DB", "resqmeal_db"), port=int(e.get("MYSQL_PORT", "3306")),
                     cursorclass=MySQLdb.cursors.DictCursor, autocommit=True)
cur = db.cursor()


def q(sql, args=()):
    cur.execute(sql, args)
    return cur.fetchall()


class Browser:
    def __init__(self):
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

    def open(self, req):
        try:
            r = self.opener.open(req, timeout=30)
            return r.status, html.unescape(r.read().decode("utf-8", "replace")), r.geturl().replace(BASE, "")
        except urllib.error.HTTPError as err:
            return err.code, html.unescape(err.read().decode("utf-8", "replace")), req.full_url.replace(BASE, "")

    def get(self, path):
        return self.open(urllib.request.Request(BASE + path))

    def token(self, path):
        page = self.get(path)[1]
        m = re.search(r'name="csrf_token" value="([^"]+)"', page)
        return m.group(1) if m else ""

    def post(self, path, data, token_from=None, files=None):
        data = dict(data)
        data["csrf_token"] = self.token(token_from or path)
        if not files:
            return self.open(urllib.request.Request(BASE + path, data=urllib.parse.urlencode(data).encode()))
        boundary = uuid.uuid4().hex
        body = b""
        for k, v in data.items():
            body += f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
        for k, (name, content, mime) in files.items():
            body += f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"; filename="{name}"\r\nContent-Type: {mime}\r\n\r\n'.encode() + content + b"\r\n"
        body += f"--{boundary}--\r\n".encode()
        req = urllib.request.Request(BASE + path, data=body, headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        return self.open(req)


def latest_code(purpose):
    """Read the newest console-delivered code for a purpose from the server log."""
    for _ in range(20):
        text = open(LOG, encoding="utf-8", errors="replace").read()
        found = re.findall(rf"\[OTP\] {purpose} code for mobile ending \d+: (\d{{6}})", text)
        if found:
            return found[-1]
        time.sleep(0.5)
    return None


def pdf(title):
    body = f"BT /F1 18 Tf 50 750 Td ({title}) Tj ET".encode()
    return (b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
            b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Contents 4 0 R/Resources<</Font<</F1 5 0 R>>>>>>endobj\n"
            + f"4 0 obj<</Length {len(body)}>>stream\n".encode() + body + b"\nendstream endobj\n"
            b"5 0 obj<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>endobj\ntrailer<</Root 1 0 R>>\n%%EOF\n")


now = datetime.now()
fmt = lambda d: d.strftime("%Y-%m-%dT%H:%M")
