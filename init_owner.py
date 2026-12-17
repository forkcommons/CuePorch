"""Bootstrap the first active workspace Owner from the command line."""

import argparse
from contextlib import ExitStack, closing
import json
import os
from pathlib import Path
import secrets
import sqlite3
import sys
import time
import uuid

from werkzeug.security import generate_password_hash

from browser_account_security import email_key, password
import desktop_workspaces
from institution import create_app


def _stop_app(stack, app):
    for name, stop in app.extensions.items():
        if name.startswith("stop_") and callable(stop):
            stack.callback(stop)


def bootstrap_owner(collection, database, institution, email, name, secret, *, operator=None):
    """Create the first active Owner in an institution workspace database."""
    clean_email = email_key(email)
    if not clean_email:
        raise ValueError("Enter a valid email address.")
    clean_name = (name or "").strip()
    if not 1 <= len(clean_name) <= 120:
        raise ValueError("Enter a display name between 1 and 120 characters.")
    clean_password = password({"password": secret}, new=True)
    if not clean_password:
        raise ValueError("Password must be at least 12 characters and under 256 characters.")

    collection = Path(collection)
    database = Path(database)
    (collection / "objects").mkdir(parents=True, exist_ok=True)
    manifest = collection / "manifest.json"
    if not manifest.is_file():
        manifest.write_text(
            json.dumps({"institution": institution, "schema": 1, "works": []}),
            encoding="utf-8",
        )
    database.parent.mkdir(parents=True, exist_ok=True)
    home = collection.resolve().parent
    desktop_workspaces.workspace_identity(home, create=True)

    op_key = operator or os.environ.get("CUEPORCH_OPERATOR_KEY") or secrets.token_urlsafe(32)
    app = create_app(collection, database, op_key, institution, server=False)
    with ExitStack() as stack:
        _stop_app(stack, app)
        with closing(sqlite3.connect(database, timeout=30)) as con:
            con.execute("PRAGMA busy_timeout=30000")
            con.execute("PRAGMA foreign_keys=ON")
            with con:
                existing = con.execute(
                    "SELECT id FROM team_member WHERE role='owner' AND removed IS NULL"
                ).fetchone()
                if existing:
                    raise RuntimeError("An active workspace Owner already exists.")
                uid = str(uuid.uuid4())
                now = time.time()
                encoded = generate_password_hash(clean_password)
                con.execute(
                    "INSERT INTO team_member VALUES(?,?,?,?,?,?,NULL)",
                    (uid, clean_email, clean_name, "owner", encoded, now),
                )
                con.execute(
                    "INSERT INTO team_membership_event(actor,action,subject,detail,at) VALUES(?,?,?,?,?)",
                    ("cli:init_owner", "owner_initialized", uid, clean_email, now),
                )
    return {"ok": True, "owner_id": uid, "email": clean_email, "name": clean_name}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("collection", type=Path)
    parser.add_argument("database", type=Path)
    parser.add_argument("institution")
    parser.add_argument("--email", required=True)
    parser.add_argument("--name", required=True)
    parser.add_argument("--password", default=None)
    parser.add_argument("--password-env", default="CUEPORCH_OWNER_PASSWORD")
    args = parser.parse_args(argv)

    secret = args.password if args.password is not None else os.environ.get(args.password_env, "")
    try:
        result = bootstrap_owner(
            args.collection, args.database, args.institution, args.email, args.name, secret
        )
    except (ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
