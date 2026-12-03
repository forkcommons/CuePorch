"""Credentialed TLS relay shared by workspace account mail."""

from email.errors import HeaderParseError
from email.headerregistry import Address
from email.message import EmailMessage
import os
import smtplib
import ssl


def configured(origin):
    host = os.environ.get("CUEPORCH_SMTP_HOST", "").strip()
    sender = os.environ.get("CUEPORCH_SMTP_FROM", "").strip()
    username = os.environ.get("CUEPORCH_SMTP_USER", "")
    secret = os.environ.get("CUEPORCH_SMTP_PASSWORD", "")
    if not origin.startswith("https://") or not host or not sender or bool(username) != bool(secret):
        return None
    try:
        port = int(os.environ.get("CUEPORCH_SMTP_PORT", "465"))
        sender = Address(addr_spec=sender).addr_spec
    except (ValueError, HeaderParseError):
        return None
    return (host, port, sender, username, secret) if 0 < port < 65536 and "@" in sender else None


def deliver(config, address, subject, text, *, sender_name=None, html=None, inline_logo=None):
    return delivery_outcome(config, address, subject, text, sender_name=sender_name,
                            html=html, inline_logo=inline_logo) == "accepted"


def delivery_outcome(config, address, subject, text, *, sender_name=None, html=None, inline_logo=None):
    """Distinguish an explicit temporary rejection from an unacknowledged message."""
    host, port, sender, username, secret = config
    message = EmailMessage()
    message["Subject"] = subject
    outcome = "failed"
    try:
        message["From"] = Address(display_name=sender_name, addr_spec=sender) if sender_name else sender
        message["To"] = address
        message.set_content(text)
        if html:
            message.add_alternative(html, subtype="html")
            if inline_logo:
                subtype, data = inline_logo
                message.get_body(preferencelist=("html",)).add_related(
                    data, maintype="image", subtype=subtype, cid="<cueporch-logo>", disposition="inline")
        with smtplib.SMTP_SSL(host, port, timeout=6, context=ssl.create_default_context()) as relay:
            try:
                if username:
                    relay.login(username, secret)
                relay.send_message(message, from_addr=sender, to_addrs=[address])
                outcome = "accepted"
            except smtplib.SMTPRecipientsRefused as error:
                codes = [reply[0] for reply in error.recipients.values()]
                if codes and all(400 <= code < 500 for code in codes):
                    outcome = "temporary"
            except smtplib.SMTPResponseException as error:
                if 400 <= error.smtp_code < 500:
                    outcome = "temporary"
    except (OSError, ValueError):
        pass
    return outcome
