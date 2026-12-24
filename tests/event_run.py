import os, subprocess, sys, time, urllib.request
ROOT, SCR = sys.argv[1], sys.argv[2]
TEST_DB = "resqmeal_event_tmp"
from dotenv import load_dotenv
load_dotenv(os.path.join(ROOT, ".env"))
import MySQLdb
def conn(db=None):
    kw = dict(host=os.getenv("MYSQL_HOST", "localhost"), user=os.getenv("MYSQL_USER", "root"), passwd=os.getenv("MYSQL_PASSWORD", ""), autocommit=True)
    if db: kw["db"] = db
    return MySQLdb.connect(**kw)
real = os.getenv("MYSQL_DB", "resqmeal_db"); assert real != TEST_DB
c = conn().cursor(); c.execute(f"SHOW DATABASES LIKE '{TEST_DB}'")
if c.fetchone(): raise SystemExit("temp db exists")
s = conn(real).cursor(); s.execute("SHOW FULL TABLES WHERE Table_type='BASE TABLE'")
tabs = [r[0] for r in s.fetchall()]
c.execute(f"CREATE DATABASE `{TEST_DB}`"); c.execute(f"USE `{TEST_DB}`"); c.execute("SET FOREIGN_KEY_CHECKS=0")
for t in tabs:
    s.execute(f"SHOW CREATE TABLE `{t}`"); c.execute(s.fetchone()[1])
log = os.path.join(SCR, "event_server.log")
env = dict(os.environ, MYSQL_DB=TEST_DB, OTP_DELIVERY="console", FLASK_DEBUG="0", PYTHONUNBUFFERED="1", PYTHONPATH=ROOT)
srv = subprocess.Popen([sys.executable, "-m", "flask", "--app", "run", "run", "--port", "5055", "--no-debugger", "--no-reload"], cwd=ROOT, env=env,
                       stdout=open(log, "w"), stderr=subprocess.STDOUT)
try:
    for _ in range(40):
        try: urllib.request.urlopen("http://127.0.0.1:5055/", timeout=2); break
        except Exception: time.sleep(0.5)
    r = subprocess.run([sys.executable, os.path.join(SCR, "event_journey_body.py"), "x", log], cwd=ROOT, env=env, capture_output=True, text=True)
    print(r.stdout); print(r.stderr[-1500:])
finally:
    srv.terminate()
    time.sleep(1)
    conn().cursor().execute(f"DROP DATABASE IF EXISTS `{TEST_DB}`")
    ck = conn().cursor(); ck.execute(f"SHOW DATABASES LIKE '{TEST_DB}'"); print("temp db removed:", ck.fetchone() is None)
