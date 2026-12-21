#!/usr/bin/env python3
"""Diagnostic tool for testing CuePorch SMTP configuration without leaking secrets."""

from __future__ import annotations

import argparse
import base64
from email.headerregistry import Address
from email.message import EmailMessage
import os
from pathlib import Path
import smtplib
import ssl
import sys


TLS_MODES = ("auto", "starttls", "smtps")


def parse_env_file(path: Path) -> dict[str, str]:
    """Parse a simple KEY=VALUE .env file without mutating os.environ."""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if key:
            values[key] = val
    return values


def _sanitize(text: str, secret: str, username: str = "") -> str:
    cleaned = str(text)
    if not secret:
        return cleaned
    candidates = {secret}
    candidates.add(base64.b64encode(secret.encode("utf-8")).decode("ascii"))
    candidates.add(base64.b64encode(f"\0{username}\0{secret}".encode("utf-8")).decode("ascii"))
    if username:
        candidates.add(base64.b64encode(f"\0\0{secret}".encode("utf-8")).decode("ascii"))
    for token in sorted(candidates, key=len, reverse=True):
        if token:
            cleaned = cleaned.replace(token, "[REDACTED]")
    return cleaned


def _effective_mode(mode: str, port: int) -> str:
    norm = (mode or "auto").strip().lower() or "auto"
    if norm not in TLS_MODES:
        raise ValueError(f"Unsupported TLS mode {mode!r}; expected auto, starttls, or smtps.")
    if norm == "auto":
        return "starttls" if port == 587 else "smtps"
    return norm


def load_settings(args: argparse.Namespace) -> dict[str, object]:
    env_file = Path(args.env) if args.env else (Path(".env") if Path(".env").is_file() else None)
    file_vals = parse_env_file(env_file) if env_file else {}

    def lookup(flag_val: str | None, key: str, default: str = "") -> str:
        if flag_val is not None:
            return flag_val
        if key in os.environ and os.environ[key] != "":
            return os.environ[key]
        return file_vals.get(key, default)

    host = lookup(args.host, "CUEPORCH_SMTP_HOST").strip()
    raw_port = lookup(str(args.port) if args.port is not None else None, "CUEPORCH_SMTP_PORT", "587").strip()
    mode = lookup(args.tls_mode, "CUEPORCH_SMTP_TLS_MODE", "auto").strip().lower() or "auto"
    sender = lookup(args.sender, "CUEPORCH_SMTP_FROM").strip()
    username = lookup(args.user, "CUEPORCH_SMTP_USER")
    password = lookup(args.password, "CUEPORCH_SMTP_PASSWORD")

    if not host:
        raise ValueError("Missing SMTP host (set CUEPORCH_SMTP_HOST or pass --host).")
    try:
        port = int(raw_port)
    except ValueError as exc:
        raise ValueError(f"Invalid SMTP port {raw_port!r}.") from exc
    if not 1 <= port <= 65535:
        raise ValueError(f"SMTP port {port} is out of range (1..65535).")
    effective = _effective_mode(mode, port)
    if bool(username) != bool(password):
        raise ValueError("Provide both SMTP username and password, or neither.")
    if args.to and not sender:
        raise ValueError("Sending a test email requires CUEPORCH_SMTP_FROM or --from.")
    if sender:
        Address(addr_spec=sender)

    return {
        "host": host,
        "port": port,
        "tls_mode": mode,
        "effective_mode": effective,
        "sender": sender,
        "username": username,
        "password": password,
        "to": args.to.strip() if args.to else "",
        "ca_file": args.ca_file or os.environ.get("SSL_CERT_FILE") or None,
        "timeout": args.timeout,
        "env_file": str(env_file) if env_file else None,
        "insecure_no_tls": bool(args.insecure_no_tls),
    }


def run_probe(settings: dict[str, object]) -> tuple[bool, list[str]]:
    host = str(settings["host"])
    port = int(settings["port"])
    effective = str(settings["effective_mode"])
    sender = str(settings["sender"])
    username = str(settings["username"])
    password = str(settings["password"])
    recipient = str(settings["to"])
    ca_file = settings["ca_file"]
    timeout = float(settings["timeout"])
    insecure_no_tls = bool(settings.get("insecure_no_tls"))

    lines = [
        f"SMTP target: {host}:{port}",
        f"TLS mode: {'plain (local test only)' if insecure_no_tls else effective}",
        f"Authentication: {'configured (user=' + username + ')' if username else 'none'}",
        f"From: {sender or '(not set)'}",
    ]

    context = ssl.create_default_context(cafile=str(ca_file) if ca_file else None)
    relay = None
    try:
        if insecure_no_tls:
            if username:
                print(
                    "WARNING: --insecure-no-tls transmits SMTP authentication credentials in cleartext without TLS.",
                    file=sys.stderr,
                )
            relay = smtplib.SMTP(host, port, timeout=timeout)
            relay.ehlo()
            lines.append("PASS: connected over plain SMTP (insecure test mode)")
        elif effective == "starttls":
            relay = smtplib.SMTP(host, port, timeout=timeout)
            relay.ehlo()
            relay.starttls(context=context)
            relay.ehlo()
            lines.append("PASS: connected and upgraded with STARTTLS")
        else:
            relay = smtplib.SMTP_SSL(host, port, timeout=timeout, context=context)
            relay.ehlo()
            lines.append("PASS: connected with SMTPS (implicit TLS)")

        if username:
            relay.login(username, password)
            lines.append("PASS: SMTP authentication succeeded")

        if recipient:
            message = EmailMessage()
            message["Subject"] = "CuePorch SMTP diagnostic test"
            message["From"] = sender
            message["To"] = recipient
            message.set_content(
                "This is a diagnostic message sent by CuePorch deploy/test_smtp.py "
                "to confirm your mail relay settings.\n"
            )
            relay.send_message(message, from_addr=sender, to_addrs=[recipient])
            lines.append(f"PASS: test message accepted for {recipient}")
        else:
            lines.append("INFO: skipped sending test email (pass --to address to send one)")

        lines.append("RESULT: PASS")
        return True, lines
    except (OSError, ValueError, ssl.SSLError, smtplib.SMTPException) as exc:
        detail = _sanitize(f"{type(exc).__name__}: {exc}", password, username)
        lines.append(f"FAIL: {detail}")
        lines.append("RESULT: FAIL")
        return False, lines
    finally:
        if relay is not None:
            try:
                relay.quit()
            except Exception:
                try:
                    relay.close()
                except OSError:
                    pass


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env", default=None, help="Path to .env file (defaults to ./.env if present)")
    parser.add_argument("--host", default=None, help="SMTP server hostname")
    parser.add_argument("--port", type=int, default=None, help="SMTP server port")
    parser.add_argument("--tls-mode", choices=TLS_MODES, default=None, help="TLS mode: auto, starttls, or smtps")
    parser.add_argument("--from", dest="sender", default=None, help="Sender email address")
    parser.add_argument("--user", default=None, help="SMTP username")
    parser.add_argument("--password", default=None, help="SMTP password (prefer env file or CUEPORCH_SMTP_PASSWORD)")
    parser.add_argument("--to", default=None, help="Optional recipient address to send a test email")
    parser.add_argument("--ca-file", default=None, help="Optional CA bundle path for TLS verification")
    parser.add_argument("--timeout", type=float, default=10.0, help="Connection timeout in seconds")
    parser.add_argument("--insecure-no-tls", action="store_true", help=argparse.SUPPRESS)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        settings = load_settings(args)
    except ValueError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1
    ok, lines = run_probe(settings)
    stream = sys.stdout if ok else sys.stderr
    for line in lines:
        print(line, file=stream)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
