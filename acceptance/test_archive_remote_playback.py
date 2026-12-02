"""Exercise browser casting controls using real video and simulated receiver APIs."""

from contextlib import ExitStack
from http.server import ThreadingHTTPServer
import json
from secrets import token_hex, token_urlsafe
from urllib.parse import unquote, urlsplit

from itsdangerous import URLSafeTimedSerializer
from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from browser import chromium
from installed_audio_tracks import make_media
from installed_embed_builder import PublisherPage
from institution import create_app
from test_drive_import import QuietHandler, service_worker
from test_protected_playback import wait_state


RECEIVER_FIXTURE = """api => {
    const fixture = window.receiverFixture = {
        watches: 0, prompts: [], failure: null, wireless: false, state: 'disconnected',
    };
    function select(target, args) {
        fixture.prompts.push({target, args, activated: navigator.userActivation.isActive});
        if (fixture.failure) throw new DOMException('Simulated picker failure', fixture.failure);
    }
    const peer = new EventTarget();
    Object.defineProperty(peer, 'state', {get: () => fixture.state});
    peer.watchAvailability = async callback => {
        fixture.watches++;
        fixture.available = callback;
        callback(false);
        return 1;
    };
    peer.cancelWatchAvailability = async () => {};
    peer.prompt = async function(...args) { select(this === peer, args); };
    fixture.connection = (state, event) => {
        fixture.state = state;
        peer.dispatchEvent(new Event(event));
    };
    Object.defineProperty(HTMLMediaElement.prototype, 'remote', {value: api === 'standard' ? peer : undefined});
    if (api === 'webkit') {
        Object.defineProperties(HTMLVideoElement.prototype, {
            webkitCurrentPlaybackTargetIsWireless: {get: () => fixture.wireless},
            webkitShowPlaybackTargetPicker: {
                value: function (...args) { select(this === document.querySelector('video'), args); },
            },
        });
        fixture.available = available => {
            const event = new Event('webkitplaybacktargetavailabilitychanged');
            event.availability = available ? 'available' : 'not-available';
            document.querySelector('video').dispatchEvent(event);
        };
        fixture.connection = state => {
            fixture.wireless = state === 'connected';
            document.querySelector('video').dispatchEvent(new Event('webkitcurrentplaybacktargetiswirelesschanged'));
        };
    }
}"""


def test_archive_casting_controls_and_rights(tmp_path, monkeypatch):
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setenv("CUEPORCH_ANALYTICS_PROXIES", "127.0.0.1")
    monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: None)
    media = make_media(tmp_path / "public.mp4", 440, video=True)
    dub = make_media(tmp_path / "dub.wav", 880)
    root = tmp_path / "collection"
    (root / "objects").mkdir(parents=True)
    (root / "manifest.json").write_text('{"institution":"station","schema":1,"works":[]}', encoding="utf-8")
    operator = token_urlsafe(32)
    auth = {"Authorization": "Bearer " + operator, "X-CuePorch-Team": "1"}
    app = create_app(root, tmp_path / "station.sqlite", operator, "station")
    with ExitStack() as stack:
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                stack.callback(stop)
        app_service = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
        publisher = ThreadingHTTPServer(("127.0.0.1", 0), PublisherPage)
        for service in (app_service, publisher):
            stack.enter_context(service_worker(service))
        base = f"http://127.0.0.1:{app_service.server_port}"
        site = f"http://127.0.0.1:{publisher.server_port}"
        client = app.test_client()
        privacy = {"visibility": "public", "embed": "anywhere", "domains": [], "download": True}
        with media.open("rb") as source:
            uploaded = client.post("/api/library/uploads", headers=auth, data={
                "file": (source, media.name), "upload_id": token_hex(16), "privacy": json.dumps(privacy),
            })
        assert uploaded.status_code == 201
        uid = uploaded.get_json()["id"]
        work = f"/api/library/work/{uid}"
        audio_tracks = work + "/audio-tracks"
        version = client.get(audio_tracks, headers=auth).get_json()["version"]
        with dub.open("rb") as source:
            alternate = client.post(audio_tracks, headers=auth, data={
                "track": (source, dub.name), "version": version, "language": "es", "kind": "dubbed",
            })
        assert alternate.status_code == 200
        watch = f"/watch/work/{uid}"
        embed = f"{base}/embed/work/{uid}?api=1"
        publisher.code = f'<iframe src="{embed}" allow="autoplay" referrerpolicy="origin"></iframe>'
        appearance = work + "/appearance/embed"
        settings = client.get(appearance, headers=auth).get_json()["settings"]
        assert settings["remote_playback"] is True
        assert client.put(appearance, headers=auth, json=settings).status_code == 200
        playwright = stack.enter_context(sync_playwright())
        browser = stack.enter_context(chromium(playwright, args=["--autoplay-policy=no-user-gesture-required"]))

        def simulated(api, address):
            page = browser.new_page()
            page.add_init_script(f"({RECEIVER_FIXTURE})({json.dumps(api)});")
            page.goto(address)
            surface = page.frame_locator("iframe") if address == site else page
            video = surface.locator("video")
            expect(video).to_be_visible()
            return page, surface, video

        page, frame, video = simulated("standard", site)
        video.evaluate("""async video => {
            await video.play();
            await new Promise(resolve => video.requestVideoFrameCallback(resolve));
            video.pause();
        }""")
        assert video.evaluate("video => video.videoWidth") == 256
        playback, download = video.evaluate("""video =>
            [video.currentSrc, document.querySelector('[data-audio-download]').href]""")
        token = URLSafeTimedSerializer(operator, salt="cueporch-library-view")
        public_grant = token.loads(unquote(urlsplit(playback).path.rsplit("/", 1)[1]))
        download_grant = token.loads(unquote(urlsplit(download).path.rsplit("/", 1)[1]))
        assert urlsplit(playback).netloc == urlsplit(base).netloc
        assert public_grant[0] == uid and len(public_grant) == 3
        assert download_grant[:3] == public_grant and "download" in download_grant[-1]
        audio = frame.get_by_role("combobox", name="Audio track")
        audio.select_option("dubbed:es")
        option = audio.locator('option[value="dubbed:es"]')
        audio_source = option.get_attribute("data-src")
        audio_download = option.get_attribute("data-download")
        expect(frame.locator("[data-audio-download]")).to_have_attribute("href", base + audio_download)
        assert token.loads(unquote(urlsplit(audio_source).path.split("/")[2])) == public_grant
        assert token.loads(unquote(urlsplit(audio_download).path.split("/")[2])) == download_grant
        assert client.get(audio_source, headers={"Range": "bytes=0-63"}).status_code == 206

        cast = frame.get_by_role("button", name="Cast", include_hidden=True)
        status = frame.locator("[data-remote-status]")
        expect(cast).to_be_hidden()
        await_api = """async (url) => {
            const {Player} = await import(url);
            window.castPlayer = new Player(document.querySelector("iframe"));
            window.castEvents = [];
            for (const name of ["remoteplaybackavailabilitychange", "remoteplaybackconnecting",
                                "remoteplaybackconnect", "remoteplaybackdisconnect"]) {
                castPlayer.on(name, value => castEvents.push([name, value]));
            }
            await castPlayer.ready();
            return [await castPlayer.getRemotePlaybackAvailability(), await castPlayer.getRemotePlaybackState()];
        }"""
        assert page.evaluate(await_api, base + "/player.js") == ["unavailable", "disconnected"]
        assert page.evaluate("""() => castPlayer.remotePlaybackPrompt().catch(error => error.name)""") == "NotFoundError"
        assert video.evaluate("() => receiverFixture.watches") == 1
        video.evaluate("() => receiverFixture.available(true)")
        expect(cast).to_be_visible()
        assert video.evaluate("() => receiverFixture.prompts") == []
        assert page.evaluate("() => castPlayer.getRemotePlaybackAvailability()") == "available"
        page.wait_for_function("castEvents.some(e => e[0] === 'remoteplaybackavailabilitychange' && e[1] === true)")
        # A trusted interaction in the player lets the publisher call its device picker.
        video.click()
        page.evaluate("() => castPlayer.remotePlaybackPrompt()")
        expected_prompt = {"target": True, "args": [], "activated": True}
        assert video.evaluate("() => receiverFixture.prompts") == [expected_prompt]
        cast.click()
        assert video.evaluate("() => receiverFixture.prompts") == [expected_prompt, expected_prompt]
        video.evaluate("() => receiverFixture.connection('connecting', 'connecting')")
        assert page.evaluate("() => castPlayer.getRemotePlaybackState()") == "connecting"
        video.evaluate("() => receiverFixture.connection('connected', 'connect')")
        assert page.evaluate("() => castPlayer.getRemotePlaybackState()") == "connected"
        expect(cast).to_have_attribute("aria-pressed", "true")
        video.evaluate("""() => {
            receiverFixture.available(false);
            receiverFixture.connection('disconnected', 'disconnect');
        }""")
        expect(cast).to_be_hidden()
        assert page.evaluate("() => castPlayer.getRemotePlaybackState()") == "disconnected"
        assert page.evaluate("() => castEvents.map(e => e[0])") == [
            "remoteplaybackavailabilitychange", "remoteplaybackconnecting", "remoteplaybackconnect",
            "remoteplaybackavailabilitychange", "remoteplaybackdisconnect",
        ]
        video.evaluate("""() => {
            receiverFixture.available(true);
            receiverFixture.failure = 'NotAllowedError';
        }""")
        cast.click()
        expect(cast).to_be_enabled()
        expect(status).to_be_empty()
        video.evaluate("() => receiverFixture.failure = 'NotFoundError'")
        cast.click()
        expect(cast).to_be_hidden()
        expect(status).to_have_text("No playback device is available.")

        safari_page, safari, safari_video = simulated("webkit", base + watch)
        airplay = safari.get_by_role("button", name="AirPlay", include_hidden=True)
        expect(airplay).to_be_hidden()
        safari_video.evaluate("() => receiverFixture.available(true)")
        expect(airplay).to_be_visible()
        assert safari_video.evaluate("() => receiverFixture.prompts") == []
        airplay.click()
        assert safari_video.evaluate("() => receiverFixture.prompts") == [{"target": True, "args": [], "activated": True}]
        safari_video.evaluate("() => receiverFixture.connection('connected')")
        expect(airplay).to_have_attribute("aria-pressed", "true")
        safari_video.evaluate("() => receiverFixture.failure = 'InvalidStateError'")
        airplay.click()
        expect(safari.locator("[data-remote-status]")).to_have_text("Could not open the playback device picker.")
        safari_video.evaluate("""() => {
            receiverFixture.available(false);
            receiverFixture.connection('disconnected');
        }""")
        expect(airplay).to_be_hidden()
        safari_page.close()
        no_api, plain, _ = simulated("unsupported", base + watch)
        expect(plain.locator("[data-remote-playback]")).to_be_hidden()
        no_api.close()

        assert client.put(appearance, headers=auth, json=settings | {"chromecast": False}).status_code == 200
        page.reload()
        expect(frame.locator("[data-remote-playback]")).to_be_hidden()
        assert video.evaluate("() => receiverFixture.watches") == 0
        airplay_only, same_embed, apple_video = simulated("webkit", site)
        apple_video.evaluate("() => receiverFixture.available(true)")
        expect(same_embed.get_by_role("button", name="AirPlay")).to_be_visible()
        airplay_only.close()

        assert client.put(appearance, headers=auth, json=settings | {"airplay": False}).status_code == 200
        page.reload()
        video.evaluate("() => receiverFixture.available(true)")
        expect(frame.get_by_role("button", name="Cast")).to_be_visible()
        cast_only, same_embed, apple_video = simulated("webkit", site)
        apple_video.evaluate("() => receiverFixture.available(true)")
        expect(apple_video).to_have_attribute("x-webkit-airplay", "deny")
        expect(same_embed.locator("[data-remote-playback]")).to_be_hidden()
        cast_only.close()

        def blocked_cast():
            expect(video).to_have_attribute("x-webkit-airplay", "deny")
            assert video.evaluate("video => video.hasAttribute('disableremoteplayback')")
            expect(frame.locator("[data-remote-playback]")).to_have_count(0)
            assert video.evaluate("() => receiverFixture.watches") == 0

        assert client.put(appearance, headers=auth, json=settings | {"remote_playback": False}).status_code == 200
        page.reload()
        blocked_cast()
        assert client.put(appearance, headers=auth, json=settings).status_code == 200
        restricted = privacy | {"embed": "domains", "domains": [urlsplit(site).netloc]}
        assert client.put(work + "/privacy", headers=auth, json=restricted).status_code == 200
        page.reload()
        blocked_cast()
        assert client.get(urlsplit(playback).path, headers={"Range": "bytes=0-63"}).status_code == 404
        assert page.evaluate(await_api, base + "/player.js") == ["unavailable", "disconnected"]
        assert page.evaluate("""() => castPlayer.remotePlaybackPrompt().catch(error => error.name)""") == "NotFoundError"
        unlisted = client.put(work + "/privacy", headers=auth, json=privacy | {"visibility": "unlisted"})
        assert unlisted.status_code == 200
        hidden_watch = client.get(unlisted.get_json()["watch"]).get_data(as_text=True)
        assert "disableremoteplayback" in hidden_watch and "data-remote-playback" not in hidden_watch
        assert client.put(work + "/privacy", headers=auth, json=privacy).status_code == 200

        regions = work + "/regions"
        assert client.put(regions, headers=auth, json={"mode": "allow", "areas": ["US"]}).status_code == 200
        in_region = client.get(watch, headers={"X-CuePorch-Region": "US"}).get_data(as_text=True)
        assert "x-webkit-airplay=\"deny\"" in in_region and "data-remote-playback" not in in_region
        assert client.put(regions, headers=auth, json={"mode": "anywhere"}).status_code == 200

        control = work + "/protected-playback"
        assert client.put(control, headers=auth, json={"action": "enable"}).status_code == 200
        wait_state(lambda: client.get(control, headers=auth).get_json(), "ready")
        protected = client.get(watch).get_data(as_text=True)
        assert "protectedPlayback" in protected and "disableremoteplayback" in protected
        assert "data-remote-playback" not in protected and 'src="/shared-video/' not in protected
