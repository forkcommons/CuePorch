"""Verify M3 container packaging: .dockerignore, Dockerfile, entrypoint, compose and GHCR workflow."""

import fnmatch
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _read(rel):
    return (ROOT / rel).read_text(encoding="utf-8")


def _dockerignore_rules():
    rules = []
    for raw in _read(".dockerignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        negated = line.startswith("!")
        pattern = line[1:] if negated else line
        if pattern.startswith("./"):
            pattern = pattern[2:]
        pattern = pattern.rstrip("/")
        if pattern:
            rules.append((negated, pattern))
    return rules


def _dockerignored(path):
    parts = path.split("/")
    candidates = {path}
    for index in range(1, len(parts)):
        candidates.add("/".join(parts[:index]))
    ignored = False
    for negated, pattern in _dockerignore_rules():
        matched = any(
            fnmatch.fnmatchcase(candidate, pattern)
            or fnmatch.fnmatchcase(candidate, "**/" + pattern)
            for candidate in candidates
        )
        if not matched and pattern.startswith("**/"):
            bare = pattern[3:]
            matched = any(fnmatch.fnmatchcase(candidate, bare) for candidate in candidates)
        if matched:
            ignored = not negated
    return ignored


def test_dockerignore_excludes_local_and_ci_noise():
    excluded = [
        ".git/config",
        ".venv/pyvenv.cfg",
        ".pytest_cache/v/cache/nodeids",
        ".impeccable/notes.md",
        "node_modules/pkg/index.js",
        "ui/node_modules/typescript/package.json",
        "__pycache__/institution.cpython-313.pyc",
        "templates/__pycache__/x.pyc",
        "build/output.txt",
        "dist/bundle.js",
        "institution.sqlite",
        "institution.sqlite-wal",
        ".github/workflows/container.yml",
        "acceptance/test_container_packaging.py",
    ]
    missing = [path for path in excluded if not _dockerignored(path)]
    assert not missing, f".dockerignore should exclude: {missing}"


def test_dockerignore_keeps_runtime_build_inputs():
    kept = [
        "institution.py",
        "network_runtime.py",
        "requirements.txt",
        "deploy/Dockerfile",
        "deploy/docker-entrypoint.sh",
        "deploy/compose.server.yml",
        "ui/package.json",
        "ui/package-lock.json",
        "ui/tsconfig.json",
        "ui/build_vendor.mjs",
        "ui/embed_player.ts",
        "static/cueporch.css",
        "static/ui/console.js",
        "static/vendor/player-classic.js",
        "integrations/wordpress/editor-picker.ts",
        "templates/console.html",
        "docs/assets/fonts/source-sans-3-latin-700-normal.woff2",
        "docs/assets/fonts/dm-serif-text-latin-400-normal.woff2",
    ]
    dropped = [path for path in kept if _dockerignored(path)]
    assert not dropped, f".dockerignore must keep build/runtime inputs: {dropped}"


def test_container_packaging_files_use_lf_line_endings():
    for rel in (
        "deploy/docker-entrypoint.sh",
        "deploy/Dockerfile",
        "deploy/compose.server.yml",
        "deploy/Caddyfile.docker.example",
        "deploy/setup-server.sh",
        "deploy/setup_wizard.py",
        "deploy/test_smtp.py",
        ".dockerignore",
        ".github/workflows/container.yml",
    ):
        data = (ROOT / rel).read_bytes()
        assert b"\r" not in data, f"{rel} contains CR line endings; Linux containers require LF"
        assert b"\n" in data


def test_gitattributes_enforces_lf_for_container_files():
    attributes = _read(".gitattributes")
    entries = {
        line.split()[0]: line.split()[1:]
        for line in (part.strip() for part in attributes.splitlines())
        if line and not line.startswith("#")
    }
    for path in ("deploy/*.sh", "deploy/Dockerfile"):
        tokens = entries.get(path, [])
        assert "text" in tokens and "eol=lf" in tokens, f".gitattributes must force LF for {path}"


def test_dockerfile_builds_python_dependencies_in_builder_stage():
    dockerfile = _read("deploy/Dockerfile")
    assert dockerfile.startswith("# syntax=docker/dockerfile:1\n")
    stages = re.split(r"(?m)^FROM\s+", dockerfile)[1:]
    assert len(stages) >= 3, "expected UI, Python dependency and runtime stages"

    ui_stage = next(stage for stage in stages if "AS ui-builder" in stage)
    deps_stage = next(stage for stage in stages if "AS python-deps" in stage)
    assert "FROM node:22-bookworm-slim AS ui-builder" in "FROM " + ui_stage
    assert "FROM python:3.13-slim-bookworm AS python-deps" in "FROM " + deps_stage

    assert "npm ci" in ui_stage and "npm run build" in ui_stage
    assert "COPY requirements.txt ./" in deps_stage
    for package in (
        "build-essential",
        "pkg-config",
        "libxml2-dev",
        "libxslt1-dev",
        "libxmlsec1-dev",
        "libxmlsec1-openssl",
    ):
        assert package in deps_stage, f"python-deps stage missing build package {package}"
    assert "python -m venv /opt/venv" in deps_stage
    assert "pip install" in deps_stage and "-r requirements.txt" in deps_stage
    assert "COPY --from=python-deps /opt/venv /opt/venv" in dockerfile


def test_dockerfile_runtime_is_non_root_and_healthchecked():
    dockerfile = _read("deploy/Dockerfile")
    assert "FROM python:3.13-slim-bookworm AS runtime" in dockerfile
    runtime = dockerfile.split("FROM python:3.13-slim-bookworm AS runtime", 1)[1]

    assert "useradd" in runtime and "cueporch" in runtime
    user_lines = [line.strip() for line in runtime.splitlines() if line.strip().startswith("USER ")]
    assert user_lines and user_lines[-1] == "USER cueporch"
    assert "COPY --from=python-deps /opt/venv /opt/venv" in runtime
    assert "COPY --from=ui-builder /build/static ./static" in runtime
    assert "COPY --from=ui-builder /build/integrations ./integrations" in runtime
    assert "chmod +x /app/deploy/docker-entrypoint.sh" in runtime
    assert 'VOLUME ["/data"]' in runtime
    assert "EXPOSE 19001" in runtime

    assert "HEALTHCHECK" in runtime
    assert "/healthz" in runtime
    assert "curl -fsS" in runtime
    assert "${CUEPORCH_PORT:-19001}" in runtime
    assert 'ENTRYPOINT ["/app/deploy/docker-entrypoint.sh"]' in runtime

    for package in ("ffmpeg", "libxml2", "libxslt1.1", "libxmlsec1", "libxmlsec1-openssl", "curl", "ca-certificates"):
        assert package in runtime
    assert "CUEPORCH_BIND_HOST=0.0.0.0" in runtime
    assert "CUEPORCH_PORT=19001" in runtime
    assert "CUEPORCH_DATA_DIR=/data" in runtime
    assert 'PATH="/opt/venv/bin:${PATH}"' in runtime


def test_entrypoint_aligns_with_dockerfile_and_institution_cli():
    entrypoint = _read("deploy/docker-entrypoint.sh")
    assert entrypoint.startswith("#!/bin/sh\n")
    assert "set -eu" in entrypoint
    assert 'DATA_DIR="${CUEPORCH_DATA_DIR:-/data}"' in entrypoint
    assert 'COLLECTION_DIR="${DATA_DIR}/collection"' in entrypoint
    assert 'DB_PATH="${DATA_DIR}/institution.sqlite"' in entrypoint
    assert "CUEPORCH_OPERATOR_KEY" in entrypoint
    assert 'mkdir -p "${COLLECTION_DIR}/objects"' in entrypoint
    assert "manifest.json" in entrypoint
    assert '"schema": 1' in entrypoint and '"works": []' in entrypoint
    assert "exec python /app/institution.py" in entrypoint
    assert '--host "${CUEPORCH_BIND_HOST:-0.0.0.0}"' in entrypoint
    assert '--port "${CUEPORCH_PORT:-19001}"' in entrypoint
    assert '"${COLLECTION_DIR}"' in entrypoint
    assert '"${DB_PATH}"' in entrypoint
    assert '"${INSTITUTION}"' in entrypoint

    institution = _read("institution.py")
    for pattern in (
        r'add_argument\("collection"',
        r'add_argument\("database"',
        r'add_argument\("institution"',
        r'add_argument\(\s*"--host"',
        r'add_argument\("--port"',
        r'@app\.get\("/healthz"\)',
        r'@app\.get\("/ready"\)',
    ):
        assert re.search(pattern, institution), f"institution.py missing {pattern}"


def test_compose_supports_published_image_and_local_build():
    compose = _read("deploy/compose.server.yml")
    assert "image: ghcr.io/forkcommons/cueporch:${CUEPORCH_IMAGE_TAG:-1.0.0}" in compose
    assert "build:\n      context: ..\n      dockerfile: deploy/Dockerfile" in compose
    assert "platform:" not in compose, "Compose should let Docker select the host architecture"
    assert "cueporch_data:/data" in compose
    assert "curl -fsS http://127.0.0.1:19001/ready" in compose
    assert "CUEPORCH_OPERATOR_KEY: ${CUEPORCH_OPERATOR_KEY:?set 24+ char operator key}" in compose
    for service in ("cueporch:", "caddy:", "postgres:", "redis:", "peertube:", "coturn:"):
        assert service in compose
    assert "${CUEPORCH_CADDYFILE:-./Caddyfile.docker.example}:/etc/caddy/Caddyfile:ro" in compose
    assert "./Caddyfile.example:/etc/caddy/Caddyfile:ro" not in compose

    docker_caddyfile = _read("deploy/Caddyfile.docker.example")
    assert "reverse_proxy cueporch:19001" in docker_caddyfile
    assert "reverse_proxy peertube:9000" in docker_caddyfile
    assert "127.0.0.1:19001" not in docker_caddyfile
    assert "127.0.0.1:19000" not in docker_caddyfile


def test_container_workflow_triggers_and_permissions():
    workflow = _read(".github/workflows/container.yml")
    assert "\t" not in workflow
    on_block = workflow.split("\npermissions:", 1)[0]
    assert re.search(r"(?m)^on:\s*$", on_block)
    assert re.search(r"(?m)^  push:\s*$", on_block)
    assert re.search(r"(?m)^    tags:\s*$", on_block)
    assert re.search(r'(?m)^      - "v\*"$', on_block)
    assert re.search(r"(?m)^  pull_request:\s*$", on_block)
    assert re.search(r"(?m)^  workflow_dispatch:\s*$", on_block)
    assert re.search(r"(?m)^      push:\s*$", on_block)
    assert re.search(r"(?m)^        type: boolean\s*$", on_block)
    assert re.search(r"(?m)^        default: false\s*$", on_block)
    for path in (
        "deploy/**",
        ".dockerignore",
        "requirements.txt",
        "ui/package*.json",
        ".github/workflows/container.yml",
    ):
        assert f'      - "{path}"' in on_block

    assert re.search(r"(?m)^permissions:\s*$", workflow)
    assert re.search(r"(?m)^  contents: read\s*$", workflow)
    assert re.search(r"(?m)^  packages: write\s*$", workflow)


def test_container_workflow_builds_and_pushes_with_ghcr_metadata():
    workflow = _read(".github/workflows/container.yml")
    assert "docker/setup-buildx-action@" in workflow
    assert "docker/login-action@" in workflow
    assert "docker/metadata-action@" in workflow
    assert "images: ghcr.io/forkcommons/cueporch" in workflow
    assert "type=semver,pattern={{version}}" in workflow
    assert "type=sha,format=short,prefix=sha-" in workflow
    assert "refs/tags/v*" in workflow
    assert "INPUT_PUSH: ${{ inputs.push }}" in workflow
    assert "if: steps.publish.outputs.enabled == 'true'" in workflow
    assert "docker/build-push-action@" in workflow
    for setting in (
        "context: .",
        "file: deploy/Dockerfile",
        "platforms: ${{ matrix.platform }}",
        "cache-from: type=gha",
        "cache-to: type=gha,mode=max",
        "provenance:",
        "sbom:",
        "push: false",
        "load: true",
        "outputs: type=image,name=ghcr.io/forkcommons/cueporch,push-by-digest=true,name-canonical=true,push=true",
    ):
        assert setting in workflow, f"container workflow missing {setting}"

    uses = re.findall(r"(?m)^\s*-?\s*uses:\s*(\S+)", workflow)
    assert uses
    for ref in uses:
        assert re.match(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+@[A-Za-z0-9_.-]+$", ref), ref


def test_container_workflow_smoke_tests_health_and_ready():
    workflow = _read(".github/workflows/container.yml")
    assert "set -euo pipefail" in workflow
    assert "docker run -d" in workflow
    match = re.search(r'CUEPORCH_OPERATOR_KEY="([^"]+)"', workflow)
    assert match and len(match.group(1)) >= 24
    assert '-v "${volume}:/data"' in workflow
    assert "docker volume rm" in workflow
    assert "docker rm -f" in workflow
    assert "trap cleanup EXIT" in workflow
    assert "for endpoint in healthz ready; do" in workflow
    assert "http://127.0.0.1:19001/${endpoint}" in workflow
    assert '"${code}" == "200"' in workflow
    assert "docker logs" in workflow


def test_dockerfile_has_no_hardcoded_architecture_assumptions():
    dockerfile = _read("deploy/Dockerfile")
    lowered = dockerfile.lower()
    for architecture in ("amd64", "x86_64", "aarch64", "arm64"):
        assert architecture not in lowered, (
            f"deploy/Dockerfile must stay architecture-neutral; found {architecture}"
        )


def test_container_workflow_builds_native_amd64_and_arm64():
    workflow = _read(".github/workflows/container.yml")
    assert "runs-on: ${{ matrix.runner }}" in workflow
    assert "fail-fast: false" in workflow
    for platform, arch, runner in (
        ("linux/amd64", "amd64", "ubuntu-24.04"),
        ("linux/arm64", "arm64", "ubuntu-24.04-arm"),
    ):
        assert (
            f"          - platform: {platform}\n"
            f"            arch: {arch}\n"
            f"            runner: {runner}"
        ) in workflow
    assert workflow.count("platforms: ${{ matrix.platform }}") >= 2
    assert "push: false" in workflow
    assert "load: true" in workflow


def test_container_workflow_merges_and_verifies_multiarch_manifest():
    workflow = _read(".github/workflows/container.yml")
    assert "if: needs.build.outputs.publish == 'true'" in workflow
    assert "actions/upload-artifact@" in workflow
    assert "actions/download-artifact@" in workflow
    assert "name: digests-${{ matrix.arch }}" in workflow
    assert "pattern: digests-*" in workflow
    assert "merge-multiple: true" in workflow

    merge_block = workflow.split("\n  merge:\n", 1)[1]
    assert "images: ghcr.io/forkcommons/cueporch" in merge_block
    assert "type=semver,pattern={{version}}" in merge_block
    assert "type=raw,value=latest,enable=" in merge_block
    assert "docker buildx imagetools create" in merge_block
    assert "docker buildx imagetools inspect" in merge_block
    assert "for expected in linux/amd64 linux/arm64; do" in merge_block
