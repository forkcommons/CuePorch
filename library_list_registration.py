import json
import hmac
import re
import time
from collections.abc import Callable
from datetime import datetime, timezone
from dataclasses import dataclass
from types import ModuleType
from uuid import uuid4

from flask import abort
from itsdangerous import BadSignature, URLSafeTimedSerializer

import campaign_monitor_crm
import constant_contact_crm
import event_contact_delivery
import hubspot_crm
import keap_crm
import library_salesforce_video_engagement as video_reports
import marketo_crm
import salesforce_crm
import salesforce_outbound
import salesforce_registration_fields


@dataclass(frozen=True)
class Provider:
    key: str
    label: str
    table: str
    adapter: ModuleType
    list_id: Callable[[object], bool]
    email_limit: int
    name_limit: int

    @property
    def plan(self) -> str:
        return self.table + "_plan"

    @property
    def delivery(self) -> str:
        return self.table + "_delivery"


CONSTANT_CONTACT = Provider(
    "constant-contact",
    "Constant Contact",
    "library_constant_contact_form",
    constant_contact_crm,
    constant_contact_crm.list_id,
    80,
    50,
)
CAMPAIGN_MONITOR = Provider(
    "campaign-monitor",
    "Campaign Monitor",
    "library_campaign_monitor_form",
    campaign_monitor_crm,
    campaign_monitor_crm.identifier,
    254,
    80,
)
KEAP = Provider("keap", "Keap", "library_keap_form", keap_crm, keap_crm._valid_id, 75, 40)
SALESFORCE = Provider(
    "salesforce",
    "Salesforce",
    "library_salesforce_form",
    salesforce_crm,
    salesforce_crm.campaign_id,
    254,
    80,
)
HUBSPOT = Provider("hubspot", "HubSpot", "library_hubspot_form", hubspot_crm,
                   hubspot_crm.segment_id, 254, 80)
def marketo_program_id(value):
    if type(value) is int:
        return 0 < value <= 9_999_999_999
    return isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,9}", value) is not None


MARKETO = Provider("marketo", "Marketo", "library_marketo_form", marketo_crm,
                   marketo_program_id, 254, 80)
PROVIDERS = (CONSTANT_CONTACT, CAMPAIGN_MONITOR, KEAP, SALESFORCE, HUBSPOT, MARKETO)


class MarketoFormConnection:
    def __init__(self, client, signing_key):
        self.client = client
        self.configured = client is not None
        self._revision = client.revision(signing_key) if client is not None else None

    def connection(self, _con):
        return {"revision": self._revision} if self.configured else None

    def revision(self):
        if not self.configured:
            abort(503, "Configure Marketo in Integrations.")
        return self._revision

    def authorize(self, _con, revision):
        if revision != self._revision or not self.configured:
            abort(409, "The Marketo credentials changed. Choose a destination again.")


def available_connection(connection, provider):
    return hubspot_crm.outbound_available(connection) if provider is HUBSPOT else connection.configured


def names_required(provider):
    return provider in (CONSTANT_CONTACT, CAMPAIGN_MONITOR, KEAP)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS {plan} (
    kind TEXT NOT NULL,
    subject TEXT NOT NULL,
    generation TEXT NOT NULL,
    provider_revision TEXT NOT NULL,
    form_revision TEXT NOT NULL,
    list_id TEXT NOT NULL,
    list_name TEXT NOT NULL,
    {plan_extra}
    PRIMARY KEY (kind, subject)
);

CREATE TABLE IF NOT EXISTS {delivery} (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    subject TEXT NOT NULL,
    generation TEXT NOT NULL,
    recipient_key TEXT NOT NULL,
    email TEXT,
    first_name TEXT,
    last_name TEXT,
    due INTEGER,
    state TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    write_started INTEGER NOT NULL DEFAULT 0,
    activity_id TEXT,
    poll_deadline INTEGER,
    {delivery_extra}
    UNIQUE (generation, recipient_key)
);

CREATE INDEX IF NOT EXISTS {prefix}_due
ON {delivery} (state, due);
"""

SCHEMA = "".join(
    _SCHEMA.format(
        plan=provider.plan,
        delivery=provider.delivery,
        prefix=provider.table,
        plan_extra=(
            "company TEXT NOT NULL," if provider is SALESFORCE else
            "subscription TEXT NOT NULL, subscription_name TEXT NOT NULL, business_unit INTEGER NOT NULL,"
            if provider is HUBSPOT else ""
        ),
        delivery_extra=(
            "registered INTEGER NOT NULL," if provider is SALESFORCE else ""
        ),
    )
    for provider in PROVIDERS
)


SCHEMA += """
CREATE TABLE IF NOT EXISTS library_salesforce_registration_field_plan (
    generation TEXT PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS library_salesforce_registration_field_payload (
    delivery TEXT PRIMARY KEY,
    fields TEXT NOT NULL
);
"""

def related_fields_enabled(con, generation):
    row = con.execute(
        "SELECT 1 FROM library_salesforce_registration_field_plan WHERE generation = ?",
        (generation,),
    ).fetchone()
    return row is not None


def get(con, kind, subject, provider=CONSTANT_CONTACT):
    return con.execute(
        f"SELECT * FROM {provider.plan} WHERE kind=? AND subject=?",
        (kind, subject),
    ).fetchone()


def next_job(con, now, provider=CONSTANT_CONTACT):
    row = con.execute(
        f"""
        SELECT d.*, a.status AS action_status
        FROM {provider.delivery} AS d
        JOIN action AS a ON a.id = d.id
        WHERE d.state IN ('queued', 'submitted')
          AND d.due <= ?
          AND a.status IN ('eligible', 'rejected')
        ORDER BY d.due, d.id
        LIMIT 1
        """,
        (now,),
    ).fetchone()
    return dict(row) if row is not None else None


def scope(con, job, connection, validate, stop, provider=CONSTANT_CONTACT):
    if stop.is_set():
        abort(423)
    row = con.execute(
        f"""
        SELECT d.*, a.status AS action_status
        FROM {provider.delivery} AS d
        JOIN action AS a ON a.id = d.id
        WHERE d.id = ?
        """,
        (job["id"],),
    ).fetchone()
    if row is None or row["state"] not in ("queued", "submitted"):
        abort(409)
    if row["action_status"] == "waiting":
        abort(423)
    if row["action_status"] != "eligible":
        abort(409)

    plan = get(con, row["kind"], row["subject"], provider)
    if plan is None or row["generation"] != plan["generation"]:
        abort(409)
    form = validate(con, row["kind"], row["subject"])
    if form is None:
        abort(404)
    if form["revision"] != plan["form_revision"]:
        abort(409)
    connection.authorize(con, plan["provider_revision"])
    result = dict(row)
    if provider is SALESFORCE:
        result["source_title"] = form["salesforce_title"]
    return result, plan


def save(con, kind, subject, provider_revision, form_revision, destination, provider=CONSTANT_CONTACT):
    row = get(con, kind, subject, provider)
    list_id, list_name = destination["id"], destination["name"]
    if (row
            and (provider != SALESFORCE or row["company"] == destination["company"])
            and (provider is not HUBSPOT or (row["subscription"], row["business_unit"])
                 == (destination["subscription"], destination["business_unit"]))
            and row["provider_revision"] == provider_revision
            and row["form_revision"] == form_revision
            and row["list_id"] == list_id):
        con.execute(
            f"UPDATE {provider.plan} SET list_name=? WHERE kind=? AND subject=?",
            (list_name, kind, subject),
        )
        if provider is HUBSPOT:
            con.execute(f"UPDATE {provider.plan} SET subscription_name=? WHERE kind=? AND subject=?",
                        (destination["subscription_name"], kind, subject))
        return
    stop(con, kind, subject, provider)
    if provider == SALESFORCE:
        con.execute(
            f"INSERT INTO {provider.plan} "
            "(kind, subject, generation, provider_revision, form_revision, list_id, list_name, company) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (kind, subject, uuid4().hex, provider_revision, form_revision, list_id, list_name,
             destination["company"]),
        )
    elif provider is HUBSPOT:
        con.execute(
            f"INSERT INTO {provider.plan} "
            "(kind, subject, generation, provider_revision, form_revision, list_id, list_name,"
            " subscription, subscription_name, business_unit) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (kind, subject, uuid4().hex, provider_revision, form_revision, list_id, list_name,
             destination["subscription"], destination["subscription_name"], destination["business_unit"]),
        )
    else:
        con.execute(
            f"INSERT INTO {provider.plan} "
            "(kind, subject, generation, provider_revision, form_revision, list_id, list_name) "
            "VALUES (?,?,?,?,?,?,?)",
            (kind, subject, uuid4().hex, provider_revision, form_revision, list_id, list_name),
        )


def stop(con, kind, subject, provider=CONSTANT_CONTACT):
    if provider is SALESFORCE:
        plan = get(con, kind, subject, provider=provider)
        if plan:
            video_reports.revoke(con, generation=plan["generation"])
            con.execute(
                "DELETE FROM library_salesforce_registration_field_payload "
                "WHERE delivery IN ("
                "SELECT id FROM library_salesforce_form_delivery "
                "WHERE generation=?"
                ")",
                (plan["generation"],),
            )
            con.execute(
                "DELETE FROM library_salesforce_registration_field_plan "
                "WHERE generation=?",
                (plan["generation"],),
            )
    cur = con.cursor()

    # 1) Reject matching actions
    cur.execute(
        f"""
        UPDATE action
           SET status   = 'rejected',
               decision = 'canceled'
         WHERE status IN ('waiting', 'eligible')
           AND id IN (
                SELECT id
                  FROM {provider.delivery}
                 WHERE kind    = ?
                   AND subject = ?
                   AND state IN ('queued', 'submitted')
           )
        """,
        (kind, subject),
    )

    # 2) Cancel/track-stop the pending delivery rows and clear PII
    cur.execute(
        f"""
        UPDATE {provider.delivery}
           SET state         = CASE
                                   WHEN activity_id IS NOT NULL
                                     OR write_started = 1
                                   THEN 'tracking_stopped'
                                   ELSE 'canceled'
                               END,
               email         = NULL,
               first_name    = NULL,
               last_name     = NULL,
               due           = NULL,
               poll_deadline = NULL
               {", activity_id = NULL" if provider in (HUBSPOT, MARKETO) else ""}
         WHERE kind    = ?
           AND subject = ?
           AND state IN ('queued', 'submitted')
        """,
        (kind, subject),
    )

    # 3) Remove the scoped plan row
    cur.execute(
        f"""
        DELETE FROM {provider.plan}
         WHERE kind    = ?
           AND subject = ?
        """,
        (kind, subject),
    )


def stop_all(con, kind, subject):
    for provider in PROVIDERS:
        stop(con, kind, subject, provider)


def disconnect(con, provider=CONSTANT_CONTACT):
    cur = con.cursor()
    cur.execute(
        f"""
        SELECT kind, subject
          FROM {provider.plan}
        """
    )
    for kind, subject in cur.fetchall():
        stop(con, kind, subject, provider)


def reconcile_marketo_credentials(con, connection):
    current = connection.connection(con)
    for plan in con.execute(f"SELECT kind,subject,provider_revision FROM {MARKETO.plan}").fetchall():
        if not current or plan["provider_revision"] != current["revision"]:
            stop(con, plan["kind"], plan["subject"], MARKETO)


def enqueue(con, action, plan, email, answers, now, signing_key, provider=CONSTANT_CONTACT, *, related_fields=()):
    if not isinstance(email, str):
        return None
    email_s = email.strip()
    if (not email_s or len(email_s) > provider.email_limit
            or (provider is MARKETO and (not email_s.isascii() or "," in email_s))):
        return None

    def _name(key):
        v = answers.get(key)
        if not isinstance(v, str):
            return None
        v = v.strip()
        if not v or len(v) > provider.name_limit or not v.isprintable():
            return None
        return v

    first_name = _name("first_name")
    last_name = _name("last_name")
    if names_required(provider) and (first_name is None or last_name is None):
        return None

    recipient_key = hmac.digest(
        signing_key, email_s.casefold().encode("utf-8"), "sha256"
    ).hex()
    job_id = uuid4().hex

    cur = con.cursor()
    cur.execute(
        f"INSERT OR IGNORE INTO {provider.delivery} "
        "(id, kind, subject, generation, recipient_key, email, first_name, last_name, due, state"
        f"{', registered' if provider is SALESFORCE else ''}) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?"
        f"{', ?' if provider is SALESFORCE else ''})",
        (
            job_id,
            plan["kind"],
            plan["subject"],
            plan["generation"],
            recipient_key,
            email_s,
            first_name,
            last_name,
            now,
            "queued",
        ) + ((now,) if provider is SALESFORCE else ()),
    )

    if cur.rowcount:
        if provider is SALESFORCE and related_fields:
            con.execute(
                "INSERT INTO library_salesforce_registration_field_payload (delivery, fields) VALUES (?, ?)",
                (job_id, json.dumps(related_fields)),
            )
        action(
            con,
            job_id,
            event_contact_delivery.STEP,
            {
                "provider": provider.key,
                "kind": plan["kind"],
                "subject": plan["subject"],
                "list_id": plan["list_id"],
            },
        )
        return job_id

    return None


class Consent:
    def __init__(self, connection, action, operator, provider=CONSTANT_CONTACT):
        self.connection = connection
        self.action = action
        self.provider = provider
        salt = f"CuePorch {provider.label} form consent"
        self.signing_key = hmac.digest(
            operator.encode(),
            salt.encode(),
            "sha256",
        )
        self.signer = URLSafeTimedSerializer(
            self.signing_key,
            salt=salt,
        )

    def _plan(self, con, kind, subject, form):
        if kind not in ("video", "showcase") or not isinstance(form, dict):
            return None
        if not available_connection(self.connection, self.provider):
            return None
        row = self.connection.connection(con)
        plan = get(con, kind, subject, provider=self.provider)
        if not row or not plan:
            return None
        if plan["provider_revision"] != row["revision"]:
            return None
        if plan["form_revision"] != form["revision"]:
            return None
        return plan

    def _includes_related_fields(self, con, plan):
        return (
            self.provider is SALESFORCE
            and plan is not None
            and related_fields_enabled(con, plan["generation"])
        )

    def offers_related_fields(self, con, kind, subject, form):
        plan = self._plan(con, kind, subject, form)
        return self._includes_related_fields(con, plan)

    def offer(self, con, kind, subject, form, scope):
        plan = self._plan(con, kind, subject, form)
        if not plan:
            return ""
        payload = [
            f"{self.provider.key}-form",
            kind,
            subject,
            scope,
            plan["generation"],
        ]
        if self._includes_related_fields(con, plan):
            payload.append("registration-fields")
        return self.signer.dumps(payload)

    def capture(self, con, kind, subject, form, scope, ticket):
        plan = self._plan(con, kind, subject, form)
        if not plan or not ticket:
            return None
        payload = [
            f"{self.provider.key}-form",
            kind,
            subject,
            scope,
            plan["generation"],
        ]
        if self._includes_related_fields(con, plan):
            payload.append("registration-fields")
        try:
            if self.signer.loads(ticket, max_age=1200) != payload:
                return None
        except BadSignature:
            return None

        def on_record(email, answers):
            if not email:
                return
            related_fields = (
                salesforce_registration_fields.selected(form, answers)
                if self._includes_related_fields(con, plan)
                else ()
            )
            enqueue(
                con,
                self.action,
                plan,
                email,
                answers,
                int(time.time()),
                self.signing_key,
                provider=self.provider,
                related_fields=related_fields,
            )

        return on_record


    def engagement_offer(self, con, work, form, scope):
        if not (self.provider is SALESFORCE and video_reports.first_report_at(work) is not None):
            return None
        plan = self._plan(con, "video", work["id"], form)
        if not plan or not video_reports.enabled(con, plan["generation"]):
            return None
        return self.signer.dumps(
            [
                "salesforce-video-engagement",
                work["id"],
                video_reports.video_version_key(work),
                scope,
                plan["generation"],
            ]
        )

    def engagement_capture(self, con, work, form, scope, address, registration_ticket, engagement_ticket):
        expected = self.engagement_offer(con, work, form, scope)
        if not engagement_ticket or not isinstance(address, str) or not expected:
            return None
        callback = self.capture(con, "video", work["id"], form, scope, registration_ticket)
        if not callback:
            return None
        try:
            if self.signer.loads(engagement_ticket, max_age=1200) != self.signer.loads(expected):
                return None
        except BadSignature:
            return None
        plan = self._plan(con, "video", work["id"], form)
        if not plan:
            return None
        email_key = address.strip().casefold()
        recipient = hmac.digest(self.signing_key, email_key.encode("utf-8"), "sha256").hex()
        return video_reports.consent(con, self.action, plan, work, recipient, email_key, int(time.time()))

def configure(tx, connection, validate, kind, uid, body, provider=CONSTANT_CONTACT):
    if not available_connection(connection, provider):
        abort(503, f"Configure {provider.label} delivery in Integrations.")
    revision = connection.revision()
    with tx() as con:
        list_id = body.get("list_id")
        if not provider.list_id(list_id):
            noun = {SALESFORCE: "campaign", HUBSPOT: "segment", MARKETO: "program"}.get(provider, "list")
            abort(422, f"Choose a {provider.label} {noun}.")
        form = validate(con, kind, uid)
        if not form:
            abort(409, "Save an active form.")
        if names_required(provider) and (form["first_name"] == "off" or form["last_name"] == "off"):
            abort(409, "Enable the form with first and last name fields.")
        prior = get(con, kind, uid, provider=provider)

    if provider == SALESFORCE:
        engagement = body.get("engagement")
        if "engagement" in body and type(engagement) is not bool:
            abort(422, "Engagement must be a boolean.")
        company = body.get("company", "Individual")
        if not isinstance(company, str):
            abort(422, "Company must be a nonblank printable string of at most 255 characters.")
        company = company.strip()
        if not company or len(company) > 255 or not company.isprintable():
            abort(422, "Company must be a nonblank printable string of at most 255 characters.")
        campaign = salesforce_crm.campaign(connection, revision, list_id)
        related_fields = salesforce_registration_fields.configured(form)
        salesforce_outbound.validate_installation(connection, revision, related_fields=related_fields)
        if engagement is True:
            if form.get("salesforce_first_due") is None:
                abort(409, "Set a usable duration or timestamp before enabling engagement.")
            salesforce_outbound.validate_engagement_installation(connection, revision, kind="video")
        destination = {"id": campaign["id"], "name": campaign["name"], "company": company}
    elif provider is HUBSPOT:
        subscription = body.get("subscription")
        if not hubspot_crm.segment_id(subscription):
            abort(422, "Choose a HubSpot email subscription to check opt-outs.")
        name = hubspot_crm.outbound_segment(connection, revision, list_id)
        matches = [item for item in hubspot_crm.subscriptions(connection, revision) if item["id"] == subscription]
        if len(matches) != 1:
            abort(422, "Choose an eligible HubSpot email subscription.")
        business_unit = matches[0].get("business_unit", 0)
        if type(business_unit) is not int or business_unit < 0:
            abort(502, "HubSpot returned an invalid subscription business unit.")
        destination = dict(id=list_id, name=name, subscription=subscription, business_unit=business_unit,
                           subscription_name=matches[0]["name"])
    elif provider is MARKETO:
        program = marketo_crm.program(connection.client, int(list_id))
        destination = dict(id=str(program["id"]), name=program["name"])
    else:
        destination = provider.adapter.contact_list(connection, revision, list_id)

    with tx() as con:
        connection.authorize(con, revision)
        form2 = validate(con, kind, uid)
        if (get(con, kind, uid, provider=provider) != prior or not form2 or
                form2["revision"] != form["revision"]):
            abort(409, "The form was changed concurrently. Please try again.")
        if provider == SALESFORCE and engagement is True and (
                form2.get("salesforce_version") != form.get("salesforce_version") or
                form2.get("salesforce_first_due") != form.get("salesforce_first_due")):
            abort(409, "The form was changed concurrently. Please try again.")
        save(con, kind, uid, revision, form["revision"], destination, provider=provider)
        if provider == SALESFORCE:
            generation = get(con, kind, uid, provider=provider)["generation"]
            if related_fields:
                con.execute(
                    "INSERT OR IGNORE INTO library_salesforce_registration_field_plan (generation) VALUES (?)",
                    (generation,),
                )
            if engagement is True:
                video_reports.enable(con, generation)
            elif engagement is False:
                video_reports.revoke(con, generation=generation)


def receipt(con, connection, kind, subject, form, provider=CONSTANT_CONTACT):
    plan = get(con, kind, subject, provider=provider)
    conn_row = connection.connection(con)
    available = bool(available_connection(connection, provider) and conn_row)
    enabled = bool(
        available
        and plan
        and form
        and plan["form_revision"] == form["revision"]
        and plan["provider_revision"] == conn_row["revision"]
    )
    if not enabled:
        result = {
            "available": available,
            "enabled": enabled,
            "state": "stale" if plan else "off",
            "list_id": None,
            "list_name": None,
            "states": {},
        }
        if provider is SALESFORCE:
            result["engagement_available"] = bool(form and form.get("salesforce_first_due") is not None)
            result["engagement"] = False
            result["engagement_states"] = {}
        return result
    rows = con.execute(
        "SELECT CASE WHEN d.state='queued' AND a.status='waiting' THEN 'waiting' "
        "ELSE d.state END AS receipt_state, COUNT(*) AS count "
        f"FROM {provider.delivery} d "
        "LEFT JOIN action a ON a.id=d.id WHERE d.generation=? GROUP BY receipt_state",
        (plan["generation"],)).fetchall()
    receipt = {
        "available": available,
        "enabled": enabled,
        "state": "connected",
        "list_id": plan["list_id"],
        "list_name": plan["list_name"],
        "states": {r["receipt_state"]: r["count"] for r in rows},
    }
    if provider is HUBSPOT:
        receipt.update(subscription=plan["subscription"], subscription_name=plan["subscription_name"])
    if provider == SALESFORCE:
        receipt["company"] = plan["company"]
        receipt["engagement_available"] = form.get("salesforce_first_due") is not None
        receipt["engagement"] = video_reports.enabled(con, plan["generation"])
        receipt["engagement_states"] = (
            video_reports.status(con, plan["generation"])
            if receipt["engagement"]
            else {}
        )
    return receipt


def register_routes(app, tx, staff, origin, connection, validate, provider=CONSTANT_CONTACT):
    from flask import request
    from browser_account_security import (
        json_mutation,
        private,
        same_origin,
        secure_site,
    )

    @app.route(
        f"/api/library/work/<uid>/registration/{provider.key}/outbound",
        defaults={"kind": "video"},
        endpoint=f"{provider.key}-video-registration-delivery",
        methods=["GET", "PUT", "DELETE"],
    )
    @app.route(
        f"/api/showcases/<uid>/registration/{provider.key}/outbound",
        defaults={"kind": "showcase"},
        endpoint=f"{provider.key}-showcase-registration-delivery",
        methods=["GET", "PUT", "DELETE"],
    )
    def form_delivery(uid, kind):
        staff()
        secure = secure_site(origin)
        if request.method == "GET":
            same_origin(secure)
        else:
            body = json_mutation(secure, "X-CuePorch-Integration")
            if request.method == "PUT":
                configure(tx, connection, validate, kind, uid, body, provider=provider)
        with tx() as con:
            form = validate(con, kind, uid)
            if request.method == "DELETE":
                stop(con, kind, uid, provider=provider)
            return private(receipt(con, connection, kind, uid, form, provider=provider))


def _confirmed_membership(record, list_id):
    """Classify read-contact evidence for a single-list delivery."""
    if record is None:
        return None
    if record["pending"]:
        return "pending_confirmation"
    if not record["eligible"]:
        return "skipped"
    if list_id in record["memberships"]:
        return "sent"
    return None


def _follow_delivery(row, plan, connection, now, provider):
    """Resolve the delivery state for a submission via read-only provider reads."""
    activity_id = row["activity_id"]
    revision = plan["provider_revision"]
    list_id = plan["list_id"]

    if row["poll_deadline"] is not None and now >= row["poll_deadline"]:
        return "unconfirmed"

    if provider is CAMPAIGN_MONITOR:
        outcome = provider.adapter.read_registration(
            connection, revision, list_id, row["email"]
        )
        if outcome is not None:
            return outcome
        if row["poll_deadline"] is not None:
            return "submitted"
        return "unconfirmed"

    if activity_id:
        status = constant_contact_crm.activity_status(
            connection, revision, activity_id
        )
        if status in ("submitted", "problem"):
            return status

    record = constant_contact_crm.read_contact(
        connection, revision, row["email"]
    )
    outcome = _confirmed_membership(record, list_id)
    if outcome is not None:
        return outcome

    if activity_id:
        return "submitted"
    return "unconfirmed"


def deliver_crm(tx, job, row, plan, connection, validate, stop_event, provider):
    def before_write():
        with tx() as con:
            scope(con, job, connection, validate, stop_event, provider=provider)

    def checkpoint(remote_id):
        with tx() as con:
            scope(con, job, connection, validate, stop_event, provider=provider)
            con.execute(f"UPDATE {provider.delivery} SET activity_id=? WHERE id=?", (str(remote_id), row["id"]))

    email, previous = row["email"], row["activity_id"]
    if provider is HUBSPOT:
        revision = plan["provider_revision"]
        preference = plan["subscription"], plan["business_unit"]
        if hubspot_crm.opted_out(connection, revision, email, *preference):
            return "skipped"
        if previous:
            if hubspot_crm.contact_record(connection, revision, email) != previous:
                abort(409)
            if hubspot_crm.segment_contains(connection, revision, plan["list_id"], previous):
                return "sent"
            contact = previous
        else:
            contact = hubspot_crm.save_contact(
                connection, revision, email, {"firstname": row["first_name"], "lastname": row["last_name"]},
                before_write=before_write,
            )
            checkpoint(contact)
        if hubspot_crm.opted_out(connection, revision, email, *preference):
            return "skipped"
        hubspot_crm.add_to_segment(connection, revision, plan["list_id"], contact, before_write=before_write)
    else:
        client = connection.client
        answers = {key: row[key] for key in ("first_name", "last_name")}
        lead_id = event_contact_delivery.prepare_marketo_lead(
            client, email, answers, {}, int(previous) if previous else None, before_write,
        )
        if lead_id is None:
            return "skipped"
        checkpoint(lead_id)
        lead = marketo_crm.lookup_lead(client, email)
        if not lead or lead["id"] != lead_id:
            abort(409)
        if lead["opted_out"]:
            return "skipped"
        marketo_crm.mark_registered(client, int(plan["list_id"]), lead_id, before_write=before_write)
    return "sent"


def deliver(tx, job, connection, validate, stop_event, clock, provider=CONSTANT_CONTACT):
    from werkzeug.exceptions import TooManyRequests

    with tx() as con:
        row, plan = scope(con, job, connection, validate, stop_event, provider=provider)
        if provider is SALESFORCE:
            payload = con.execute(
                "SELECT fields FROM library_salesforce_registration_field_payload WHERE delivery=?",
                (row["id"],),
            ).fetchone()
            related_fields = json.loads(payload["fields"]) if payload is not None else ()

    if provider is SALESFORCE:
        def before_write():
            with tx() as con:
                return scope(con, job, connection, validate, stop_event, provider=provider)

        return salesforce_outbound.publish_registration(
            connection,
            plan["provider_revision"],
            campaign=plan["list_id"],
            kind="video",
            title=row["source_title"],
            source_ref=row["subject"],
            registrant=row["recipient_key"],
            registered_at=datetime.fromtimestamp(row["registered"], timezone.utc).isoformat(timespec="seconds"),
            address=row["email"],
            answers={"first_name": row["first_name"], "last_name": row["last_name"]},
            related_fields=related_fields,
            company=plan["company"],
            before_write=before_write,
        )

    if provider is KEAP:
        return _deliver_keap(tx, job, row, plan, connection, validate, stop_event, clock, provider)

    if provider in (HUBSPOT, MARKETO):
        return deliver_crm(tx, job, row, plan, connection, validate, stop_event, provider)

    if row["activity_id"] or row["write_started"]:
        return _follow_delivery(row, plan, connection, int(clock()), provider)

    marker_set = False

    def before_send():
        nonlocal marker_set
        with tx() as con:
            scope(con, job, connection, validate, stop_event, provider=provider)
            # at-most-once recovery marker: persist intent before network send
            con.execute(
                f"UPDATE {provider.delivery} SET write_started=1 "
                "WHERE id=? AND state='queued'",
                (row["id"],)
            )
        marker_set = True

    try:
        result = provider.adapter.send_registration(
            connection,
            plan["provider_revision"],
            plan["list_id"],
            row["email"],
            row["first_name"],
            row["last_name"],
            before_send=before_send
        )
    except TooManyRequests:
        if marker_set:
            with tx() as con:
                con.execute(
                    f"UPDATE {provider.delivery} SET write_started=0 "
                    "WHERE id=? AND state='queued' AND activity_id IS NULL",
                    (row["id"],)
                )
        raise

    if isinstance(result, str):
        state = result
        activity_id = None
    else:
        state = result["state"]
        activity_id = result.get("activity_id")

    if state == "submitted":
        with tx() as con:
            # activity id checkpoint: record submission so polling can recover
            con.execute(
                f"UPDATE {provider.delivery} SET activity_id=?, poll_deadline=? "
                "WHERE id=? AND state='queued' AND activity_id IS NULL",
                (activity_id, int(clock()) + 1800, row["id"])
            )

    return state


def run_one(tx, connection, validate, stop_event, clock=time.time, provider=CONSTANT_CONTACT):
    def finish(con, job_id, state, due, attempts):
        if state == "submitted":
            con.execute(
                f"UPDATE {provider.delivery} "
                "SET state='submitted', due=?, attempts=0 "
                "WHERE id=? AND state IN ('queued','submitted')",
                (int(clock()) + 30, job_id),
            )
        elif state == "queued":
            con.execute(
                f"UPDATE {provider.delivery} "
                "SET due=?, attempts=? "
                "WHERE id=? AND state IN ('queued','submitted')",
                (due, attempts, job_id),
            )
        else:
            con.execute(
                f"UPDATE {provider.delivery} "
                "SET state=?, attempts=?, due=NULL, email=NULL, first_name=NULL, "
                "last_name=NULL, poll_deadline=NULL "
                + (", activity_id=NULL " if provider in (HUBSPOT, MARKETO) else "")
                + "WHERE id=? AND state IN ('queued','submitted')",
                (state, attempts, job_id),
            )

            if provider is SALESFORCE:
                con.execute(
                    "DELETE FROM library_salesforce_registration_field_payload "
                    "WHERE delivery=?",
                    (job_id,),
                )

    return event_contact_delivery.run_job(
        tx,
        lambda con, now: next_job(con, now, provider=provider),
        lambda job: deliver(tx, job, connection, validate, stop_event, clock, provider=provider),
        finish,
        stop_event,
        clock,
        retry_ambiguous=provider in (SALESFORCE, HUBSPOT, MARKETO),
    )


def start(app, tx, database, connection, validate, provider=CONSTANT_CONTACT):
    if not available_connection(connection, provider):
        return lambda: None

    def tick(stop_event):
        registration_ran = run_one(
            tx, connection, validate, stop_event, provider=provider
        )
        video_ran = False
        if provider == SALESFORCE:
            video_ran = video_reports.run_one(
                tx, connection, validate, stop_event
            )
        return bool(registration_ran or video_ran)

    return event_contact_delivery._start_worker(
        app,
        database,
        provider.key + "-forms",
        tick,
    )

def _keap_write(tx, job, row, connection, validate, stop_event, clock, provider, stage, contact_id, send):
    from werkzeug.exceptions import HTTPException

    marker_set = False

    def before_send():
        nonlocal marker_set
        with tx() as con:
            current, _ = scope(con, job, connection, validate, stop_event, provider=provider)
            expected_stage = stage if marker_set else row["write_started"]
            if current["write_started"] != expected_stage:
                abort(423)
            if not marker_set:
                con.execute(
                    f"UPDATE {provider.delivery} "
                    "SET write_started=?, activity_id=?, poll_deadline=? "
                    "WHERE id=?",
                    (stage, contact_id, int(clock()) + 1800, row["id"]),
                )
        marker_set = True

    try:
        return send(before_send)
    except HTTPException as exc:
        if exc.code == 429:
            if marker_set:
                with tx() as con:
                    con.execute(
                        f"UPDATE {provider.delivery} "
                        "SET write_started=?, activity_id=?, poll_deadline=? "
                        "WHERE id=? AND write_started=? "
                        "AND state IN ('queued','submitted')",
                        (
                            row["write_started"],
                            row["activity_id"],
                            row["poll_deadline"],
                            row["id"],
                            stage,
                        ),
                    )
            raise
        if marker_set and exc.code in (409, 502, 503, 504):
            return None
        raise

def _deliver_keap(tx, job, row, plan, connection, validate, stop_event, clock, provider):
    from werkzeug.exceptions import HTTPException

    revision = plan['provider_revision']
    tag_id = plan['list_id']
    email = row['email']
    stage = row['write_started'] or 0
    cid = row['activity_id']
    deadline = row['poll_deadline']

    if deadline is not None and clock() >= deadline:
        return 'unconfirmed'

    try:
        if cid:
            contact = keap_crm.read_contact(connection, revision, cid, email)
        else:
            contact = keap_crm.find_contact(connection, revision, email)
    except HTTPException as exc:
        if exc.code in (404, 502, 503, 504) and stage != 0:
            return 'submitted'
        raise

    if contact is not None and not contact.get('primary'):
        return 'skipped'

    if stage == 2:
        if (contact is not None
                and cid is not None
                and contact.get('id') == cid
                and tag_id in (contact.get('tag_ids') or [])):
            return 'sent'
        return 'submitted'

    opt_in = None
    if stage in (0, 1):
        opt_in = keap_crm.marketing_opt_in(connection, revision, email)
        if opt_in is False:
            return 'skipped'

    if contact is not None and tag_id in (contact.get('tag_ids') or []):
        return 'sent'

    if contact is not None:
        contact_id = contact['id']

        def send(before_send):
            return keap_crm.apply_tag(
                connection, revision, tag_id, contact_id,
                before_send=before_send,
            )

        _keap_write(tx, job, row, connection, validate, stop_event, clock,
                    provider, 2, contact_id, send)
        return 'submitted'

    if stage == 1:
        return 'submitted'

    if opt_in is True:
        return 'unconfirmed'

    def send_create(before_send):
        return keap_crm.create_contact(
            connection, revision, email, row['first_name'], row['last_name'],
            before_send=before_send,
        )

    result_id = _keap_write(tx, job, row, connection, validate, stop_event,
                            clock, provider, 1, None, send_create)

    if result_id:
        with tx() as con:
            scope(con, job, connection, validate, stop_event, provider=provider)
            con.execute(
                f"UPDATE {provider.delivery} SET activity_id=? "
                "WHERE id = ? AND write_started = 1",
                (result_id, row['id']),
            )

    return 'submitted'
