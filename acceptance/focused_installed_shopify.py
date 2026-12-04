"""Run the Shopify product-media contract through the retained Ubuntu package."""
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import select
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright
from werkzeug.serving import make_server

from browser import chromium
from focused_installed_drive import digest, fixture_certificate, installed_workspace
from test_drive_import import QuietHandler, service_worker
from test_shopify_publication import ShopifyPublication, StoreFixture


def main(package, receipt):
    launcher = Path("/opt/cueporch/CuePorch")
    with TemporaryDirectory(prefix="cueporch-shopify-") as temporary, ExitStack() as stack:
        root = Path(temporary)
        clip = root / "clip.mp4"
        subprocess.run([
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=24",
            "-t", "5", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(clip)
        ], check=True)
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        base = f"http://127.0.0.1:{port}"
        fixture = StoreFixture(unittest.TestCase(), base + "/integration/oauth/shopify/callback", clip.read_bytes())
        fixture.app.add_url_rule("/", "staged_upload", fixture.upload, methods=["POST"])
        store = fixture.SHOP
        targets = {f"{store}:443", f"{urlsplit(fixture.UPLOAD).hostname}:443"}
        cert, key = fixture_certificate(root, targets)
        sink = make_server("127.0.0.1", 0, fixture.app, request_handler=QuietHandler,
                           threaded=True, ssl_context=(str(cert), str(key)))
        stack.enter_context(service_worker(sink))

        class FixtureConnect(BaseHTTPRequestHandler):
            def do_CONNECT(self):
                if self.path not in targets:
                    self.send_error(502)
                    return
                with socket.create_connection(sink.server_address, timeout=5) as peer:
                    self.send_response_only(200)
                    self.end_headers()
                    endpoints = {self.connection: peer, peer: self.connection}
                    while ready := select.select(list(endpoints), [], [], 15)[0]:
                        for source in ready:
                            block = source.recv(65536)
                            if not block:
                                return
                            endpoints[source].sendall(block)

        proxy = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), FixtureConnect))
        worker = Thread(target=proxy.serve_forever, daemon=True)
        worker.start()
        stack.callback(worker.join)
        stack.callback(proxy.shutdown)
        proxy_url = f"http://127.0.0.1:{proxy.server_port}"
        settings = dict(CUEPORCH_PUBLIC_URL="", CUEPORCH_SHOPIFY_CLIENT_ID="cueporch",
                        CUEPORCH_SHOPIFY_CLIENT_SECRET="fixture-secret", REQUESTS_CA_BUNDLE=str(cert),
                        HTTP_PROXY=proxy_url, HTTPS_PROXY=proxy_url, NO_PROXY="127.0.0.1,localhost")
        runtime = stack.enter_context(ExitStack())

        def start():
            origin, operator, _ = runtime.enter_context(installed_workspace(root, launcher, settings, port=port))
            assert origin == base
            return operator

        operator = start()
        def restart():
            assert start() == operator

        playwright = stack.enter_context(sync_playwright())
        browser = stack.enter_context(chromium(playwright))
        context = browser.new_context()

        def authorization(route):
            url = urlsplit(route.request.url)
            assert url.hostname == store and url.path == "/admin/oauth/authorize"
            with fixture.app.test_client() as client:
                result = client.get(f"{url.path}?{url.query}")
            assert result.status_code == 302 and result.location.startswith(base + "/integration/oauth/shopify/callback?")
            route.fulfill(status=302, headers={"Location": result.location})

        context.route("**/*", lambda route: route.continue_()
                      if urlsplit(route.request.url).netloc == urlsplit(base).netloc else route.abort())
        context.route(f"https://{store}/admin/oauth/authorize?**", authorization)
        ShopifyPublication().exercise(context, base, operator, clip, clip.read_bytes(),
                                      fixture, runtime.close, restart)

    receipt.write_text(json.dumps(dict(
        execution="installed", platform="Linux", source_commit="76dd1576ccb2a4eb427b766720e5c6d120c7ef13",
        source_tree="4f9a4e2da3b47762c96be1c1e7a3ada70f1f8384",
        installer_sha256=digest(package), launcher_sha256=digest(launcher),
        oauth_and_refresh=True, product_picker_paging_and_search=True, exact_decodable_staged_media=True,
        restart_resumes_attachment_without_duplicates=True, optional_approval_and_cancel=True,
        external_account_used=False,
    ), indent=2) + "\n")


if __name__ == "__main__":
    main(*(Path(arg).resolve() for arg in sys.argv[1:]))
