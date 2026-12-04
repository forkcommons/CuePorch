"""Prove two browser guests carry real audio/video over TURN on isolated runner networks."""

import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from datetime import datetime, timedelta, timezone
from secrets import token_urlsafe

from flask import Flask, Response, request
from playwright.sync_api import expect, sync_playwright
import requests
from werkzeug.serving import make_server

from browser import chromium
from installed_simulcast import free_port, tls_certificate
from test_drive_import import QuietHandler, service_worker
from test_guest_speaker_readiness import TONE_MEDIA


ADDRESS = "10.89.42.1"
ORIGIN = f"https://{ADDRESS}:18443"
COLLECT_PEERS = """(() => {
  const Native = window.RTCPeerConnection;
  window.__testedPeers = [];
  window.RTCPeerConnection = class extends Native {
    constructor(config) {
      super({...config, iceTransportPolicy: 'relay'});
      window.__testedPeers.push(this);
    }
  };
})()"""
RELAY_PROOF = """async () => {
  const proof = [];
  for (const peer of window.__testedPeers) {
    if (peer.connectionState !== 'connected') continue;
    const stats = await peer.getStats();
    const transport = [...stats.values()].find(row => row.type === 'transport' && row.selectedCandidatePairId);
    const pair = transport && stats.get(transport.selectedCandidatePairId);
    if (!pair) continue;
    const local = stats.get(pair.localCandidateId), remote = stats.get(pair.remoteCandidateId);
    const inbound = [...stats.values()].filter(row => row.type === 'inbound-rtp' && row.bytesReceived > 0);
    proof.push({local: local?.candidateType, remote: remote?.candidateType,
      audio: inbound.some(row => row.kind === 'audio'),
      video: inbound.some(row => row.kind === 'video' && row.framesDecoded > 0)});
  }
  return proof.length === 2 && proof.every(row => row.local === 'relay' && row.remote === 'relay'
                                                      && row.audio && row.video) ? proof : false;
}"""


def reverse_proxy(port, folder):
    app = Flask("isolated-https-reverse-proxy")
    cert, key = tls_certificate(folder, addresses=(ADDRESS,))

    @app.route("/<path:path>", methods=["GET", "POST", "PUT", "DELETE", "PATCH"])
    def forward(path):
        if path.startswith("desktop"):
            return "", 404
        headers = {name: value for name, value in request.headers
                   if name.lower() not in {"connection", "content-length"}}
        response = requests.request(request.method, f"http://127.0.0.1:{port}/{path}",
                                    params=request.args, data=request.get_data(),
                                    headers=headers, allow_redirects=False, timeout=30)
        forwarded = [(name, value) for name, value in response.raw.headers.items()
                     if name.lower() not in {"connection", "content-length", "transfer-encoding", "content-encoding"}]
        return Response(response.content, response.status_code, forwarded)

    return make_server(ADDRESS, 18443, app, threaded=True, request_handler=QuietHandler,
                       ssl_context=(str(cert), str(key)))


def exercise(operator, trust):
    auth = {"Authorization": "Bearer " + operator}
    with requests.Session() as client:
        client.verify = str(trust)
        client.trust_env = False
        client.headers.update(auth)
        now = datetime.now(timezone.utc)
        schedule = {field: (now + timedelta(minutes=offset)).strftime("%Y-%m-%dT%H:%M")
                    for field, offset in (("start", -2), ("end", 20))}
        created = client.post(ORIGIN + "/api/live-events", json={
            "title": "TURN acceptance", "visibility": "private", "type": "live",
            "latency": "standard", "save_replay": False,
            "schedule": schedule | {"timezone": "UTC", "repeat": "none"},
        }, timeout=10)
        created.raise_for_status()
        event = created.json()
        occurrence, = event["occurrences"]
        event_path = f"{event['id']}/{occurrence['id']}"
        speakers = f"{ORIGIN}/api/live-events/{event_path}/speakers"
        client.put(speakers, json={"review": True}, timeout=10).raise_for_status()
        links = {}
        for name in ("Guest Alpha", "Guest Beta"):
            invited = client.post(speakers, json={"name": name}, timeout=10)
            invited.raise_for_status()
            from urllib.parse import urljoin
            links[name] = urljoin(ORIGIN, invited.json()["link"])
        assert requests.get(speakers, verify=str(trust), timeout=10).status_code == 403

    with sync_playwright() as playwright, chromium(playwright) as producer:
        context = producer.new_context(ignore_https_errors=True)
        context.add_init_script(COLLECT_PEERS)
        context.add_init_script("sessionStorage.setItem('cueporchOperator', %s)" % json.dumps(operator))
        studio = context.new_page()
        studio.goto(f"{ORIGIN}/operator/live-events/{event_path}/studio")
        expect(studio.locator("#recordStudio")).to_be_visible()
        panel = studio.locator("#studioSpeakers")
        panel.get_by_text("Speakers", exact=True).click()
        guest_pages = []
        browsers = []
        try:
            for index, (name, link) in enumerate(links.items(), start=2):
                remote = playwright.chromium.connect(f"ws://10.89.42.{index}:9876/", timeout=20000)
                browsers.append(remote)
                guest_context = remote.new_context(ignore_https_errors=True)
                guest_context.add_init_script(COLLECT_PEERS)
                guest_context.add_init_script(TONE_MEDIA.replace("})(440)", f"}})({440 + index * 110})"))
                guest = guest_context.new_page()
                guest_pages.append(guest)
                guest.goto(link)
                guest.get_by_role("button", name="Join with camera and mic").click()
                expect(guest.locator("#guestSpeakerStatus")).to_contain_text("Waiting for the producer")
                panel.get_by_role("button", name=f"Admit {name}").click()
                expect(panel).to_contain_text(f"{name} · Connected · Off air", timeout=30000)
            result = studio.wait_for_function(RELAY_PROOF, timeout=30000).json_value()
            for name, guest in zip(links, guest_pages):
                panel.get_by_role("button", name=f"Put on air · {name}").click()
                expect(guest.locator("#guestSpeakerStatus")).to_contain_text("You are on air.")
            return result
        finally:
            for remote in browsers:
                remote.close()


def main(report):
    with TemporaryDirectory(prefix="cueporch-turn-") as scratch:
        folder = Path(scratch)
        collection = folder / "collection"
        (collection / "objects").mkdir(parents=True)
        (collection / "manifest.json").write_text(json.dumps(dict(institution="station", schema=1, works=[])))
        operator = token_urlsafe(32)
        turn_secret = os.environ["CUEPORCH_TURN_SECRET"]
        port = free_port()
        env = dict(os.environ, CUEPORCH_OPERATOR_KEY=operator, CUEPORCH_PUBLIC_URL=ORIGIN,
                   CUEPORCH_TURN_URL=f"turn:{ADDRESS}:3478?transport=udp", CUEPORCH_TURN_SECRET=turn_secret)
        backend = Path(__file__).resolve().parents[1] / "institution.py"
        with service_worker(reverse_proxy(port, folder)):
            process = subprocess.Popen([sys.executable, str(backend), str(collection),
                                        str(folder / "workspace.sqlite"), "station", "--port", str(port)], env=env)
            try:
                deadline = time.monotonic() + 35
                while time.monotonic() < deadline and process.poll() is None:
                    try:
                        if requests.get(f"http://127.0.0.1:{port}/operator", timeout=2).ok:
                            break
                    except requests.ConnectionError:
                        time.sleep(.25)
                else:
                    raise RuntimeError("Configured institutional listener did not start")
                proof = exercise(operator, folder / "simulcast-test-ca.pem")
            finally:
                if process.poll() is None:
                    process.terminate()
                process.wait(timeout=15)
    report.write_text(json.dumps(dict(
        execution="configured-https-source", source_commit="76dd1576ccb2a4eb427b766720e5c6d120c7ef13",
        source_tree="4f9a4e2da3b47762c96be1c1e7a3ada70f1f8384",
        isolated_guest_network_namespaces=2, anonymous_producer_api_denied=True, producer_admitted_both=True,
        each_guest_entered_program=True, selected_turn_pairs=proof,
        physical_inputs_used=False, separate_wan_sites_used=False,
    ), indent=2) + "\n")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
