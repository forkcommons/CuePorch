"""Credentialed TLS relay shared by workspace account mail."""

from email.errors import HeaderParseError
from email.headerregistry import Address
from email.message import EmailMessage
import logging
import os
import smtplib
import ssl


LOG = logging.getLogger(__name__)
TLS_MODES = {"auto", "smtps", "starttls"}


def _tls_mode():
    mode = os.environ.get("CUEPORCH_SMTP_TLS_MODE", "auto").strip().lower() or "auto"
    return mode if mode in TLS_MODES else None


def configured(origin):
    host = os.environ.get("CUEPORCH_SMTP_HOST", "").strip()
    sender = os.environ.get("CUEPORCH_SMTP_FROM", "").strip()
    username = os.environ.get("CUEPORCH_SMTP_USER", "")
    secret = os.environ.get("CUEPORCH_SMTP_PASSWORD", "")
    if _tls_mode() is None:
        return None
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


def _open_relay(host, port, mode, context):
    use_starttls = mode == "starttls" or (mode == "auto" and port == 587)
    if use_starttls:
        relay = smtplib.SMTP(host, port, timeout=6)
        try:
            relay.ehlo()
            relay.starttls(context=context)
            relay.ehlo()
        except Exception:
            try:
                relay.close()
            except OSError:
                pass
            raise
        return relay, "starttls"
    return smtplib.SMTP_SSL(host, port, timeout=6, context=context), "smtps"


def delivery_outcome(config, address, subject, text, *, sender_name=None, html=None, inline_logo=None):
    """Distinguish an explicit temporary rejection from an unacknowledged message."""
    host, port, sender, username, secret = config[:5]
    mode = config[5] if len(config) > 5 else (_tls_mode() or "auto")
    if mode not in TLS_MODES:
        LOG.warning("SMTP delivery rejected: invalid TLS mode %r", mode)
        return "failed"
    effective_mode = "starttls" if (mode == "starttls" or (mode == "auto" and port == 587)) else "smtps"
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
        context = ssl.create_default_context()
        with _open_relay(host, port, mode, context)[0] as relay:
            try:
                if username:
                    relay.login(username, secret)
                relay.send_message(message, from_addr=sender, to_addrs=[address])
                outcome = "accepted"
            except smtplib.SMTPRecipientsRefused as error:
                codes = [reply[0] for reply in error.recipients.values()]
                if codes and all(400 <= code < 500 for code in codes):
                    outcome = "temporary"
                LOG.warning(
                    "SMTP recipients refused (%s:%s mode=%s): %s",
                    host, port, effective_mode, type(error).__name__,
                )
            except smtplib.SMTPResponseException as error:
                if 400 <= error.smtp_code < 500:
                    outcome = "temporary"
                LOG.warning(
                    "SMTP response error (%s:%s mode=%s code=%s): %s",
                    host, port, effective_mode, error.smtp_code, type(error).__name__,
                )
    except (OSError, ValueError, smtplib.SMTPException) as error:
        LOG.warning(
            "SMTP delivery failed (%s:%s mode=%s): %s",
            host, port, effective_mode, type(error).__name__,
        )
    return outcome
