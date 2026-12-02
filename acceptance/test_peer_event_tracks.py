"""Exercise the PeerTube Embed API exchange from a different browser origin."""

from pathlib import Path

import pytest
from flask import Flask
from playwright.sync_api import sync_playwright
from werkzeug.exceptions import UnprocessableEntity

from acceptance.browser import chromium
from event_analytics import event_track_rows


PLAYER = """
<script>
let position = 0;
let captionMode = 'showing';
let playbackState = 'playing';
const cueporch = 'http://cueporch.test';
addEventListener('message', event => {
  if (event.origin !== cueporch || event.source !== parent) return;
  const message = JSON.parse(event.data);
  if (message.method !== 'peertube::getCaptions' || captionMode === 'offline') return;
  const result = [{id: 'es', label: 'Spanish', src: '/es.vtt', mode: captionMode}];
  parent.postMessage(JSON.stringify({id: message.id, result}), cueporch);
});
setInterval(() => {
  if (playbackState === 'playing') position += .15;
  parent.postMessage(JSON.stringify({method: 'peertube::playbackStatusUpdate',
    params: {position, playbackState}}), cueporch);
}, 150);
</script>
"""


def test_peer_player_reports_observed_caption_and_unknown_audio():
    source = Path(__file__).resolve().parents[1] / "static" / "ui"
    page_html = """
    <iframe src="http://peer.test/video?api=1"></iframe>
    <script type="module">
      import {measurePeerEventPlayback} from '/ui/peer_event_playback.js';
      measurePeerEventPlayback(document.querySelector('iframe'), 'fixture-token');
    </script>
    """
    with sync_playwright() as playwright:
        browser = chromium(playwright)
        page = browser.new_page()
        page.route("http://peer.test/video?api=1", lambda route: route.fulfill(body=PLAYER, content_type="text/html"))
        page.route("http://cueporch.test/", lambda route: route.fulfill(body=page_html, content_type="text/html"))
        page.route("http://cueporch.test/ui/*", lambda route: route.fulfill(
            path=source / route.request.url.rsplit("/", 1)[1], content_type="text/javascript",
        ))
        page.route("**/api/event-playback", lambda route: route.fulfill(status=204))
        page.goto("http://cueporch.test/")
        player = page.frame(url="http://peer.test/video?api=1")
        assert player is not None
        # Run at least four sampled updates in each mode, including a missing reply.
        player.evaluate("""async () => {
          function waitForTicks(ticks) {
            const nextPosition = position + ticks * .15 - .01;
            return new Promise(resolve => {
              const timer = setInterval(() => {
                if (position >= nextPosition) { clearInterval(timer); resolve(); }
              }, 25);
            });
          }
          await waitForTicks(5);
          captionMode = 'disabled';
          await waitForTicks(5);
          captionMode = 'offline';
          await waitForTicks(5);
        }""")
        with page.expect_request(lambda request: request.url.endswith("/api/event-playback") and
                                 not request.post_data_json["playing"]) as report:
            player.evaluate("playbackState = 'paused'")
        assert report.value.headers["x-cueporch-playback"] == "fixture-token"
        body = report.value.post_data_json
        browser.close()
    with Flask(__name__).app_context():
        pairs = event_track_rows(body["tracks"], body["watched"], peer_direct=True)
        assert {row[:4] for row in pairs} == {
            ("unknown", "unknown", "es", "captions"),
            ("unknown", "unknown", "none", "none"),
            ("unknown", "unknown", "unknown", "unknown"),
        }
        assert pairs and all(row[-1] >= 300 for row in pairs)
        assert abs(sum(row[-1] for row in pairs) - body["watched"]) <= len(pairs)
        with pytest.raises(UnprocessableEntity):
            event_track_rows([["alternate:es", "captions:es", 100]], 100, peer_direct=True)
