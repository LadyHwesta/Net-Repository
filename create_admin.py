"""
Create or reset a Net Repository admin account.

Usage:
    python3 create_admin.py --username KD9XYZ

Prompts for a password (not echoed). If the username already exists, updates
its password instead of erroring — this doubles as the password-reset tool.
"""

import argparse
import getpass
import sys

from dotenv import load_dotenv

load_dotenv()

from database import SessionLocal, init_db
from main import hash_password
from models import AdminUser


def create_or_update_admin(username: str, password: str) -> str:
    init_db()
    db = SessionLocal()
    try:
        user = db.query(AdminUser).filter_by(username=username).first()
        if user:
            user.password_hash = hash_password(password)
            db.commit()
            return f"Password updated for existing admin '{username}'."
        user = AdminUser(username=username, password_hash=hash_password(password), is_active=True)
        db.add(user)
        db.commit()
        return f"Admin account '{username}' created."
    finally:
        db.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--username", required=True)
    parser.add_argument(
        "--password",
        help="Set the password non-interactively. Prefer the interactive prompt "
             "(omit this flag) — a flag value can leak via shell history or the "
             "process list.",
    )
    args = parser.parse_args()

    if args.password:
        password = args.password
    else:
        password = getpass.getpass("New password: ")
        confirm = getpass.getpass("Confirm password: ")
        if password != confirm:
            print("Passwords do not match.", file=sys.stderr)
            sys.exit(1)

    if not password:
        print("Password cannot be empty.", file=sys.stderr)
        sys.exit(1)

    print(create_or_update_admin(args.username, password))
