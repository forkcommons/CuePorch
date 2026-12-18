"""Deterministic, anonymous, mechanical release gate for a published CuePorch release.

Exit 0 when every gate passes, exit 1 otherwise.  Nothing here sends credentials:
every request is anonymous, so the result matches what a stranger would see.

Gates
  1. release   - GitHub Release assets + SHA256SUMS.txt: HTTP 200, byte counts, SHA-256.
  2. ghcr      - anonymous GHCR pull of <version> and latest (single manifest or image index).
  3. receipts  - signed-acceptance.json / hosted-roles-recovery.json hashes equal published
                 .exe / .deb; macOS cutover receipt hash vs published .pkg (flag if different).
  4. acceptance- the exact commit the tag points at has a successful Acceptance CI run.
  5. leftovers - no *-signed-* releases/tags and no *-rc.* tags for the version.
"""

import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_REPO = "forkcommons/CuePorch"
DEFAULT_IMAGE = "forkcommons/cueporch"
ACCEPTANCE_WORKFLOW = "acceptance.yml"
SIGNED_RECEIPT = "signed-acceptance.json"
HOSTED_RECEIPT = "hosted-roles-recovery.json"
MANIFEST_ACCEPT = ", ".join((
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
))
INDEX_TYPES = {"application/vnd.oci.image.index.v1+json",
               "application/vnd.docker.distribution.manifest.list.v2+json"}
HEX64 = re.compile(r"[0-9a-f]{64}")


def asset_names(version):
    """Exact platform asset names, keyed by role (matches native.yml / packaging)."""
    return {
        "windows": f"CuePorch-{version}-Windows-x64-Setup.exe",
        "macos": f"CuePorch-{version}-macOS-arm64.pkg",
        "linux": f"cueporch_{version}_amd64.deb",
    }


# ---------------------------------------------------------------- transport

class Response:
    def __init__(self, status, headers=None, chunks=()):
        self.status = status
        self.headers = {k.lower(): v for k, v in (headers or {}).items()}
        self._chunks = chunks

    def chunks(self):
        return iter(self._chunks)

    def read(self):
        return b"".join(self.chunks())

    def json(self):
        return json.loads(self.read().decode("utf8"))


class UrllibTransport:
    """Real anonymous transport.  Never adds an Authorization header on its own."""

    def __init__(self, timeout=120):
        self.timeout = timeout

    def request(self, url, headers=None):
        headers = {"User-Agent": "cueporch-verify-release", **(headers or {})}
        req = urllib.request.Request(url, headers=headers)
        try:
            raw = urllib.request.urlopen(req, timeout=self.timeout)
        except urllib.error.HTTPError as error:
            return Response(error.code, dict(error.headers), [error.read()])
        except (urllib.error.URLError, OSError, TimeoutError):
            return Response(0, {}, [])
        return Response(raw.status, dict(raw.headers), self._iter(raw))

    @staticmethod
    def _iter(raw):
        with raw:
            while True:
                chunk = raw.read(1 << 20)
                if not chunk:
                    return
                yield chunk


def run_git(git_dir, *args):
    return subprocess.run(["git", "--git-dir", str(git_dir), *args], capture_output=True,
                          text=True, encoding="utf8", check=True).stdout


# ---------------------------------------------------------------- report

class Report:
    def __init__(self):
        self.checks = []
        self.flags = {}

    def add(self, gate, name, ok, detail="", warning=False):
        self.checks.append({"gate": gate, "name": name, "ok": bool(ok), "detail": detail,
                            "warning": bool(warning)})
        return bool(ok)

    @property
    def ok(self):
        return bool(self.checks) and all(c["ok"] for c in self.checks)

    def as_dict(self, repo, version, tag):
        return {"ok": self.ok, "repo": repo, "version": version, "tag": tag,
                "flags": self.flags, "checks": self.checks}

    def render(self):
        lines = []
        for c in self.checks:
            mark = "PASS" if c["ok"] else "FAIL"
            if c["ok"] and c["warning"]:
                mark = "WARN"
            lines.append(f"[{mark}] {c['gate']}: {c['name']}" + (f" - {c['detail']}" if c["detail"] else ""))
        for key, value in self.flags.items():
            lines.append(f"FLAG {key}: {json.dumps(value)}")
        lines.append("RESULT: " + ("PASS" if self.ok else "FAIL"))
        return "\n".join(lines)


# ---------------------------------------------------------------- helpers

def get_json(transport, url, headers=None):
    response = transport.request(url, headers)
    if response.status != 200:
        response.read()
        return None, response.status
    try:
        return response.json(), 200
    except ValueError:
        return None, "invalid-json"


def paged(transport, url):
    """Yield every item of a paginated GitHub list endpoint; returns (items, error)."""
    items, page = [], 1
    while True:
        sep = "&" if "?" in url else "?"
        data, status = get_json(transport, f"{url}{sep}per_page=100&page={page}")
        if status != 200 or not isinstance(data, list):
            return items, f"HTTP {status}"
        items.extend(data)
        if len(data) < 100:
            return items, None
        page += 1


def stream_digest(response):
    digest, count = hashlib.sha256(), 0
    for chunk in response.chunks():
        digest.update(chunk)
        count += len(chunk)
    return digest.hexdigest(), count


def parse_sums(text):
    """sha256sum text format: '<64 hex>  <name>' per line.  Returns (dict, bad_lines)."""
    sums, bad = {}, []
    for line in text.splitlines():
        if not line.strip():
            continue
        match = re.fullmatch(r"([0-9a-f]{64})  (\S.*)", line)
        if not match or match.group(2) in sums:
            bad.append(line)
        else:
            sums[match.group(2)] = match.group(1)
    return sums, bad


# ---------------------------------------------------------------- gates

def gate_release(report, transport, repo, version, tag):
    """Gate 1.  Returns (published sha256 by asset name, release json or None)."""
    gate = "release"
    release, status = get_json(transport, f"https://api.github.com/repos/{repo}/releases/tags/{tag}")
    if not report.add(gate, f"release metadata for {tag}", release is not None, f"HTTP {status}"):
        return {}, None
    report.add(gate, "release is published (not draft/prerelease)",
               not release.get("draft") and not release.get("prerelease"),
               f"draft={release.get('draft')} prerelease={release.get('prerelease')}")
    expected = asset_names(version)
    wanted = [*expected.values(), "SHA256SUMS.txt"]
    assets = {a["name"]: a for a in release.get("assets", [])}
    for name in wanted:
        report.add(gate, f"asset listed: {name}", name in assets)
    extra = sorted(set(assets) - set(wanted))
    if extra:
        report.add(gate, "no unexpected assets", False, ", ".join(extra))

    measured, sums_text = {}, None
    for name in wanted:
        asset = assets.get(name)
        if not asset:
            continue
        response = transport.request(asset["browser_download_url"])
        if not report.add(gate, f"download {name} HTTP 200", response.status == 200, f"HTTP {response.status}"):
            response.read()
            continue
        if name == "SHA256SUMS.txt":
            body = response.read()
            sums_text, size, digest = body.decode("utf8", "replace"), len(body), None
        else:
            digest, size = stream_digest(response)
            measured[name] = digest
        declared = response.headers.get("content-length")
        try:
            declared_length = int(declared) if declared is not None else None
        except (TypeError, ValueError):
            declared_length = None
        report.add(gate, f"byte count {name}", size == asset.get("size") and
                   (declared is None or declared_length == size),
                   f"downloaded={size} api={asset.get('size')} content-length={declared}")

    if sums_text is not None:
        sums, bad = parse_sums(sums_text)
        report.add(gate, "SHA256SUMS.txt format", not bad and sums, f"bad lines: {bad}" if bad else "")
        report.add(gate, "SHA256SUMS.txt lists exactly the platform assets", set(sums) == set(expected.values()),
                   f"listed={sorted(sums)}")
        for name in expected.values():
            if name in measured:
                report.add(gate, f"sha256 {name}", sums.get(name) == measured[name],
                           f"sums={sums.get(name)} actual={measured[name]}")
    return measured, release


def gate_ghcr(report, transport, image, version, require_arches):
    gate = "ghcr"
    image = image.lower()
    token_url = "https://ghcr.io/token?" + urllib.parse.urlencode(
        {"scope": f"repository:{image}:pull", "service": "ghcr.io"}, safe=":/")
    data, status = get_json(transport, token_url)
    token = (data or {}).get("token") or (data or {}).get("access_token") if isinstance(data, dict) else None
    if not report.add(gate, "anonymous bearer token", bool(token), f"HTTP {status}"):
        return
    auth = {"Authorization": f"Bearer {token}"}
    base = f"https://ghcr.io/v2/{image}"

    def manifest(ref):
        resp = transport.request(f"{base}/manifests/{ref}", {**auth, "Accept": MANIFEST_ACCEPT})
        if resp.status != 200:
            resp.read()
            return None, resp.status
        try:
            return resp.json(), 200
        except ValueError:
            return None, "invalid-json"

    for ref in (version, "latest"):
        doc, status = manifest(ref)
        if not report.add(gate, f"manifest {ref} HTTP 200", doc is not None, f"HTTP {status}"):
            continue
        arches = set()
        if doc.get("mediaType") in INDEX_TYPES or "manifests" in doc:
            children = doc.get("manifests") or []
            report.add(gate, f"{ref} index has manifests", bool(children))
            for child in children:
                plat = child.get("platform") or {}
                if plat.get("os") == "unknown" or plat.get("architecture") == "unknown":
                    continue  # buildx attestation entries
                sub, sub_status = manifest(child.get("digest", ""))
                report.add(gate, f"{ref} child {plat.get('os')}/{plat.get('architecture')} manifest",
                           sub is not None, f"HTTP {sub_status}")
                if sub is not None:
                    arches.add(plat.get("architecture"))
        else:
            ok = bool(doc.get("layers")) and bool((doc.get("config") or {}).get("digest"))
            report.add(gate, f"{ref} single manifest well-formed", ok)
            if ok and require_arches:
                resp = transport.request(f"{base}/blobs/{doc['config']['digest']}", auth)
                config = {}
                if resp.status == 200:
                    try:
                        loaded = resp.json()
                    except ValueError:
                        loaded = None
                    if isinstance(loaded, dict):
                        config = loaded
                else:
                    resp.read()
                arches.add(config.get("architecture"))
        if require_arches:
            missing = sorted(set(require_arches) - arches)
            report.add(gate, f"{ref} has required architectures {','.join(require_arches)}", not missing,
                       f"found={sorted(a for a in arches if a)} missing={missing}")


def load_receipt(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf8")), None
    except (OSError, ValueError) as error:
        return None, str(error)


def receipt_hash(doc, *keys):
    if not isinstance(doc, dict):
        return None
    for key in keys:
        value = doc.get(key)
        if isinstance(value, str):
            return value.lower()
    return None


def macos_receipt_hash(doc):
    """Return (digest, conflict_detail) from a dict or list-of-dict macOS receipt."""
    if isinstance(doc, dict):
        return receipt_hash(doc, "installer_sha256", "package_sha256", "sha256"), None
    if not isinstance(doc, list):
        return None, None
    digests = set()
    for entry in doc:
        if isinstance(entry, dict):
            value = receipt_hash(entry, "installer_sha256", "package_sha256", "sha256")
            if value is not None:
                digests.add(value)
    if len(digests) > 1:
        return None, ", ".join(sorted(digests))
    return (next(iter(digests)) if digests else None), None


def gate_receipts(report, measured, version, receipts_dir, macos_receipt, strict_macos):
    gate = "receipts"
    names = asset_names(version)
    for role, filename, keys in (("windows", SIGNED_RECEIPT, ("package_sha256", "installer_sha256")),
                                 ("linux", HOSTED_RECEIPT, ("installer_sha256", "package_sha256"))):
        asset = names[role]
        doc, error = load_receipt(Path(receipts_dir) / filename) if receipts_dir else (None, "no --receipts-dir")
        if not report.add(gate, f"{filename} readable", doc is not None, error or ""):
            continue
        if not report.add(gate, f"{filename} is a JSON object", isinstance(doc, dict),
                          f"got {type(doc).__name__}"):
            continue
        digest = receipt_hash(doc, *keys)
        report.add(gate, f"{filename} has a SHA-256", bool(digest and HEX64.fullmatch(digest)), str(digest))
        published = measured.get(asset)
        report.add(gate, f"{filename} hash == published {asset}", bool(published and digest == published),
                   f"receipt={digest} published={published}")
        named = doc.get("installer_name")
        if named is not None:
            report.add(gate, f"{filename} installer_name == {asset}", named == asset, f"installer_name={named}")

    if macos_receipt is None:
        report.flags["macos_cutover_checked"] = False
        return
    doc, error = load_receipt(macos_receipt)
    if not report.add(gate, "macOS cutover receipt readable", doc is not None, error or ""):
        return
    digest, conflict = macos_receipt_hash(doc)
    if conflict:
        report.add(gate, "macOS cutover receipt has a single installer_sha256", False,
                   f"conflicting hashes: {conflict}")
    valid_digest = bool(digest and HEX64.fullmatch(digest))
    published = measured.get(names["macos"])
    report.add(gate, "macOS cutover receipt has a SHA-256", valid_digest, str(digest))
    report.flags["macos_cutover_checked"] = True
    if valid_digest and published:
        equal = digest == published
        report.flags["macos_cutover_unsigned_dev"] = not equal
        if equal:
            report.add(gate, "macOS cutover receipt hash == published .pkg", True)
        else:
            report.flags["macos_cutover_receipt_sha256"] = digest
            report.flags["macos_published_sha256"] = published
            report.add(gate, "macOS cutover receipt hash differs from published signed .pkg "
                       "(macos_cutover_unsigned_dev: true)", not strict_macos,
                       f"receipt={digest} published={published}", warning=True)


def resolve_tag_commit(transport, repo, tag):
    base = f"https://api.github.com/repos/{repo}/git"
    ref, status = get_json(transport, f"{base}/ref/tags/{urllib.parse.quote(tag)}")
    if ref is None:
        return None, f"ref HTTP {status}"
    obj = ref.get("object") or {}
    for _ in range(5):  # annotated tags may nest
        if obj.get("type") == "commit":
            return obj.get("sha"), None
        if obj.get("type") != "tag":
            break
        tag_doc, status = get_json(transport, f"{base}/tags/{obj.get('sha')}")
        if tag_doc is None:
            return None, f"tag object HTTP {status}"
        obj = tag_doc.get("object") or {}
    return None, f"unsupported tag object {obj.get('type')}"


def gate_acceptance(report, transport, repo, tag, commit_override=None):
    gate = "acceptance"
    sha, error = (commit_override, None) if commit_override else resolve_tag_commit(transport, repo, tag)
    if not report.add(gate, f"tag {tag} resolves to a commit", bool(sha and re.fullmatch(r"[0-9a-f]{40}", sha)),
                      error or str(sha)):
        return
    report.flags["tag_commit"] = sha
    url = (f"https://api.github.com/repos/{repo}/actions/workflows/{ACCEPTANCE_WORKFLOW}/runs?"
           + urllib.parse.urlencode({"head_sha": sha, "per_page": 100}))
    data, status = get_json(transport, url)
    if data is None:
        report.add(gate, "Acceptance workflow runs readable", False, f"HTTP {status}")
        return
    runs = [r for r in data.get("workflow_runs", []) if r.get("head_sha") == sha]
    good = [r for r in runs if r.get("status") == "completed" and r.get("conclusion") == "success"]
    report.add(gate, f"successful Acceptance run for exact commit {sha[:12]}", bool(good),
               f"runs={[(r.get('id'), r.get('status'), r.get('conclusion')) for r in runs]}"
               if not good else f"run {good[0].get('id')}")


def is_leftover(name, version):
    """True for *-signed-* names, or *-rc.* names that belong to this version."""
    if "-signed-" in name:
        return re.search(rf"(?<![0-9.]){re.escape(version)}-signed-", name) is not None
    return "-rc." in name and re.search(rf"(?<![0-9.]){re.escape(version)}-rc\.", name) is not None


def gate_leftovers(report, transport, repo, version, git_dir, git_runner):
    gate = "leftovers"
    report.flags["draft_releases_invisible_anonymously"] = True
    releases, error = paged(transport, f"https://api.github.com/repos/{repo}/releases")
    if report.add(gate, "releases listable", error is None, error or ""):
        bad = sorted({r.get("tag_name") or r.get("name") or "?" for r in releases
                      if is_leftover(r.get("tag_name") or "", version)
                      or is_leftover(r.get("name") or "", version)})
        report.add(gate, "no leftover -signed- / -rc. releases", not bad, ", ".join(bad))
    tags, error = paged(transport, f"https://api.github.com/repos/{repo}/tags")
    if report.add(gate, "tags listable", error is None, error or ""):
        bad = sorted(t.get("name", "?") for t in tags if is_leftover(t.get("name", ""), version))
        report.add(gate, "no leftover -signed- / -rc. remote tags", not bad, ", ".join(bad))
    if git_dir:
        try:
            out = git_runner(git_dir, "for-each-ref", "--format=%(refname:short)", "refs/tags")
        except (OSError, subprocess.CalledProcessError) as exc:
            report.add(gate, "local tags listable", False, str(exc))
            return
        bad = sorted(n for n in out.split() if is_leftover(n, version))
        report.add(gate, "no leftover -signed- / -rc. local tags", not bad, ", ".join(bad))


# ---------------------------------------------------------------- driver

def verify(repo, version, tag, image=DEFAULT_IMAGE, receipts_dir=None, macos_receipt=None, require_arches=(),
           git_dir=None, strict_macos=False, acceptance_commit=None, skip=(), transport=None, git_runner=run_git):
    transport = transport or UrllibTransport()
    report = Report()
    measured = {}
    if "release" not in skip:
        measured, _ = gate_release(report, transport, repo, version, tag)
    if "ghcr" not in skip:
        gate_ghcr(report, transport, image, version, list(require_arches))
    if "receipts" not in skip:
        gate_receipts(report, measured, version, receipts_dir, macos_receipt, strict_macos)
    if "acceptance" not in skip:
        gate_acceptance(report, transport, repo, tag, acceptance_commit)
    if "leftovers" not in skip:
        gate_leftovers(report, transport, repo, version, git_dir, git_runner)
    return report


def build_parser():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--repo", default=DEFAULT_REPO, help="GitHub owner/name (default %(default)s)")
    p.add_argument("--version", required=True, help="Release version without the leading v, e.g. 0.7.0")
    p.add_argument("--tag", help="Release tag (default v<version>)")
    p.add_argument("--image", default=DEFAULT_IMAGE, help="GHCR repository path (default %(default)s)")
    p.add_argument("--receipts-dir", type=Path, help=f"Directory holding {SIGNED_RECEIPT} and {HOSTED_RECEIPT}")
    p.add_argument("--macos-receipt", type=Path, help="macOS cutover receipt JSON (installed-tests.json)")
    p.add_argument("--strict-macos", action="store_true", help="Fail instead of warn when the macOS receipt hash differs")
    p.add_argument("--require-arches", default="", help="Comma-separated image architectures, e.g. amd64,arm64")
    p.add_argument("--git-dir", type=Path, help="Also check this local git dir for leftover tags")
    p.add_argument("--acceptance-commit", help="Override the commit resolved from the tag (40 hex)")
    p.add_argument("--skip", default="", help="Comma-separated gates to skip: release,ghcr,receipts,acceptance,leftovers")
    p.add_argument("--json", action="store_true", help="Print a JSON report instead of text")
    return p


def main(argv=None, transport=None, git_runner=run_git, out=None):
    out = out or sys.stdout
    args = build_parser().parse_args(argv)
    if not re.fullmatch(r"\d+\.\d+\.\d+", args.version):
        build_parser().error("--version must look like 0.7.0")
    tag = args.tag or f"v{args.version}"
    skip = {s for s in args.skip.split(",") if s}
    unknown = skip - {"release", "ghcr", "receipts", "acceptance", "leftovers"}
    if unknown:
        build_parser().error(f"unknown gate(s) in --skip: {sorted(unknown)}")
    arches = tuple(a for a in args.require_arches.split(",") if a)
    report = verify(args.repo, args.version, tag, args.image, args.receipts_dir, args.macos_receipt, arches,
                    args.git_dir, args.strict_macos, args.acceptance_commit, skip, transport, git_runner)
    if skip:
        report.flags["skipped_gates"] = sorted(skip)
    print(json.dumps(report.as_dict(args.repo, args.version, tag), indent=2) if args.json else report.render(),
          file=out)
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
