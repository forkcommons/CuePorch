#!/usr/bin/env python3
"""Guided setup wizard for CuePorch 1.0.0 server deployments.

Supports ONLY the two 1.0.0 server deployment tracks:
  - vps:       Cloud VPS + Caddy Automatic HTTPS (recommended public track)
  - tailscale: Home/Office Linux + Tailscale HTTPS (recommended private track)

And two media modes:
  - standalone: Lightweight CuePorch server only
  - full:       CuePorch + PeerTube + PostgreSQL + Redis
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import re
import secrets
import sys
from urllib.parse import urlsplit


SUPPORTED_TRACKS = ("vps", "tailscale")
SUPPORTED_MODES = ("standalone", "full")
SMTP_TLS_MODES = ("auto", "starttls", "smtps")
DEFAULT_IMAGE_TAG = "0.9.0"
HOSTNAME_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")


def normalize_domain(raw: str, label: str = "domain") -> str:
    value = (raw or "").strip()
    if "://" in value:
        parsed = urlsplit(value)
        value = parsed.hostname or ""
    value = value.rstrip("/").strip().lower()
    if not value or " " in value or not HOSTNAME_RE.match(value):
        raise ValueError(f"Enter a valid hostname for {label} (for example, watch.example.org).")
    return value


def _derive_peertube_domain(domain: str) -> str:
    if domain.startswith("watch."):
        return "video." + domain[len("watch."):]
    if "." in domain:
        return "video." + domain.split(".", 1)[1]
    return "video.example.org"


def _prompt(label: str, default: str = "", *, choices: tuple[str, ...] | None = None, secret: bool = False) -> str:
    hint = f" [{'/'.join(choices)}]" if choices else ""
    default_hint = f" (default: {default})" if default and not secret else ""
    while True:
        if secret:
            import getpass

            entered = getpass.getpass(f"{label}{hint}: ").strip()
        else:
            entered = input(f"{label}{hint}{default_hint}: ").strip()
        if not entered:
            entered = default
        if choices:
            norm = entered.lower()
            if norm in choices:
                return norm
            print(f"Please choose one of: {', '.join(choices)}.")
            continue
        if entered or not choices:
            return entered


def _collect_config(args: argparse.Namespace) -> dict[str, object]:
    interactive = not args.non_interactive and sys.stdin.isatty()

    track = args.track
    mode = args.mode
    domain = args.domain
    peertube_domain = args.peertube_domain
    institution = args.institution
    owner_email = args.owner_email
    owner_name = args.owner_name
    smtp_host = args.smtp_host
    smtp_port = args.smtp_port
    smtp_tls_mode = args.smtp_tls_mode
    smtp_from = args.smtp_from
    smtp_user = args.smtp_user
    smtp_password = args.smtp_password

    if args.non_interactive or not interactive:
        missing = []
        if not track:
            missing.append("--track (vps or tailscale)")
        if not mode:
            missing.append("--mode (standalone or full)")
        if not domain:
            missing.append("--domain")
        if missing:
            raise ValueError(
                "Missing required options for non-interactive setup: " + ", ".join(missing)
            )
    else:
        print("CuePorch Server Setup Wizard (1.0.0)")
        print("------------------------------------")
        print("Choose your deployment track:")
        print("  vps       - Cloud VPS + Caddy Automatic HTTPS (recommended public track)")
        print("  tailscale - Home/Office Linux + Tailscale HTTPS (recommended private track)")
        print()
        if not track:
            track = _prompt("Deployment track", "vps", choices=SUPPORTED_TRACKS)
        if not mode:
            print("\nChoose your media mode:")
            print("  standalone - Lightweight CuePorch server only")
            print("  full       - CuePorch + PeerTube + PostgreSQL + Redis")
            mode = _prompt("Media mode", "standalone", choices=SUPPORTED_MODES)
        if not domain:
            example = "watch.example.org" if track == "vps" else "cueporch.tailnet.ts.net"
            domain = _prompt(f"Public or Tailscale hostname (e.g. {example})")
        if mode == "full" and not peertube_domain:
            peertube_domain = _prompt(
                "PeerTube hostname",
                _derive_peertube_domain(normalize_domain(domain)),
            )
        if institution is None:
            institution = _prompt("Institution / station name", "CuePorch")
        if owner_email is None:
            owner_email = _prompt("Initial Workspace Owner email (optional, Enter to skip)", "")
        if owner_name is None:
            owner_name = _prompt("Initial Workspace Owner display name", "Station Owner")
        if smtp_host is None:
            smtp_host = _prompt("SMTP host (optional, Enter to skip email setup)", "")
        if smtp_host:
            if smtp_port is None:
                smtp_port = int(_prompt("SMTP port", "587"))
            if smtp_tls_mode is None:
                smtp_tls_mode = _prompt("SMTP TLS mode", "auto", choices=SMTP_TLS_MODES)
            if smtp_from is None:
                smtp_from = _prompt("SMTP From address", f"noreply@{normalize_domain(domain)}")
            if smtp_user is None:
                smtp_user = _prompt("SMTP username (optional)", "")
            if smtp_user and smtp_password is None:
                smtp_password = _prompt("SMTP password", secret=True)

    clean_domain = normalize_domain(domain or "", "domain")
    clean_peertube = (
        normalize_domain(peertube_domain, "peertube-domain")
        if peertube_domain
        else _derive_peertube_domain(clean_domain)
    )
    clean_port = int(args.port)
    clean_http_port = int(args.http_port)
    clean_rtmp_port = int(args.rtmp_port)
    clean_smtp_port = int(smtp_port if smtp_port is not None else 587)
    clean_smtp_tls = (smtp_tls_mode or "auto").strip().lower()
    if clean_smtp_tls not in SMTP_TLS_MODES:
        raise ValueError(f"Unsupported SMTP TLS mode: {clean_smtp_tls}")
    if not 1 <= clean_port <= 65535:
        raise ValueError(f"Invalid CuePorch port: {clean_port}")
    if not 1 <= clean_smtp_port <= 65535:
        raise ValueError(f"Invalid SMTP port: {clean_smtp_port}")

    clean_smtp_host = (smtp_host or "").strip()
    clean_smtp_user = smtp_user or ""
    clean_smtp_password = smtp_password or ""
    if bool(clean_smtp_user) != bool(clean_smtp_password):
        raise ValueError("Provide both SMTP username and password, or neither.")

    return {
        "track": track,
        "mode": mode,
        "domain": clean_domain,
        "peertube_domain": clean_peertube,
        "institution": (institution or "CuePorch").strip() or "CuePorch",
        "owner_email": (owner_email or "").strip(),
        "owner_name": (owner_name or "Station Owner").strip() or "Station Owner",
        "image_tag": (args.image_tag or DEFAULT_IMAGE_TAG).strip() or DEFAULT_IMAGE_TAG,
        "port": clean_port,
        "http_port": clean_http_port,
        "rtmp_port": clean_rtmp_port,
        "smtp_host": clean_smtp_host,
        "smtp_port": clean_smtp_port,
        "smtp_tls_mode": clean_smtp_tls,
        "smtp_from": (smtp_from or "").strip(),
        "smtp_user": clean_smtp_user,
        "smtp_password": clean_smtp_password,
        "output_dir": Path(args.output_dir),
    }


def _render_env(cfg: dict[str, object]) -> str:
    operator_key = secrets.token_urlsafe(32)
    media_key = secrets.token_urlsafe(32)
    mode = str(cfg["mode"])
    track = str(cfg["track"])
    domain = str(cfg["domain"])

    lines = [
        "# Generated by CuePorch deploy/setup_wizard.py",
        f"# Track: {track} | Mode: {mode}",
        "# Keep this file private (chmod 600). Do not commit it to version control.",
        "",
        f"CUEPORCH_INSTITUTION={cfg['institution']}",
        f"CUEPORCH_DOMAIN={domain}",
        f"CUEPORCH_PUBLIC_URL=https://{domain}",
        f"CUEPORCH_IMAGE_TAG={cfg['image_tag']}",
        f"CUEPORCH_PORT={cfg['port']}",
        f"CUEPORCH_OPERATOR_KEY={operator_key}",
        f"CUEPORCH_MEDIA_KEY={media_key}",
        "CUEPORCH_HTTP_THREADS=16",
        "CUEPORCH_TRUSTED_PROXIES=127.0.0.1,::1,172.16.0.0/12,10.0.0.0/8",
        "CUEPORCH_CADDYFILE=./Caddyfile",
        f"CUEPORCH_PEERTUBE_ORIGIN={'http://peertube:9000' if mode == 'full' else ''}",
        "",
        "# Outbound email (SMTP)",
        f"CUEPORCH_SMTP_HOST={cfg['smtp_host']}",
        f"CUEPORCH_SMTP_PORT={cfg['smtp_port']}",
        f"CUEPORCH_SMTP_TLS_MODE={cfg['smtp_tls_mode']}",
        f"CUEPORCH_SMTP_FROM={cfg['smtp_from']}",
        f"CUEPORCH_SMTP_USER={cfg['smtp_user']}",
        f"CUEPORCH_SMTP_PASSWORD={cfg['smtp_password']}",
    ]

    if mode == "full":
        db_password = secrets.token_urlsafe(24)
        instance_secret = secrets.token_hex(32)
        root_password = secrets.token_urlsafe(24)
        lines.extend([
            "",
            "# PeerTube / PostgreSQL / Redis (full mode)",
            f"PEERTUBE_DOMAIN={cfg['peertube_domain']}",
            f"PUBLIC_HOST={cfg['peertube_domain']}",
            "PUBLIC_PORT=443",
            "PUBLIC_HTTPS=true",
            f"HTTP_PORT={cfg['http_port']}",
            f"RTMP_PORT={cfg['rtmp_port']}",
            f"DATABASE_PASSWORD={db_password}",
            f"INSTANCE_SECRET={instance_secret}",
            f"OPERATOR_PASSWORD={root_password}",
        ])

    return "\n".join(lines) + "\n"


def _render_caddyfile(cfg: dict[str, object]) -> str:
    track = str(cfg["track"])
    mode = str(cfg["mode"])
    domain = str(cfg["domain"])
    peertube_domain = str(cfg["peertube_domain"])
    port = int(cfg["port"])

    if track == "vps":
        lines = [
            "# Generated by CuePorch deploy/setup_wizard.py (track: vps).",
            "# Runs inside Docker Compose; uses service names rather than 127.0.0.1.",
            f"{domain} {{",
            f"    reverse_proxy cueporch:{port}",
            "}",
        ]
        if mode == "full":
            lines.extend([
                "",
                f"{peertube_domain} {{",
                "    reverse_proxy peertube:9000",
                "}",
            ])
        return "\n".join(lines) + "\n"

    # tailscale track: HTTPS is terminated by `tailscale serve`; keep a service-name
    # Caddyfile available only if the operator later enables the optional proxy profile.
    lines = [
        "# Generated by CuePorch deploy/setup_wizard.py (track: tailscale).",
        "# Tailscale terminates HTTPS via `tailscale serve`; this Caddy container is",
        "# disabled by default in compose.override.yml so ports 80/443 stay closed.",
        f"{domain} {{",
        f"    reverse_proxy cueporch:{port}",
        "}",
    ]
    if mode == "full":
        lines.extend([
            "",
            f"{peertube_domain} {{",
            "    reverse_proxy peertube:9000",
            "}",
        ])
    return "\n".join(lines) + "\n"


def _render_compose_override(cfg: dict[str, object]) -> str:
    track = str(cfg["track"])
    mode = str(cfg["mode"])
    out_dir = Path(cfg["output_dir"]).resolve()
    caddyfile_path = (out_dir / "Caddyfile").as_posix()

    lines = [
        "# Generated by CuePorch deploy/setup_wizard.py",
        f"# Track: {track} | Mode: {mode}",
        "services:",
    ]

    if track == "vps":
        lines.extend([
            "  caddy:",
            "    volumes:",
            f"      - {caddyfile_path}:/etc/caddy/Caddyfile:ro",
            "      - caddy_data:/data",
            "      - caddy_config:/config",
        ])
    else:
        # Tailscale terminates HTTPS on the host; keep public ports 80/443 closed.
        lines.extend([
            "  caddy:",
            '    profiles: ["public-proxy"]',
            "    volumes:",
            f"      - {caddyfile_path}:/etc/caddy/Caddyfile:ro",
            "      - caddy_data:/data",
            "      - caddy_config:/config",
        ])

    if mode == "standalone":
        # Hide PeerTube stack behind an inactive profile and provide harmless
        # placeholder interpolation values so older Compose v2 parsers succeed.
        lines.extend([
            "  postgres:",
            '    profiles: ["full"]',
            "    environment:",
            "      POSTGRES_PASSWORD: unused-in-standalone-mode",
            "  redis:",
            '    profiles: ["full"]',
            "  peertube:",
            '    profiles: ["full"]',
            "    environment:",
            "      PEERTUBE_SECRET: unused-in-standalone-mode",
            "      PT_INITIAL_ROOT_PASSWORD: unused-in-standalone-mode",
            "      PEERTUBE_DB_PASSWORD: unused-in-standalone-mode",
        ])

    return "\n".join(lines) + "\n"


def _render_firewall_checklist(cfg: dict[str, object]) -> str:
    mode = str(cfg["mode"])
    lines = [
        "CuePorch Cloud VPS Firewall Checklist (ufw)",
        "===========================================",
        "",
        "Allow only the required public ports:",
        "  sudo ufw default deny incoming",
        "  sudo ufw default allow outgoing",
        "  sudo ufw allow 22/tcp     # SSH (restrict to your admin IP if possible)",
        "  sudo ufw allow 80/tcp     # HTTP (required for Caddy ACME HTTP-01 challenge)",
        "  sudo ufw allow 443/tcp    # HTTPS",
    ]
    if mode == "full":
        lines.extend([
            f"  # Optional only if you ingest RTMP streams directly: sudo ufw allow {cfg['rtmp_port']}/tcp",
        ])
    lines.extend([
        "  # Optional only if you enable --profile turn: sudo ufw allow 3478",
        "  sudo ufw enable",
        "  sudo ufw status verbose",
        "",
        "Do NOT expose these internal ports to the public internet:",
        f"  - {cfg['port']} (CuePorch binds to 127.0.0.1)",
        f"  - {cfg['http_port']} (PeerTube binds to 127.0.0.1)",
        "  - 5432 (PostgreSQL)",
        "  - 6379 (Redis)",
    ])
    return "\n".join(lines) + "\n"


def _render_verify_script(cfg: dict[str, object]) -> str:
    port = int(cfg["port"])
    domain = str(cfg["domain"])
    track = str(cfg["track"])

    lines = [
        "#!/bin/sh",
        "set -eu",
        "",
        'LOCAL_BASE="http://127.0.0.1:' + str(port) + '"',
        f'PUBLIC_BASE="https://{domain}"',
        "",
        'echo "Checking local CuePorch liveness..."',
        'curl -fsS "${LOCAL_BASE}/healthz"',
        'echo ""',
        'echo "Checking local CuePorch readiness..."',
        'curl -fsS "${LOCAL_BASE}/ready"',
        'echo ""',
        'echo "Checking HTTPS endpoint (${PUBLIC_BASE}/healthz)..."',
        'if curl -fsS --max-time 10 "${PUBLIC_BASE}/healthz"; then',
        '  echo ""',
        '  echo "PASS: Public/Tailscale HTTPS endpoint is reachable."',
        "else",
        '  echo "WARN: HTTPS endpoint did not respond yet."',
    ]
    if track == "tailscale":
        lines.append(
            f'  echo "Run: tailscale serve --bg --https=443 http://127.0.0.1:{port}"'
        )
    else:
        lines.append(
            '  echo "Check DNS records, firewall ports 80/443, and `docker compose logs caddy`."'
        )
    lines.extend([
        "  exit 1",
        "fi",
        'echo "ALL CHECKS PASSED."',
    ])
    return "\n".join(lines) + "\n"


def _render_next_steps(cfg: dict[str, object], compose_file: Path) -> str:
    out_dir = Path(cfg["output_dir"])
    track = str(cfg["track"])
    mode = str(cfg["mode"])
    domain = str(cfg["domain"])
    port = int(cfg["port"])
    owner_email = str(cfg["owner_email"]) or "owner@example.org"
    owner_name = str(cfg["owner_name"])
    compose_cmd = (
        f"docker compose --env-file {out_dir / '.env'} "
        f"-f {compose_file} -f {out_dir / 'compose.override.yml'}"
    )

    lines = [
        "# CuePorch Server Next Steps",
        "",
        f"- **Track:** `{track}`",
        f"- **Mode:** `{mode}`",
        f"- **URL:** `https://{domain}`",
        f"- **Generated config directory:** `{out_dir}`",
        "",
        "## 1. Start the stack",
        "```bash",
        f"{compose_cmd} pull cueporch",
        f"{compose_cmd} up -d",
        "```",
        "",
    ]
    if track == "tailscale":
        lines.extend([
            "## 2. Enable Tailscale HTTPS (private access)",
            "```bash",
            f"tailscale serve --bg --https=443 http://127.0.0.1:{port}",
            "tailscale serve status",
            "```",
            "",
        ])
    else:
        lines.extend([
            "## 2. Apply firewall rules",
            f"Review `{out_dir / 'firewall-checklist.txt'}` and ensure DNS for `{domain}` points to this server before Caddy requests certificates.",
            "",
        ])

    lines.extend([
        "## 3. Create the initial Workspace Owner",
        "```bash",
        'read -rsp "Owner password (12+ chars): " CUEPORCH_OWNER_PASSWORD && echo',
        "export CUEPORCH_OWNER_PASSWORD",
        f"{compose_cmd} exec -e CUEPORCH_OWNER_PASSWORD cueporch \\",
        f'  python /app/init_owner.py /data/collection /data/institution.sqlite "{cfg["institution"]}" \\',
        f'  --email "{owner_email}" --name "{owner_name}" --password-env CUEPORCH_OWNER_PASSWORD',
        "unset CUEPORCH_OWNER_PASSWORD",
        "```",
        "",
        "## 4. Test SMTP (optional)",
        "```bash",
        f"python3 deploy/test_smtp.py --env {out_dir / '.env'} --to {owner_email}",
        "```",
        "",
        "## 5. Verify health & HTTPS",
        "```bash",
        f"{out_dir / 'verify_stack.sh'}",
        "```",
        "",
        "## 6. Back up regularly",
        "```bash",
        "python3 deploy/recovery.py backup --standalone \\",
        f"  {out_dir} /path/to/data/collection ./backups/cueporch-$(date +%Y%m%d-%H%M%S) \\",
        "  --database /path/to/data/institution.sqlite --keep 7",
        "```",
    ])
    return "\n".join(lines) + "\n"


def write_bundle(cfg: dict[str, object], *, force: bool = False) -> dict[str, Path]:
    out_dir = Path(cfg["output_dir"])
    out_dir.mkdir(parents=True, exist_ok=True)
    compose_file = Path(__file__).resolve().parent / "compose.server.yml"

    planned: dict[str, tuple[str, int]] = {
        ".env": (_render_env(cfg), 0o600),
        "Caddyfile": (_render_caddyfile(cfg), 0o644),
        "compose.override.yml": (_render_compose_override(cfg), 0o644),
        "verify_stack.sh": (_render_verify_script(cfg), 0o755),
        "NEXT_STEPS.md": (_render_next_steps(cfg, compose_file), 0o644),
    }
    if cfg["track"] == "vps":
        planned["firewall-checklist.txt"] = (_render_firewall_checklist(cfg), 0o644)

    if not force:
        existing = [name for name in planned if (out_dir / name).exists()]
        if existing:
            raise FileExistsError(
                f"Refusing to overwrite existing files in {out_dir}: {', '.join(existing)} (pass --force to overwrite)."
            )

    written: dict[str, Path] = {}
    for name, (content, mode) in planned.items():
        path = out_dir / name
        path.write_bytes(content.encode("utf-8"))
        try:
            os.chmod(path, mode)
        except OSError:
            pass
        written[name] = path
    return written


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--track", choices=SUPPORTED_TRACKS, help="Deployment track: vps or tailscale")
    parser.add_argument("--mode", choices=SUPPORTED_MODES, help="Media mode: standalone or full")
    parser.add_argument("--domain", help="Public domain (vps) or Tailscale MagicDNS hostname (tailscale)")
    parser.add_argument("--peertube-domain", help="PeerTube hostname for full mode")
    parser.add_argument("--institution", default=None, help="Institution / station display name")
    parser.add_argument("--owner-email", default=None, help="Initial Workspace Owner email for NEXT_STEPS.md")
    parser.add_argument("--owner-name", default=None, help="Initial Workspace Owner display name")
    parser.add_argument("--image-tag", default=DEFAULT_IMAGE_TAG, help=f"CuePorch image tag (default: {DEFAULT_IMAGE_TAG})")
    parser.add_argument("--port", type=int, default=19001, help="CuePorch loopback port (default: 19001)")
    parser.add_argument("--http-port", type=int, default=19000, help="PeerTube loopback port (default: 19000)")
    parser.add_argument("--rtmp-port", type=int, default=11935, help="PeerTube RTMP port (default: 11935)")
    parser.add_argument("--smtp-host", default=None, help="Optional SMTP server hostname")
    parser.add_argument("--smtp-port", type=int, default=None, help="Optional SMTP port (default: 587)")
    parser.add_argument("--smtp-tls-mode", choices=SMTP_TLS_MODES, default=None, help="Optional SMTP TLS mode")
    parser.add_argument("--smtp-from", default=None, help="Optional SMTP From address")
    parser.add_argument("--smtp-user", default=None, help="Optional SMTP username")
    parser.add_argument("--smtp-password", default=None, help="Optional SMTP password")
    parser.add_argument("--output-dir", default="cueporch-deploy", help="Directory for generated configuration files")
    parser.add_argument("--non-interactive", action="store_true", help="Fail instead of prompting for missing options")
    parser.add_argument("--force", action="store_true", help="Overwrite existing generated files in output-dir")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        cfg = _collect_config(args)
        written = write_bundle(cfg, force=args.force)
    except (ValueError, FileExistsError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    print(f"Generated CuePorch ({cfg['track']} / {cfg['mode']}) configuration in {cfg['output_dir']}:")
    for name in written:
        print(f"  - {name}")
    print(f"\nNext: review {Path(cfg['output_dir']) / 'NEXT_STEPS.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
