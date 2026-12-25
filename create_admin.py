"""Create an administrator account.   Usage:  python create_admin.py"""
import getpass
import os
import uuid

import MySQLdb
from dotenv import load_dotenv
from werkzeug.security import generate_password_hash

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

username = input("Admin username: ").strip()
full_name = input("Full name: ").strip()
email = input("E-mail: ").strip()
phone = input("Mobile number (10 digits): ").strip()
password = getpass.getpass("Password (min 8 characters): ")
if len(username) < 3 or len(password) < 8:
    raise SystemExit("Username needs 3+ characters and the password 8+.")
two_step = input("Ask for an SMS/console code at login too? (y/N): ").strip().lower() == "y"

db = MySQLdb.connect(
    host=os.getenv("MYSQL_HOST", "localhost"), user=os.getenv("MYSQL_USER", "root"),
    passwd=os.getenv("MYSQL_PASSWORD", ""), db=os.getenv("MYSQL_DB", "resqmeal_db"),
    port=int(os.getenv("MYSQL_PORT", "3306")), autocommit=True,
)
cur = db.cursor()
cur.execute(
    """INSERT INTO admin_accounts (admin_code, username, password_hash, full_name, email, phone, status, two_factor_enabled)
       VALUES (%s, %s, %s, %s, %s, %s, 'ACTIVE', %s)""",
    ("ADM-" + uuid.uuid4().hex[:12].upper(), username, generate_password_hash(password), full_name, email, phone, 1 if two_step else 0),
)
print("Admin created. Log in at /auth/admin/login")
