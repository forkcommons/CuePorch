"""Offline tests for the mechanical release gate (packaging/verify_release.py)."""

import copy
import hashlib
import io
import json
from pathlib import Path
import sys
import urllib.error

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "packaging"))
import verify_release as vr  # noqa: E402

REPO, VERSION, TAG = "forkcommons/CuePorch", "0.7.0", "v0.7.0"
COMMIT = "a" * 40
TAG_OBJECT = "b" * 40
API = f"https://api.github.com/repos/{REPO}"
GHCR = "https://ghcr.io/v2/forkcommons/cueporch"
TOKEN_URL = "https://ghcr.io/token?scope=repository:forkcommons/cueporch:pull&service=ghcr.io"
NAMES = vr.asset_names(VERSION)
BLOBS = {name: f"payload for {name}".encode() * 50 for name in NAMES.values()}
SHA = {name: hashlib.sha256(blob).hexdigest() for name, blob in BLOBS.items()}
SUMS = "".join(f"{SHA[n]}  {n}\n" for n in NAMES.values()).encode()


class FakeTransport:
    """Serves canned responses by URL (query ignored when no exact match) and records every request."""

    def __init__(self, routes):
        self.routes, self.log = routes, []

    def request(self, url, headers=None):
        self.log.append((url, dict(headers or {})))
        route = self.routes.get(url, self.routes.get(url.split("?")[0]))
        if route is None:
            return vr.Response(404, chunks=[b"{}"])
        if isinstance(route, vr.Response):
            return route
        status, body = route[0], route[1]
        extra = route[2] if len(route) > 2 else {}
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        # Two chunks so streaming digests are really exercised.
        half = len(body) // 2
        return vr.Response(status, {"content-length": str(len(body)), **extra}, [body[:half], body[half:]])


def json_asset(name, size=None):
    return {"name": name, "size": len(BLOBS[name]) if size is None else size,
            "browser_download_url": f"https://dl.example/{name}"}


def world():
    release = {"draft": False, "prerelease": False, "tag_name": TAG,
               "assets": [*(json_asset(n) for n in NAMES.values()),
                          {"name": "SHA256SUMS.txt", "size": len(SUMS),
                           "browser_download_url": "https://dl.example/SHA256SUMS.txt"}]}
    routes = {
        f"{API}/releases/tags/{TAG}": (200, release),
        "https://dl.example/SHA256SUMS.txt": (200, SUMS),
        TOKEN_URL: (200, {"token": "anon-token"}),
        f"{GHCR}/manifests/{VERSION}": (200, {"mediaType": "application/vnd.oci.image.manifest.v1+json",
                                              "config": {"digest": "sha256:cfg"}, "layers": [{"digest": "sha256:l"}]}),
        f"{GHCR}/manifests/latest": (200, {"mediaType": "application/vnd.oci.image.manifest.v1+json",
                                           "config": {"digest": "sha256:cfg"}, "layers": [{"digest": "sha256:l"}]}),
        f"{GHCR}/blobs/sha256:cfg": (200, {"architecture": "amd64"}),
        f"{API}/git/ref/tags/{TAG}": (200, {"object": {"type": "commit", "sha": COMMIT}}),
        f"{API}/actions/workflows/acceptance.yml/runs": (200, {"workflow_runs": [
            {"id": 7, "head_sha": COMMIT, "status": "completed", "conclusion": "success"}]}),
        f"{API}/releases": (200, [{"tag_name": TAG, "name": "CuePorch 0.7.0"}]),
        f"{API}/tags": (200, [{"name": TAG}, {"name": "v0.6.1"}, {"name": "cueporch-0.6.1-signed-abcdef123456"}]),
    }
    for name in NAMES.values():
        routes[f"https://dl.example/{name}"] = (200, BLOBS[name])
    return routes


def index(arches, extra=()):
    return {"mediaType": "application/vnd.oci.image.index.v1+json", "manifests": [
        *({"digest": f"sha256:{a}", "platform": {"os": "linux", "architecture": a}} for a in arches), *extra]}


def child_routes(*arches):
    return {f"{GHCR}/manifests/sha256:{a}": (200, {"layers": [{}], "config": {"digest": "sha256:c"}}) for a in arches}


@pytest.fixture
def receipts(tmp_path):
    (tmp_path / "signed-acceptance.json").write_text(json.dumps(
        {"package_sha256": SHA[NAMES["windows"]], "source_commit": COMMIT}))
    (tmp_path / "hosted-roles-recovery.json").write_text(json.dumps(
        {"installer_sha256": SHA[NAMES["linux"]], "installer_name": NAMES["linux"], "source_commit": COMMIT}))
    mac = tmp_path / "installed-tests.json"
    mac.write_text(json.dumps({"installer_sha256": SHA[NAMES["macos"]], "installer_name": NAMES["macos"]}))
    return tmp_path


def run(routes, receipts_dir=None, **kwargs):
    transport = FakeTransport(routes)
    report = vr.verify(REPO, VERSION, TAG, receipts_dir=receipts_dir, transport=transport, **kwargs)
    return report, transport


def failed(report):
    return [f"{c['gate']}: {c['name']}" for c in report.checks if not c["ok"]]


def only(gate, report):
    return [c for c in report.checks if c["gate"] == gate]


# ------------------------------------------------------------ happy path

def test_everything_passes_and_requests_are_anonymous(receipts):
    report, transport = run(world(), receipts, macos_receipt=receipts / "installed-tests.json")
    assert failed(report) == []
    assert report.ok
    assert report.flags["macos_cutover_unsigned_dev"] is False
    for url, headers in transport.log:
        if url.startswith(GHCR):
            assert headers["Authorization"] == "Bearer anon-token"  # the anonymous GHCR token only
        else:
            assert not {k.lower() for k in headers} & {"authorization", "cookie"}, url
    assert {c["gate"] for c in report.checks} == {"release", "ghcr", "receipts", "acceptance", "leftovers"}


def test_asset_names_match_published_v061_layout():
    assert vr.asset_names("0.6.1") == {
        "windows": "CuePorch-0.6.1-Windows-x64-Setup.exe",
        "macos": "CuePorch-0.6.1-macOS-arm64.pkg",
        "linux": "cueporch_0.6.1_amd64.deb"}


# ------------------------------------------------------------ transport

@pytest.mark.parametrize("error", [
    urllib.error.URLError("offline"),
    OSError("offline"),
    TimeoutError("timed out"),
])
def test_urllib_transport_network_error_returns_clean_response(monkeypatch, error):
    def boom(*args, **kwargs):
        raise error

    monkeypatch.setattr(vr.urllib.request, "urlopen", boom)
    response = vr.UrllibTransport(timeout=1).request("https://example.invalid/")
    assert response.status == 0
    assert response.read() == b""


def test_urllib_transport_network_error_produces_fail_report(monkeypatch):
    def boom(*args, **kwargs):
        raise urllib.error.URLError("offline")

    monkeypatch.setattr(vr.urllib.request, "urlopen", boom)
    report = vr.verify(REPO, VERSION, TAG, skip={"ghcr", "receipts", "acceptance", "leftovers"},
                       transport=vr.UrllibTransport(timeout=1))
    assert not report.ok
    assert "release: release metadata for v0.7.0" in failed(report)


# ------------------------------------------------------------ gate 1

def test_release_metadata_404_fails_fast():
    routes = world()
    routes[f"{API}/releases/tags/{TAG}"] = (404, {})
    report, _ = run(routes, skip={"ghcr", "receipts", "acceptance", "leftovers"})
    assert failed(report) == ["release: release metadata for v0.7.0"]


def test_draft_release_fails():
    routes = world()
    routes[f"{API}/releases/tags/{TAG}"][1]["draft"] = True
    assert "release: release is published (not draft/prerelease)" in failed(run(routes, skip={"ghcr", "receipts", "acceptance", "leftovers"})[0])


def test_missing_asset_fails():
    routes = world()
    release = routes[f"{API}/releases/tags/{TAG}"][1]
    release["assets"] = [a for a in release["assets"] if not a["name"].endswith(".deb")]
    bad = failed(run(routes, skip={"ghcr", "receipts", "acceptance", "leftovers"})[0])
    assert f"release: asset listed: {NAMES['linux']}" in bad


def test_unexpected_extra_asset_fails():
    routes = world()
    routes[f"{API}/releases/tags/{TAG}"][1]["assets"].append(
        {"name": "stray.zip", "size": 1, "browser_download_url": "https://dl.example/stray"})
    assert "release: no unexpected assets" in failed(run(routes, skip={"ghcr", "receipts", "acceptance", "leftovers"})[0])


def test_asset_download_non_200_fails():
    routes = world()
    routes[f"https://dl.example/{NAMES['windows']}"] = (403, {})
    bad = failed(run(routes, skip={"ghcr", "receipts", "acceptance", "leftovers"})[0])
    assert f"release: download {NAMES['windows']} HTTP 200" in bad


def test_byte_count_mismatch_against_api_size_fails():
    routes = world()
    name = NAMES["macos"]
    assets = routes[f"{API}/releases/tags/{TAG}"][1]["assets"]
    next(a for a in assets if a["name"] == name)["size"] += 1
    assert f"release: byte count {name}" in failed(run(routes, skip={"ghcr", "receipts", "acceptance", "leftovers"})[0])


def test_truncated_download_vs_content_length_fails():
    routes = world()
    name = NAMES["macos"]
    routes[f"https://dl.example/{name}"] = vr.Response(
        200, {"content-length": str(len(BLOBS[name]) + 10)}, [BLOBS[name]])
    assert f"release: byte count {name}" in failed(run(routes, skip={"ghcr", "receipts", "acceptance", "leftovers"})[0])


def test_malformed_content_length_fails_cleanly():
    routes = world()
    name = NAMES["macos"]
    routes[f"https://dl.example/{name}"] = vr.Response(
        200, {"content-length": "not-a-number"}, [BLOBS[name]])
    assert f"release: byte count {name}" in failed(run(routes, skip={"ghcr", "receipts", "acceptance", "leftovers"})[0])


def test_sha_mismatch_against_sums_fails():
    routes = world()
    name = NAMES["linux"]
    routes[f"https://dl.example/{name}"] = (200, BLOBS[name][:-1] + b"X")  # same length, wrong bytes
    bad = failed(run(routes, skip={"ghcr", "receipts", "acceptance", "leftovers"})[0])
    assert bad == [f"release: sha256 {name}"]


def test_sums_missing_entry_and_bad_format_fail():
    routes = world()
    routes["https://dl.example/SHA256SUMS.txt"] = (200, SUMS.replace(b"  ", b" ", 1))
    bad = failed(run(routes, skip={"ghcr", "receipts", "acceptance", "leftovers"})[0])
    assert "release: SHA256SUMS.txt format" in bad
    assert "release: SHA256SUMS.txt lists exactly the platform assets" in bad


def test_parse_sums():
    good = "a" * 64 + "  file one.bin\n"
    assert vr.parse_sums(good) == ({"file one.bin": "a" * 64}, [])
    assert vr.parse_sums("A" * 64 + "  x\n")[1]       # uppercase rejected
    assert vr.parse_sums(("a" * 64 + "  x\n") * 2)[1]  # duplicate name


# ------------------------------------------------------------ gate 2

def ghcr_only(routes):
    return run(routes, skip={"release", "receipts", "acceptance", "leftovers"}, require_arches=("amd64",))[0]


def test_ghcr_single_arch_passes_and_arch_read_from_config():
    assert ghcr_only(world()).ok


def test_ghcr_token_failure():
    routes = world()
    routes[TOKEN_URL] = (403, {})
    assert failed(ghcr_only(routes)) == ["ghcr: anonymous bearer token"]


def test_ghcr_token_without_token_field():
    routes = world()
    routes[TOKEN_URL] = (200, {})
    assert failed(ghcr_only(routes)) == ["ghcr: anonymous bearer token"]


@pytest.mark.parametrize("ref", [VERSION, "latest"])
def test_ghcr_manifest_missing_fails(ref):
    routes = world()
    del routes[f"{GHCR}/manifests/{ref}"]
    assert f"ghcr: manifest {ref} HTTP 200" in failed(ghcr_only(routes))


def test_ghcr_index_multi_arch_passes_and_ignores_attestations():
    routes = world()
    attestation = {"digest": "sha256:att", "platform": {"os": "unknown", "architecture": "unknown"}}
    for ref in (VERSION, "latest"):
        routes[f"{GHCR}/manifests/{ref}"] = (200, index(["amd64", "arm64"], [attestation]))
    routes.update(child_routes("amd64", "arm64"))
    report, transport = run(routes, skip={"release", "receipts", "acceptance", "leftovers"},
                            require_arches=("amd64", "arm64"))
    assert report.ok, failed(report)
    assert not any("sha256:att" in url for url, _ in transport.log)


def test_ghcr_index_docker_list_type_is_recognised():
    routes = world()
    doc = index(["amd64"])
    doc["mediaType"] = "application/vnd.docker.distribution.manifest.list.v2+json"
    routes[f"{GHCR}/manifests/{VERSION}"] = (200, doc)
    routes[f"{GHCR}/manifests/latest"] = (200, doc)
    routes.update(child_routes("amd64"))
    assert ghcr_only(routes).ok


def test_ghcr_required_arch_missing_in_index_fails():
    routes = world()
    routes[f"{GHCR}/manifests/{VERSION}"] = (200, index(["amd64"]))
    routes[f"{GHCR}/manifests/latest"] = (200, index(["amd64", "arm64"]))
    routes.update(child_routes("amd64", "arm64"))
    report, _ = run(routes, skip={"release", "receipts", "acceptance", "leftovers"}, require_arches=("amd64", "arm64"))
    assert failed(report) == [f"ghcr: {VERSION} has required architectures amd64,arm64"]


def test_ghcr_single_manifest_cannot_satisfy_missing_arch():
    report, _ = run(world(), skip={"release", "receipts", "acceptance", "leftovers"}, require_arches=("arm64",))
    assert len(failed(report)) == 2  # both refs lack arm64


def test_ghcr_index_child_manifest_404_fails():
    routes = world()
    routes[f"{GHCR}/manifests/{VERSION}"] = (200, index(["amd64"]))
    assert "ghcr: 0.7.0 child linux/amd64 manifest" in failed(ghcr_only(routes))


def test_ghcr_without_require_arches_does_not_fetch_blob():
    _, transport = run(world(), skip={"release", "receipts", "acceptance", "leftovers"})
    assert not any("/blobs/" in url for url, _ in transport.log)


def test_ghcr_config_blob_invalid_json_fails_cleanly():
    routes = world()
    routes[f"{GHCR}/blobs/sha256:cfg"] = (200, b"not json")
    bad = failed(ghcr_only(routes))
    assert f"ghcr: {VERSION} has required architectures amd64" in bad
    assert "ghcr: latest has required architectures amd64" in bad


def test_ghcr_image_path_is_lowercased():
    report, transport = run(world(), image="ForkCommons/CuePorch",
                            skip={"release", "receipts", "acceptance", "leftovers"})
    assert report.ok, failed(report)
    urls = [url for url, _ in transport.log]
    assert any("forkcommons/cueporch" in url for url in urls)
    assert not any("ForkCommons/CuePorch" in url for url in urls)


# ------------------------------------------------------------ gate 3

def receipts_only(routes, receipts_dir, **kwargs):
    # Gate 3 needs measured hashes, which come from gate 1.
    return run(routes, receipts_dir, skip={"ghcr", "acceptance", "leftovers"}, **kwargs)[0]


def test_receipts_pass(receipts):
    assert receipts_only(world(), receipts).ok


def test_signed_receipt_hash_mismatch_fails(receipts):
    path = receipts / "signed-acceptance.json"
    path.write_text(json.dumps({"package_sha256": "0" * 64}))
    assert failed(receipts_only(world(), receipts)) == [f"receipts: signed-acceptance.json hash == published {NAMES['windows']}"]


def test_hosted_receipt_hash_mismatch_fails(receipts):
    path = receipts / "hosted-roles-recovery.json"
    path.write_text(json.dumps({"installer_sha256": "f" * 64, "installer_name": NAMES["linux"]}))
    assert failed(receipts_only(world(), receipts)) == [f"receipts: hosted-roles-recovery.json hash == published {NAMES['linux']}"]


def test_hosted_receipt_wrong_installer_name_fails(receipts):
    (receipts / "hosted-roles-recovery.json").write_text(
        json.dumps({"installer_sha256": SHA[NAMES["linux"]], "installer_name": "other.deb"}))
    assert failed(receipts_only(world(), receipts)) == [f"receipts: hosted-roles-recovery.json installer_name == {NAMES['linux']}"]


def test_missing_receipts_fail(receipts):
    (receipts / "signed-acceptance.json").unlink()
    assert "receipts: signed-acceptance.json readable" in failed(receipts_only(world(), receipts))
    assert "receipts: signed-acceptance.json readable" in failed(receipts_only(world(), None))


def test_receipt_hash_not_hex_fails(receipts):
    (receipts / "signed-acceptance.json").write_text(json.dumps({"package_sha256": "zz"}))
    assert "receipts: signed-acceptance.json has a SHA-256" in failed(receipts_only(world(), receipts))


def test_receipt_cannot_pass_when_release_asset_was_not_downloaded(receipts):
    routes = world()
    routes[f"https://dl.example/{NAMES['windows']}"] = (500, {})
    assert f"receipts: signed-acceptance.json hash == published {NAMES['windows']}" in failed(receipts_only(routes, receipts))


def test_macos_hash_equal_has_no_unsigned_flag(receipts):
    report = receipts_only(world(), receipts, macos_receipt=receipts / "installed-tests.json")
    assert report.ok and report.flags["macos_cutover_unsigned_dev"] is False


def test_macos_hash_differs_flags_unsigned_dev(receipts):
    mac = receipts / "installed-tests.json"
    mac.write_text(json.dumps({"installer_sha256": "1" * 64}))
    report = receipts_only(world(), receipts, macos_receipt=mac)
    assert report.ok  # warning, not failure, by default
    assert report.flags["macos_cutover_unsigned_dev"] is True
    assert report.flags["macos_cutover_receipt_sha256"] == "1" * 64
    assert report.flags["macos_published_sha256"] == SHA[NAMES["macos"]]
    warn = [c for c in report.checks if c["warning"]]
    assert len(warn) == 1 and "macos_cutover_unsigned_dev: true" in warn[0]["name"]
    assert "WARN" in report.render()


def test_macos_hash_differs_fails_in_strict_mode(receipts):
    mac = receipts / "installed-tests.json"
    mac.write_text(json.dumps({"installer_sha256": "1" * 64}))
    report = receipts_only(world(), receipts, macos_receipt=mac, strict_macos=True)
    assert not report.ok


def test_macos_receipt_unreadable_fails(receipts):
    assert "receipts: macOS cutover receipt readable" in failed(
        receipts_only(world(), receipts, macos_receipt=receipts / "nope.json"))


def test_macos_not_supplied_is_recorded(receipts):
    assert receipts_only(world(), receipts).flags["macos_cutover_checked"] is False


@pytest.mark.parametrize("filename", ["signed-acceptance.json", "hosted-roles-recovery.json"])
def test_non_object_receipt_fails_cleanly(receipts, filename):
    (receipts / filename).write_text(json.dumps([
        {"package_sha256": SHA[NAMES["windows"]], "installer_sha256": SHA[NAMES["linux"]]}]))
    report = receipts_only(world(), receipts)
    assert f"receipts: {filename} is a JSON object" in failed(report)


def test_macos_list_receipt_matching_hash_passes(receipts):
    mac = receipts / "installed-tests.json"
    mac.write_text(json.dumps([
        {"upgrade": False, "installer_sha256": SHA[NAMES["macos"]]},
        {"upgrade": True, "installer_sha256": SHA[NAMES["macos"]]}]))
    report = receipts_only(world(), receipts, macos_receipt=mac)
    assert report.ok, failed(report)
    assert report.flags["macos_cutover_unsigned_dev"] is False


def test_macos_list_receipt_differing_hash_flags_unsigned_dev(receipts):
    mac = receipts / "installed-tests.json"
    mac.write_text(json.dumps([
        {"upgrade": False, "installer_sha256": "1" * 64},
        {"upgrade": True, "installer_sha256": "1" * 64}]))
    report = receipts_only(world(), receipts, macos_receipt=mac)
    assert report.ok  # warning, not failure, by default
    assert report.flags["macos_cutover_unsigned_dev"] is True
    warn = [c for c in report.checks if c["warning"]]
    assert len(warn) == 1 and "macos_cutover_unsigned_dev: true" in warn[0]["name"]
    strict = receipts_only(world(), receipts, macos_receipt=mac, strict_macos=True)
    assert not strict.ok


def test_macos_list_receipt_conflicting_hashes_fail_cleanly(receipts):
    mac = receipts / "installed-tests.json"
    mac.write_text(json.dumps([
        {"installer_sha256": "1" * 64},
        {"installer_sha256": "2" * 64}]))
    report = receipts_only(world(), receipts, macos_receipt=mac)
    assert not report.ok
    assert "receipts: macOS cutover receipt has a single installer_sha256" in failed(report)
    assert "receipts: macOS cutover receipt has a SHA-256" in failed(report)
    assert "macos_cutover_unsigned_dev" not in report.flags


def test_macos_list_receipt_missing_hash_fails_cleanly(receipts):
    mac = receipts / "installed-tests.json"
    mac.write_text(json.dumps([{"upgrade": False}, {"upgrade": True}]))
    report = receipts_only(world(), receipts, macos_receipt=mac)
    assert "receipts: macOS cutover receipt has a SHA-256" in failed(report)
    assert "macos_cutover_unsigned_dev" not in report.flags


def test_macos_unsigned_dev_not_set_when_package_not_downloaded(receipts):
    routes = world()
    routes[f"https://dl.example/{NAMES['macos']}"] = (500, {})
    report = receipts_only(routes, receipts, macos_receipt=receipts / "installed-tests.json")
    assert not report.ok
    assert "macos_cutover_unsigned_dev" not in report.flags


@pytest.mark.parametrize("payload", [
    {"installer_name": NAMES["macos"]},
    {"installer_sha256": "z" * 64},
    [{"installer_name": NAMES["macos"]}],
])
def test_macos_unsigned_dev_not_set_without_valid_hash(receipts, payload):
    mac = receipts / "installed-tests.json"
    mac.write_text(json.dumps(payload))
    report = receipts_only(world(), receipts, macos_receipt=mac)
    assert "receipts: macOS cutover receipt has a SHA-256" in failed(report)
    assert "macos_cutover_unsigned_dev" not in report.flags


# ------------------------------------------------------------ gate 4

def acceptance_only(routes, **kwargs):
    return run(routes, skip={"release", "ghcr", "receipts", "leftovers"}, **kwargs)[0]


def test_acceptance_passes():
    report = acceptance_only(world())
    assert report.ok and report.flags["tag_commit"] == COMMIT


def test_acceptance_resolves_annotated_tag():
    routes = world()
    routes[f"{API}/git/ref/tags/{TAG}"] = (200, {"object": {"type": "tag", "sha": TAG_OBJECT}})
    routes[f"{API}/git/tags/{TAG_OBJECT}"] = (200, {"object": {"type": "commit", "sha": COMMIT}})
    assert acceptance_only(routes).flags["tag_commit"] == COMMIT


def test_acceptance_tag_missing_fails():
    routes = world()
    del routes[f"{API}/git/ref/tags/{TAG}"]
    assert failed(acceptance_only(routes)) == ["acceptance: tag v0.7.0 resolves to a commit"]


@pytest.mark.parametrize("status,conclusion", [("completed", "failure"), ("in_progress", None),
                                                ("completed", "cancelled")])
def test_acceptance_not_successful_fails(status, conclusion):
    routes = world()
    routes[f"{API}/actions/workflows/acceptance.yml/runs"] = (200, {"workflow_runs": [
        {"id": 1, "head_sha": COMMIT, "status": status, "conclusion": conclusion}]})
    assert len(failed(acceptance_only(routes))) == 1


def test_acceptance_run_for_other_commit_does_not_count():
    routes = world()
    routes[f"{API}/actions/workflows/acceptance.yml/runs"] = (200, {"workflow_runs": [
        {"id": 1, "head_sha": "c" * 40, "status": "completed", "conclusion": "success"}]})
    assert len(failed(acceptance_only(routes))) == 1


def test_acceptance_no_runs_fails():
    routes = world()
    routes[f"{API}/actions/workflows/acceptance.yml/runs"] = (200, {"workflow_runs": []})
    assert len(failed(acceptance_only(routes))) == 1


def test_acceptance_one_success_among_failures_passes():
    routes = world()
    routes[f"{API}/actions/workflows/acceptance.yml/runs"] = (200, {"workflow_runs": [
        {"id": 1, "head_sha": COMMIT, "status": "completed", "conclusion": "failure"},
        {"id": 2, "head_sha": COMMIT, "status": "completed", "conclusion": "success"}]})
    assert acceptance_only(routes).ok


def test_acceptance_query_pins_head_sha():
    _, transport = run(world(), skip={"release", "ghcr", "receipts", "leftovers"})
    assert any(f"head_sha={COMMIT}" in url for url, _ in transport.log)


# ------------------------------------------------------------ gate 5

def leftovers_only(routes, **kwargs):
    return run(routes, skip={"release", "ghcr", "receipts", "acceptance"}, **kwargs)


def test_leftovers_clean_passes_and_ignores_other_versions():
    # world() already carries an old 0.6.1 -signed- tag: other versions must not trip the gate.
    report, _ = leftovers_only(world())
    assert report.ok, failed(report)


@pytest.mark.parametrize("tag", ["cueporch-0.7.0-signed-0123456789ab", "v0.7.0-rc.1", "cueporch-0.7.0-rc.2"])
def test_leftover_remote_tag_fails(tag):
    routes = world()
    routes[f"{API}/tags"] = (200, [{"name": TAG}, {"name": tag}])
    assert failed(leftovers_only(routes)[0]) == ["leftovers: no leftover -signed- / -rc. remote tags"]


def test_leftover_signed_draft_style_release_fails():
    routes = world()
    routes[f"{API}/releases"] = (200, [{"tag_name": "cueporch-0.7.0-signed-0123456789ab", "name": "x"}])
    assert failed(leftovers_only(routes)[0]) == ["leftovers: no leftover -signed- / -rc. releases"]


def test_leftover_rc_release_by_name_fails():
    routes = world()
    routes[f"{API}/releases"] = (200, [{"tag_name": "t", "name": "CuePorch 0.7.0-rc.1"}])
    assert failed(leftovers_only(routes)[0]) == ["leftovers: no leftover -signed- / -rc. releases"]


def test_rc_of_a_different_version_is_not_a_leftover():
    assert not vr.is_leftover("v0.17.0-rc.1", "0.7.0")
    assert not vr.is_leftover("v10.7.0-rc.1", "0.7.0")
    assert vr.is_leftover("v0.7.0-rc.1", "0.7.0")
    assert not vr.is_leftover("v0.7.0", "0.7.0")


def test_signed_leftover_requires_version_boundary():
    assert vr.is_leftover("cueporch-0.7.0-signed-0123456789ab", "0.7.0")
    assert not vr.is_leftover("cueporch-10.7.0-signed-0123456789ab", "0.7.0")
    assert not vr.is_leftover("cueporch-0.7.00-signed-0123456789ab", "0.7.0")


def test_signed_superstring_tags_do_not_trip_leftovers():
    routes = world()
    routes[f"{API}/tags"] = (200, [
        {"name": TAG},
        {"name": "cueporch-10.7.0-signed-0123456789ab"},
        {"name": "cueporch-0.7.00-signed-0123456789ab"}])
    report, _ = leftovers_only(routes)
    assert report.ok, failed(report)


def test_pagination_is_followed():
    routes = world()
    page1 = [{"name": f"filler-{i}"} for i in range(100)]
    pages = {1: page1, 2: [{"name": "v0.7.0-rc.1"}]}

    class Paged(FakeTransport):
        def request(self, url, headers=None):
            if url.startswith(f"{API}/tags?"):
                page = int(url.rsplit("page=", 1)[1])
                return vr.Response(200, {}, [json.dumps(pages.get(page, [])).encode()])
            return super().request(url, headers)

    report = vr.verify(REPO, VERSION, TAG, skip={"release", "ghcr", "receipts", "acceptance"}, transport=Paged(routes))
    assert failed(report) == ["leftovers: no leftover -signed- / -rc. remote tags"]


def test_listing_error_fails():
    routes = world()
    routes[f"{API}/tags"] = (500, {})
    assert "leftovers: tags listable" in failed(leftovers_only(routes)[0])


@pytest.mark.parametrize("endpoint,listable,leftover", [
    ("releases", "leftovers: releases listable", "leftovers: no leftover -signed- / -rc. releases"),
    ("tags", "leftovers: tags listable", "leftovers: no leftover -signed- / -rc. remote tags"),
])
def test_listing_error_skips_leftover_pass_check(endpoint, listable, leftover):
    routes = world()
    routes[f"{API}/{endpoint}"] = (500, {})
    report, _ = leftovers_only(routes)
    assert listable in failed(report)
    assert leftover not in [f"{c['gate']}: {c['name']}" for c in report.checks]


def test_draft_releases_invisible_anonymously_flag():
    report, _ = leftovers_only(world())
    assert report.flags["draft_releases_invisible_anonymously"] is True


def test_local_git_tags_checked():
    calls = []

    def git(git_dir, *args):
        calls.append((str(git_dir), args))
        return "v0.7.0\nv0.6.1\ncueporch-0.7.0-signed-0123456789ab\n"

    report, _ = leftovers_only(world(), git_dir=Path("repo.git"), git_runner=git)
    assert failed(report) == ["leftovers: no leftover -signed- / -rc. local tags"]
    assert calls[0][1][0] == "for-each-ref"


def test_local_git_failure_fails():
    def git(git_dir, *args):
        raise OSError("no git")

    assert "leftovers: local tags listable" in failed(leftovers_only(world(), git_dir=Path("x"), git_runner=git)[0])


def test_local_git_clean_passes():
    report, _ = leftovers_only(world(), git_dir=Path("x"), git_runner=lambda *a: "v0.7.0\n")
    assert report.ok


# ------------------------------------------------------------ CLI

def cli(argv, routes):
    out = io.StringIO()
    code = vr.main(argv, transport=FakeTransport(routes), out=out)
    return code, out.getvalue()


def test_cli_exit_0_text_and_json(receipts):
    argv = ["--version", VERSION, "--receipts-dir", str(receipts), "--require-arches", "amd64"]
    code, text = cli(argv, world())
    assert code == 0 and text.strip().endswith("RESULT: PASS")
    code, text = cli([*argv, "--json"], world())
    data = json.loads(text)
    assert code == 0 and data["ok"] is True and data["tag"] == TAG and data["version"] == VERSION


def test_cli_exit_1_on_any_failure(receipts):
    routes = world()
    routes[f"{API}/tags"] = (200, [{"name": "v0.7.0-rc.1"}])
    code, text = cli(["--version", VERSION, "--receipts-dir", str(receipts), "--json"], routes)
    assert code == 1 and json.loads(text)["ok"] is False


def test_cli_custom_tag_and_skip_flag_recorded(receipts):
    routes = world()
    routes[f"{API}/releases/tags/custom"] = routes.pop(f"{API}/releases/tags/{TAG}")
    code, text = cli(["--version", VERSION, "--tag", "custom", "--skip", "ghcr,receipts,acceptance,leftovers", "--json"], routes)
    data = json.loads(text)
    assert code == 0 and data["tag"] == "custom" and data["flags"]["skipped_gates"] == [
        "acceptance", "ghcr", "leftovers", "receipts"]


def test_cli_rejects_bad_version_and_unknown_gate():
    with pytest.raises(SystemExit):
        vr.main(["--version", "v0.7"], transport=FakeTransport({}))
    with pytest.raises(SystemExit):
        vr.main(["--version", VERSION, "--skip", "bogus"], transport=FakeTransport({}))


def test_empty_report_is_not_ok():
    assert not vr.Report().ok


def test_skipping_every_gate_is_not_a_pass():
    code, _ = cli(["--version", VERSION, "--skip", "release,ghcr,receipts,acceptance,leftovers"], world())
    assert code == 1
