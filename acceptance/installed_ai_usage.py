"""Verify the installed AI usage ledger, export, soft caps and UI summaries."""

import csv
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
import json
from pathlib import Path
import subprocess
from time import monotonic, sleep
from uuid import uuid4

from playwright.sync_api import expect
import requests

from test_webinar_email import service_worker


MODEL = "cueporch-ai-usage-fixture"
CLOUD_PROVIDER = "Fixture Cloud"
CLOUD_MODEL = "fixture-cloud-model"
SCRIPT_BRIEF = dict(brief="Announce the festival.", template="", tone="Direct", length="Short", mode="fresh")


class AiUsageModel(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/api/tags":
            self.reply({"models": [{"name": MODEL}]})
        else:
            self.send_error(404)

    def do_POST(self):
        if self.path != "/api/generate":
            self.send_error(404)
            return
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if payload.get("model") != MODEL:
            self.send_error(422)
            return
        if self.server.fail:
            self.send_error(500)
            return
        schema = payload.get("format") or {}
        required = set(schema.get("required") or [])
        if "script" in required:
            result = {"script": "Join us at the festival on Saturday."}
        elif "chapters" in required:
            result = {"chapters": [{"cue": 1, "title": "Welcome"}]}
        elif {"title", "description", "tags"} <= required:
            result = {"title": "Festival update", "description": "Join the festival on Saturday.", "tags": ["festival"]}
        elif {"answer", "cues"} <= required:
            result = {"answer": "The festival starts Saturday.", "cues": [1]}
        else:
            self.send_error(422)
            return
        self.server.jobs.append(sorted(required))
        self.reply({"done": True, "response": json.dumps(result)})

    def reply(self, payload):
        data = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


@contextmanager
def ai_usage_model_fixture():
    server = ThreadingHTTPServer(("127.0.0.1", 0), AiUsageModel)
    server.jobs = []
    server.fail = False
    with service_worker(server):
        yield {
            "CUEPORCH_OLLAMA_HOST": f"http://127.0.0.1:{server.server_port}",
            "CUEPORCH_OLLAMA_MODEL": MODEL,
            "CUEPORCH_AI_BACKEND_KIND": "",
            "CUEPORCH_AI_CLOUD_FEATURES": "ai_script",
            "CUEPORCH_AI_CLOUD_PROVIDER": CLOUD_PROVIDER,
            "CUEPORCH_AI_CLOUD_MODEL": CLOUD_MODEL,
            "CUEPORCH_AI_SOFT_JOBS": "",
            "CUEPORCH_AI_SOFT_AUDIO_SECONDS": "",
            "CUEPORCH_AI_SOFT_TOKENS": "",
        }, server


def wait_details(client, base, uid, job_id, state, timeout=30):
    deadline = monotonic() + timeout
    last = None
    while monotonic() < deadline:
        response = client.get(f"{base}/api/library/work/{uid}/ai-drafts", timeout=10)
        response.raise_for_status()
        last = response.json()["jobs"].get("ai_details")
        if last and last.get("id") == job_id and last.get("state") == state:
            return last
        sleep(0.2)
    raise AssertionError(f"Expected ai_details job {job_id} to reach {state}; observed {last}")


def wait_script(client, base, job_id, state, timeout=30):
    deadline = monotonic() + timeout
    last = None
    while monotonic() < deadline:
        response = client.get(base + "/api/studio/scripts", timeout=10)
        response.raise_for_status()
        last = response.json().get("job")
        if last and last.get("id") == job_id and last.get("state") == state:
            return last
        sleep(0.2)
    raise AssertionError(f"Expected script job {job_id} to reach {state}; observed {last}")


def fixture_video(root):
    media = root / "ai-usage-fixture.mp4"
    subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=black:s=320x180:r=8:d=2",
        "-c:v", "libx264", "-threads", "1", str(media),
    ], check=True, timeout=20)
    return media


def check_ai_usage(browser, base, operator, root, model):
    media = fixture_video(root)
    captions = b"WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nWelcome to the AI usage fixture.\n"
    with requests.Session() as client:
        client.headers["Authorization"] = "Bearer " + operator
        with media.open("rb") as stream:
            uploaded = client.post(base + "/api/library/uploads", timeout=30, data={"upload_id": uuid4().hex},
                                   files={"file": ("AI usage test.mp4", stream, "video/mp4")})
        uploaded.raise_for_status()
        uid = uploaded.json()["id"]
        languages = f"{base}/api/library/work/{uid}/languages"
        version = client.get(languages, timeout=10).json()["version"]
        client.post(languages, timeout=15, data={"version": version, "language": "en"},
                    files={"track": ("fixture.vtt", captions, "text/vtt")}).raise_for_status()
        version = client.get(languages, timeout=10).json()["version"]

        created = client.post(f"{base}/api/library/work/{uid}/ai-drafts", timeout=15, json={
            "version": version, "step": "ai_details", "source_language": "en", "apply": False,
        })
        created.raise_for_status()
        details_id = created.json()["jobs"]["ai_details"]["id"]
        assert wait_details(client, base, uid, details_id, "draft")["id"] == details_id

        policy = client.get(base + "/api/team/ai", timeout=10)
        policy.raise_for_status()
        body = policy.json()
        body["settings"]["soft_limits"] = {"jobs": 1, "audio_seconds": None, "tokens": None}
        saved = client.put(base + "/api/team/ai", timeout=10, headers={"X-CuePorch-Team": "1"},
                           json={"revision": body["revision"], "settings": body["settings"]})
        saved.raise_for_status()
        policy_body = saved.json()
        assert policy_body["soft_limits"]["status"] == "reached", policy_body["soft_limits"]
        assert any("Soft usage cap reached" in warning for warning in policy_body["warnings"])

        queued = client.post(base + "/api/studio/scripts", timeout=15, json=SCRIPT_BRIEF)
        queued.raise_for_status()
        queued_body = queued.json()
        assert any("Soft usage cap reached" in warning for warning in queued_body.get("warnings", [])), queued_body
        script_id = queued_body["job"]["id"]
        assert wait_script(client, base, script_id, "ready")["state"] == "ready"

        model.fail = True
        try:
            failed = client.post(base + "/api/studio/scripts", timeout=15, json=SCRIPT_BRIEF)
            failed.raise_for_status()
            failed_id = failed.json()["job"]["id"]
            assert wait_script(client, base, failed_id, "failed")["state"] == "failed"
        finally:
            model.fail = False

        response = client.get(base + "/api/ai/usage?range=30d", timeout=10)
        response.raise_for_status()
        report = response.json()
        assert report["totals"]["jobs"] == 3, report["totals"]
        assert report["totals"]["succeeded"] == 2 and report["totals"]["failed"] == 1, report["totals"]
        features = {item["feature"]: item for item in report["features"]}
        assert {"ai_details", "ai_script"} <= set(features), features
        backends = {item["backend_kind"]: item for item in report["backends"]}
        assert {"local", "cloud"} <= set(backends), backends
        assert backends["local"]["jobs"] == 1, backends["local"]
        assert backends["cloud"]["jobs"] == 2 and backends["cloud"]["failed"] == 1, backends["cloud"]
        assert backends["cloud"]["provider"] == CLOUD_PROVIDER and backends["cloud"]["model"] == CLOUD_MODEL

        filtered = client.get(base + "/api/ai/usage?range=30d&feature=ai_script&backend=cloud", timeout=10)
        filtered.raise_for_status()
        filtered_body = filtered.json()
        assert filtered_body["totals"]["jobs"] == 2 and filtered_body["totals"]["failed"] == 1
        assert {item["feature"] for item in filtered_body["features"]} == {"ai_script"}
        assert {item["backend_kind"] for item in filtered_body["backends"]} == {"cloud"}

        exported = client.get(base + "/api/ai/usage.csv?range=30d", timeout=10)
        exported.raise_for_status()
        assert exported.headers["Content-Type"].startswith("text/csv")
        assert "attachment" in exported.headers["Content-Disposition"]
        rows = list(csv.DictReader(StringIO(exported.text)))
        assert len(rows) == 3, rows
        assert {(row["feature"], row["backend"]) for row in rows} == {
            ("ai_details", "local"), ("ai_script", "cloud"),
        }
        assert sum(row["status"] == "failed" for row in rows) == 1
        filtered_csv = client.get(base + "/api/ai/usage?format=csv&feature=ai_script&backend=cloud&range=30d",
                                  timeout=10)
        filtered_csv.raise_for_status()
        filtered_rows = list(csv.DictReader(StringIO(filtered_csv.text)))
        assert len(filtered_rows) == 2
        assert all(row["feature"] == "ai_script" and row["backend"] == "cloud" for row in filtered_rows)

    context = browser.new_context()
    try:
        page = context.new_page()
        page.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(operator)})")
        page.goto(base + "/operator", wait_until="domcontentloaded")
        card = page.locator("#operatorAiUsage")
        expect(card).to_be_visible(timeout=30_000)
        card.locator("summary").click()
        expect(page.locator("#operatorAiUsageTotal")).to_contain_text("3 AI jobs")
        expect(page.locator("#operatorAiUsageWarnings")).to_be_visible()
        expect(page.locator("#operatorAiUsageWarnings")).to_contain_text("Soft usage cap reached")
        expect(page.locator("#operatorAiUsageFeatures")).to_contain_text("Generate video details")
        expect(page.locator("#operatorAiUsageFeatures")).to_contain_text("Generate scripts")
        expect(page.locator("#operatorAiUsageBackends")).to_contain_text("Cloud · Fixture Cloud")
        assert "/api/ai/usage.csv" in page.locator("#operatorAiUsageCsv").get_attribute("href")

        page.goto(base + "/team/ai", wait_until="domcontentloaded")
        expect(page.locator("#aiLedger")).to_be_visible(timeout=30_000)
        expect(page.locator("#aiLedgerSummary")).to_contain_text("3 AI jobs")
        expect(page.locator("#aiSoftWarnings")).to_be_visible()
        expect(page.locator("#aiSoftWarnings")).to_contain_text("Soft usage cap reached")
        expect(page.locator("#aiLedgerWarnings")).to_be_visible()
        expect(page.locator("#aiLedgerWarnings")).to_contain_text("Soft usage cap reached")
        expect(page.locator("#aiLedgerFeatures")).to_contain_text("Generate video details")
        expect(page.locator("#aiLedgerFeatures")).to_contain_text("Generate scripts")
        expect(page.locator("#aiLedgerBackends")).to_contain_text("Cloud · Fixture Cloud")
        assert page.locator("#aiSoftJobs").input_value() == "1"

        page.locator("#aiLedgerFeature").select_option("ai_script")
        page.locator("#aiLedgerBackend").select_option("cloud")
        page.locator("#aiLedgerApply").click()
        expect(page.locator("#aiLedgerSummary")).to_contain_text("2 AI jobs")
        expect(page.locator("#aiLedgerFeatures")).not_to_contain_text("Generate video details")
        with page.expect_download(timeout=15_000) as download_info:
            page.locator("#aiLedgerCsv").click()
        download = download_info.value
        ui_rows = list(csv.DictReader(StringIO(Path(download.path()).read_text(encoding="utf-8"))))
        assert len(ui_rows) == 2
        assert all(row["feature"] == "ai_script" and row["backend"] == "cloud" for row in ui_rows)
    finally:
        context.close()
    return dict(local_and_cloud_rows=True, json_filters=True, csv_export=True, soft_cap_warning=True,
                operator_summary_card=True, team_admin_ledger=True, ui_filtered_csv=True,
                model_jobs=len(model.jobs))
