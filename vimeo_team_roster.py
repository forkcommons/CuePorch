import csv, io, time
from browser_account_security import EMAIL

ROLE_MAP = {
    "viewer": "viewer",
    "contributor": "contributor",
    "contributor plus": "contributor_plus",
    "contributor+": "contributor_plus",
    "admin": "admin",
    "administrator": "admin",
    "workspace administrator": "admin",
}
STATUS_MAP = {"accepted": "accepted", "pending": "pending", "pending invitation": "pending"}
MAX_BYTES = 2 * 1024 * 1024
MAX_ROWS = 10000
HEADER_ALIASES = {
    "email": ("email", "email address"),
    "name": ("name",),
    "role": ("workspace role",),
    "status": ("status",),
    "workspace": ("workspace name", "workspace"),
    "org_role": ("organization role",),
    "sso_status": ("sso status", "sso"),
}

def _norm(s):
    return (s or "").strip().casefold()

def preview(csv_text, workspace, members, invitations):
    if not isinstance(csv_text, str) or not isinstance(workspace, str):
        raise ValueError("Choose a CSV file and a workspace name.")
    if csv_text.startswith("\ufeff"):
        csv_text = csv_text[1:]
    if len(csv_text.encode("utf-8")) > MAX_BYTES:
        raise ValueError("CSV exceeds size limit")

    try:
        reader = csv.reader(io.StringIO(csv_text, newline=""), strict=True)
        header = next(reader)
    except StopIteration:
        raise ValueError("Empty CSV")
    except csv.Error as e:
        raise ValueError(f"CSV error: {e}")

    headers = [_norm(h) for h in header]
    if any(not h for h in headers):
        raise ValueError("Blank header")
    if len(set(headers)) != len(headers):
        raise ValueError("Duplicate header")

    idx = {}
    for field, aliases in HEADER_ALIASES.items():
        found = [i for i, n in enumerate(headers) if n in aliases]
        if len(found) > 1:
            raise ValueError(f"Conflicting headers for {field}")
        idx[field] = found[0] if found else None

    if idx["email"] is None:
        raise ValueError("Missing email column")
    if idx["role"] is None:
        raise ValueError("Missing workspace role column")
    if idx["status"] is None:
        raise ValueError("Missing status column")
    is_org = idx["org_role"] is not None or idx["workspace"] is not None
    if is_org and idx["workspace"] is None:
        raise ValueError("Organization export missing workspace name column")
    if not is_org and workspace:
        raise ValueError("workspace not allowed for standalone file")

    raw_rows = []
    try:
        for lineno, row in enumerate(reader, start=2):
            if not row:
                continue
            if len(row) != len(headers):
                raise ValueError(f"Row {lineno}: malformed record")
            raw_rows.append((lineno, row))
            if len(raw_rows) > MAX_ROWS:
                raise ValueError("Too many rows")
    except csv.Error as e:
        raise ValueError(f"CSV error: {e}")

    if is_org:
        ws_i = idx["workspace"]
        ws_names = []
        seen = set()
        for _, row in raw_rows:
            w = row[ws_i].strip()
            if not w:
                continue
            if w not in seen:
                seen.add(w)
                ws_names.append(w)
        if not ws_names:
            raise ValueError("No workspaces found")
        if not workspace:
            return {"workspaces": ws_names, "workspace": "", "rows": []}
        if workspace not in seen:
            raise ValueError("workspace does not match export")
        raw_rows = [(l, r) for l, r in raw_rows if r[ws_i].strip() == workspace]
        chosen = workspace
    else:
        ws_names = []
        chosen = ""

    by_email = {}
    for lineno, row in raw_rows:
        email = row[idx["email"]].strip()
        if len(email) > 254 or not EMAIL.fullmatch(email) or any(ord(c) < 32 for c in email):
            raise ValueError(f"Row {lineno}: invalid email")
        key = email.casefold()
        name = row[idx["name"]].strip() if idx["name"] is not None else ""
        role = ROLE_MAP.get(_norm(row[idx["role"]]))
        st = STATUS_MAP.get(_norm(row[idx["status"]]))
        sso = _norm(row[idx["sso_status"]]) if idx["sso_status"] is not None else ""
        rec = by_email.get(key)
        if rec is None:
            rec = {"email": email, "name": "", "roles": set(), "statuses": set(), "bad": False, "identity_setup": False}
            by_email[key] = rec
        if name and not rec["name"]:
            rec["name"] = name
        if role is None:
            rec["bad"] = True
        else:
            rec["roles"].add(role)
        if st is None:
            rec["bad"] = True
        else:
            rec["statuses"].add(st)
        if sso not in ("", "no", "false", "off", "disabled", "not enabled"):
            rec["identity_setup"] = True

    members_idx = {}
    for m in members:
        e = m.get("email", "")
        if isinstance(e, str):
            members_idx[e.strip().casefold()] = m
    invites_idx = {}
    for inv in invitations:
        e = inv.get("email", "")
        if isinstance(e, str):
            invites_idx[e.strip().casefold()] = inv

    now = time.time()
    out_rows = []
    for key, rec in by_email.items():
        email, name = rec["email"], rec["name"]
        roles, statuses = rec["roles"], rec["statuses"]
        if rec["identity_setup"]:
            out_rows.append({"email": email, "name": name, "role": "", "status": "identity_setup"})
            continue
        if len(roles) > 1 or len(statuses) > 1:
            out_rows.append({"email": email, "name": name, "role": "", "status": "source_conflict"})
            continue
        if rec["bad"] or len(roles) != 1 or len(statuses) != 1:
            out_rows.append({"email": email, "name": name, "role": "", "status": "unsupported"})
            continue
        role = next(iter(roles))
        member = members_idx.get(key)
        if member is not None:
            if member.get("removed") is not None:
                out_rows.append({"email": email, "name": name, "role": role, "status": "removed"})
            else:
                st = "matched" if member.get("effective_role") == role else "role_difference"
                out_rows.append({"email": email, "name": name, "role": role, "status": st})
            continue
        inv = invites_idx.get(key)
        if inv is not None:
            exp = inv.get("expires")
            if exp is not None and exp < now:
                st = "expired"
            elif inv.get("role") == role:
                st = "pending"
            else:
                st = "role_difference"
            out_rows.append({"email": email, "name": name, "role": role, "status": st})
            continue
        out_rows.append({"email": email, "name": name, "role": role, "status": "invite"})

    return {"workspaces": ws_names, "workspace": chosen, "rows": out_rows}
