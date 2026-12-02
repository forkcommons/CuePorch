"""Exercise the v1 player SDK with authorized media on independent HTTP origins."""

from contextlib import ExitStack
from http.server import ThreadingHTTPServer
import json
from secrets import token_hex, token_urlsafe
from time import monotonic, sleep
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from browser import chromium
from cueporch import work_id
from demo_source import build_server
from installed_audio_tracks import SAMPLE_AUDIO, make_media
from installed_embed_builder import PublisherPage
from installed_panorama import detect_color, painted_master
from installed_versions import generate_replacement
from institution import create_app
from test_drive_import import QuietHandler, service_worker


def test_player_autopause_and_panorama(tmp_path, monkeypatch):
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: None)
    collection = tmp_path / "collection"
    (collection / "objects").mkdir(parents=True)
    (collection / "manifest.json").write_text('{"institution":"station","schema":1,"works":[]}')
    media = tmp_path / "view.mp4"
    painted_master(media)
    token = token_urlsafe(32)
    auth = {"Authorization": "Bearer " + token}
    app = create_app(collection, tmp_path / "station.sqlite", token, "station")
    with ExitStack() as stack:
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                stack.callback(stop)
        service = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
        publisher = ThreadingHTTPServer(("127.0.0.1", 0), PublisherPage)
        different = ThreadingHTTPServer(("127.0.0.1", 0), PublisherPage)
        for server in (service, publisher, different):
            stack.enter_context(service_worker(server))
        base = f"http://127.0.0.1:{service.server_port}"
        site = f"http://127.0.0.1:{publisher.server_port}"
        foreign = f"http://127.0.0.1:{different.server_port}"
        client = app.test_client()
        privacy = {"visibility": "public", "embed": "domains", "domains": [urlsplit(site).netloc], "download": False}

        def upload(title):
            with media.open("rb") as source:
                response = client.post("/api/library/uploads", headers=auth, data={
                    "file": (source, title + ".mp4"), "upload_id": token_hex(16), "privacy": json.dumps(privacy),
                })
            assert response.status_code == 201, response.get_data(as_text=True)
            return response.json["id"]

        panorama, flat = upload("Panoramic"), upload("Flat")
        details = f"/api/library/work/{panorama}/details"
        revision = client.get(details, headers=auth).json
        assert client.put(details, headers=auth, json=revision | {"panorama": "360-mono"}).status_code == 200
        panorama_url = f"{base}/embed/work/{panorama}?api=1&muted=1"
        flat_url = f"{base}/embed/work/{flat}?api=1&muted=1&autopause=0"
        publisher.code = "".join(f'<iframe id="{name}" src="{url}" referrerpolicy="origin" '
                                 'width="424" height="320" allow="autoplay; picture-in-picture"></iframe>'
                                 for name, url in (("pano", panorama_url), ("flat", flat_url),
                                                   ("plain", flat_url.replace("api=1", "api=0")), ("other", foreign)))
        different.code = "<p>Different origin</p>"
        playwright = stack.enter_context(sync_playwright())
        browser = stack.enter_context(chromium(playwright, args=[
            "--autoplay-policy=no-user-gesture-required", "--use-angle=swiftshader", "--enable-unsafe-swiftshader",
        ]))
        context = stack.enter_context(browser.new_context(viewport={"width": 1500, "height": 880}))
        page = context.new_page()
        page.goto(site)
        page.evaluate("""async base => {
            const {Player} = await import(base + '/player.js');
            window.sdk = Object.fromEntries(['pano', 'flat'].map(id => [id, new Player(document.getElementById(id))]));
            window.cameraEvents = [];
            sdk.pano.on('camerachange', data => cameraEvents.push(data));
            await Promise.all(Object.values(sdk).map(player => player.ready()));
        }""", base)

        def call(frame, method, *args):
            return page.evaluate("([frame, method, ...args]) => sdk[frame][method](...args)", [frame, method, *args])

        def error(frame, method, *args):
            return page.evaluate("([frame, method, ...args]) => sdk[frame][method](...args).catch(error => error.name)",
                                 [frame, method, *args])

        assert call("pano", "getVideoWidth") == 384 and call("flat", "getVideoWidth") == 384
        assert call("pano", "getAutopause") is True and call("flat", "getAutopause") is False
        assert error("flat", "setAutopause", "false") == "TypeError"
        plain = page.frame_locator("#plain").locator("video")
        pano_video = page.frame_locator("#pano").locator("video")
        flat_video = page.frame_locator("#flat").locator("video")
        plain.evaluate("video => video.play()")
        call("pano", "play")
        call("flat", "play")
        expect(pano_video).to_have_js_property("paused", True)
        assert plain.evaluate("video => !video.paused")
        call("pano", "play")
        assert not call("flat", "getPaused")
        assert call("flat", "setAutopause", True) is True
        call("pano", "pause")
        call("pano", "play")
        expect(flat_video).to_have_js_property("paused", True)

        # Neither an unrelated origin nor a separate browsing context participates.
        pano_video.evaluate("""video => {
            window.addEventListener('message', ({data}) => {
                if (data?.signal === 'cueporch-player-v1-autopause') video.dataset.fixtureSignal = 'received';
            });
        }""")
        page.frame_locator("#other").locator("body").evaluate("""(_, base) => {
            parent.frames[0].postMessage({signal: 'cueporch-player-v1-autopause', started: Date.now() + 5000}, base);
        }""", base)
        expect(pano_video).to_have_attribute("data-fixture-signal", "received")
        assert not call("pano", "getPaused")
        other_tab = page.context.new_page()
        other_tab.goto(site)
        other_tab.frame_locator("#flat").locator("video").evaluate("video => video.play()")
        assert not call("pano", "getPaused")
        assert plain.evaluate("video => !video.paused")

        frame = page.frame_locator("#pano")
        canvas = frame.locator("canvas[aria-label='Panoramic view']")
        expect(canvas).to_be_visible()
        call("pano", "pause")
        start = {"yaw": 0, "pitch": 0, "roll": 0, "fov": 64}
        assert call("pano", "getCameraProps") == start
        detect_color(canvas, "green")
        angled = {"yaw": 120, "pitch": 0, "roll": 0, "fov": 64}
        assert call("pano", "setCameraProps", {"yaw": 120}) == angled
        detect_color(canvas, "blue")
        page.wait_for_function("cameraEvents.at(-1)?.yaw === 120")
        assert page.evaluate("cameraEvents.at(-1)") == angled
        call("pano", "setCameraProps", {"yaw": 40, "pitch": -18})
        before_lens = canvas.screenshot()
        assert call("pano", "setCameraProps", {"roll": 90, "fov": 30}) == {
            "yaw": 40, "pitch": -18, "roll": 90, "fov": 30,
        }
        assert canvas.screenshot() != before_lens
        assert error("pano", "setCameraProps", {"yaw": 40, "pitch": 91}) == "RangeError"
        assert call("pano", "getCameraProps")["pitch"] == -18
        assert error("flat", "getCameraProps") == "UnsupportedError"
        assert error("pano", "requestPictureInPicture") in ("NotAllowedError", "NotSupportedError")
        canvas.press("ArrowRight")
        page.wait_for_function("cameraEvents.at(-1)?.yaw > 40")
        frame.get_by_role("button", name="Reset view").click()
        page.wait_for_function("cameraEvents.at(-1)?.yaw === 0")
        assert page.evaluate("cameraEvents.at(-1)") == start
        detect_color(canvas, "green")
        frame.get_by_role("button", name="Watch flat").click()
        assert error("pano", "setCameraProps", {"yaw": 90}) == "UnsupportedError"

        denied = browser.new_page()
        different.code = f'<iframe id="unauthorized" src="{panorama_url}" referrerpolicy="origin"></iframe>'
        with denied.expect_response(lambda response: response.url == panorama_url) as response:
            denied.goto(foreign)
        assert response.value.status == 403
        expect(denied.frame_locator("#unauthorized").locator("video")).to_have_count(0)
        signed = frame.locator("video").get_attribute("src")
        assert signed
        assert client.put(f"/api/library/work/{panorama}/privacy", headers=auth,
                          json=privacy | {"visibility": "private", "embed": "disabled", "domains": []}).status_code == 200
        assert client.get(signed, headers={"Range": "bytes=0-31"}).status_code == 404


def test_player_api_cross_origin(tmp_path, monkeypatch, record_property):
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: None)
    media = make_media(tmp_path / "original.mp4", 440, video=True)
    dub = make_media(tmp_path / "dub.wav", 880)
    root = tmp_path / "collection"
    (root / "objects").mkdir(parents=True)
    (root / "manifest.json").write_text('{"institution":"station","schema":1,"works":[]}', encoding="utf-8")
    operator = token_urlsafe(32)
    auth = {"Authorization": "Bearer " + operator, "X-CuePorch-Team": "1"}
    app = create_app(root, tmp_path / "station.sqlite", operator, "station")

    @app.get("/fixture/sibling")
    def sibling():
        return "<!doctype html><title>Independent sibling fixture</title>"

    with ExitStack() as stack:
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                stack.callback(stop)
        app_service = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
        publisher = ThreadingHTTPServer(("127.0.0.1", 0), PublisherPage)
        denied_publisher = ThreadingHTTPServer(("127.0.0.1", 0), PublisherPage)
        for service in (app_service, publisher, denied_publisher):
            stack.enter_context(service_worker(service))
        base = f"http://127.0.0.1:{app_service.server_port}"
        site = f"http://127.0.0.1:{publisher.server_port}"
        denied_site = f"http://127.0.0.1:{denied_publisher.server_port}"
        client = app.test_client()
        privacy = {"visibility": "public", "embed": "domains", "domains": [urlsplit(site).netloc], "download": False}
        with media.open("rb") as source:
            uploaded = client.post("/api/library/uploads", headers=auth, data={
                "file": (source, media.name), "upload_id": token_hex(16), "privacy": json.dumps(privacy),
            })
        assert uploaded.status_code == 201, uploaded.get_data(as_text=True)
        uid = uploaded.get_json()["id"]
        work = f"/api/library/work/{uid}"
        assert client.put(work + "/privacy", headers=auth, json=privacy).status_code == 200
        chapter_url = work + "/chapters"
        chapter_data = client.get(chapter_url, headers=auth).get_json()
        chapter_data["chapters"] = [{"title": "Opening", "timecode": 0}, {"title": "Discussion", "timecode": 2}]
        assert client.put(chapter_url, headers=auth, json=chapter_data).status_code == 200
        languages = work + "/languages"
        version = client.get(languages, headers=auth).get_json()["version"]
        captions = tmp_path / "cue.vtt"
        captions.write_bytes(b"WEBVTT\n\n00:00:00.300 --> 00:00:03.000\nSDK caption fixture\n")
        for path, endpoint, fields in (
            (captions, languages, {"language": "en", "kind": "captions"}),
            (dub, work + "/audio-tracks", {"language": "es", "kind": "dubbed"}),
        ):
            with path.open("rb") as stream:
                response = client.post(endpoint, headers=auth, data={"version": version, "track": (stream, path.name), **fields})
            assert response.status_code in (200, 201), response.get_data(as_text=True)
        appearance = work + "/appearance/embed"
        settings = client.get(appearance, headers=auth).get_json()["settings"]
        assert client.put(appearance, headers=auth, json=settings).status_code == 200

        embed = f"{base}/embed/work/{uid}?api=1&muted=1"
        publisher.code = (f'<iframe id="player" src="{embed}" allow="autoplay; fullscreen; picture-in-picture" '
                          'allowfullscreen referrerpolicy="origin"></iframe>'
                          f'<iframe id="sibling" src="{base}/fixture/sibling"></iframe>')
        denied_publisher.code = f'<iframe id="denied" src="{embed}" referrerpolicy="origin"></iframe>'
        playwright = stack.enter_context(sync_playwright())
        browser = stack.enter_context(chromium(playwright, args=["--autoplay-policy=no-user-gesture-required"]))
        page = browser.new_page()
        page.goto(site)
        player = page.frame_locator("#player")
        video = player.locator("video")
        expect(video).to_be_visible()
        page.add_script_tag(url=base + "/api/player.js")
        classic = page.evaluate("""async () => {
          const client = new Vimeo.Player('player');
          try {
            await client.ready();
            return [await client.getVideoId(), await client.getVideoUrl(), await client.getVideoEmbedCode(),
                    CuePorch.Player === Vimeo.Player];
          } finally { client.disconnect(); }
        }""")
        assert classic[0] and classic[1].startswith(base + "/watch/work/")
        assert "/embed/work/" in classic[2] and "api=1" in classic[2] and classic[3]
        page.evaluate("""async (base) => {
            const {Player, PLAYER_CHANNEL} = await import(base + '/player.js');
            window.channel = PLAYER_CHANNEL;
            window.sdk = new Player(document.querySelector('#player'));
            window.dimensions = Promise.all([sdk.getVideoWidth(), sdk.getVideoHeight()]);
            window.call = (method, ...args) => sdk[method](...args);
            window.events = {};
            for (const name of ['play', 'playing', 'pause', 'ended', 'timeupdate', 'seeking', 'seeked',
                                'volumechange', 'progress', 'durationchange', 'playbackratechange',
                                'texttrackchange', 'cuechange', 'chapterchange', 'cuepoint', 'error', 'fullscreenchange',
                                'enterpictureinpicture', 'leavepictureinpicture']) {
                sdk.on(name, value => (events[name] ||= []).push(value));
            }
        }""", base)

        def sdk(method, *args):
            return page.evaluate("([method, ...args]) => call(method, ...args)", [method, *args])

        def event(name):
            return page.evaluate("(name) => events[name]?.at(-1)", name)

        def error(method, *args):
            return page.evaluate("([method, ...args]) => call(method, ...args).catch(error => error.name)", [method, *args])

        assert page.evaluate("dimensions") == [256, 144]
        sdk("ready")
        assert sdk("getVersion") == 1
        assert sdk("getVideoTitle") == media.stem
        duration = sdk("getDuration")
        assert 5.9 <= duration <= 6.2
        assert sdk("getSeekable")[0][0] == 0
        assert sdk("getPaused") and not sdk("getEnded") and not sdk("getSeeking")
        assert sdk("getCurrentTime") == 0 and sdk("getPlayed") == []

        original_video = sdk("getVideoId")
        sdk("setCurrentTime", 2)
        sdk("setMuted", False)
        sdk("setPlaybackRate", 1.5)
        sdk("addCuePoint", .4, {"label": "Discard when resetting"})
        sdk("unload")
        assert sdk("getVideoId") == original_video
        assert sdk("getCurrentTime") == 0 and sdk("getPaused")
        assert sdk("getMuted") and sdk("getPlaybackRate") == 1
        assert sdk("getCuePoints") == []
        expect(video).to_be_visible()

        opening = {"index": 1, "startTime": 0, "title": "Opening"}
        discussion = {"index": 2, "startTime": 2, "title": "Discussion"}
        assert sdk("getCuePoints") == []
        assert error("addCuePoint", duration + 1, {}) == "RangeError"
        cue_id = sdk("addCuePoint", .4, {"label": "station"})
        cue = {"id": cue_id, "time": .4, "data": {"label": "station"}}
        assert sdk("getCuePoints") == [cue]
        sdk("play")
        page.wait_for_function("events.cuepoint?.length")
        assert event("cuepoint") == cue
        sdk("pause")
        assert sdk("removeCuePoint", cue_id) == cue_id and sdk("getCuePoints") == []
        assert error("removeCuePoint", cue_id) == "InvalidCuePoint"
        sdk("setCurrentTime", 0)
        assert sdk("getChapters") == [opening, discussion]
        assert sdk("getCurrentChapter") == opening
        sdk("setCurrentTime", 2.1)
        page.wait_for_function("events.chapterchange?.at(-1)?.index === 2")
        assert sdk("getCurrentChapter") == event("chapterchange") == discussion
        sdk("setCurrentTime", 0)
        page.wait_for_function("events.chapterchange?.at(-1)?.index === 1")
        assert sdk("getMuted") and sdk("setMuted", False) is False
        assert sdk("setVolume", .5) == sdk("getVolume") == .5
        assert sdk("setLoop", True) and sdk("getLoop")
        assert not sdk("setLoop", False)
        assert sdk("setPlaybackRate", 1.1) == 1.1
        expect(player.locator("[data-control=speed]")).to_have_value("1.1")
        assert sdk("setPlaybackRate", 1.5) == sdk("getPlaybackRate") == 1.5
        assert event("playbackratechange") == {"playbackRate": 1.5}
        expect(player.locator("[data-control=speed]")).to_have_value("1.5")
        assert error("setPlaybackRate", 10) == error("setVolume", 2) == error("setCurrentTime", -1) == "RangeError"
        assert error("setMuted", "false") == "TypeError"

        assert sdk("getTextTracks") == [{"language": "en", "kind": "captions", "label": "en", "mode": "disabled"}]
        assert error("enableTextTrack", "fr") == "InvalidTrackLanguageError"
        assert error("enableTextTrack", "en", "subtitles") == "InvalidTrackError"
        assert sdk("enableTextTrack", "EN", None, False)["mode"] == "hidden"
        assert sdk("setCurrentTime", .8) == .8
        page.wait_for_function("events.cuechange?.some(event => event.cues[0]?.text === 'SDK caption fixture')")
        assert sdk("enableTextTrack", "en", "captions")["mode"] == "showing"
        expect(player.locator("[data-control=captions]")).to_have_value("0")
        assert event("texttrackchange")["language"] == "en"
        sdk("disableTextTrack")
        expect(player.locator("[data-control=captions]")).to_have_value("")
        assert event("texttrackchange")["language"] is None

        assert sdk("getDefaultAudioTrack") == sdk("getEnabledAudioTrack")
        assert [track["kind"] for track in sdk("getAudioTracks")] == ["main", "translation"]
        assert error("selectAudioTrack", "fr") == "NoMatchingAudioTrackError"
        assert sdk("selectAudioTrack", "es", "translation") == sdk("getEnabledAudioTrack")
        assert sdk("getEnabledAudioTrack")["language"] == "es"
        assert abs(sdk("getCurrentTime") - .8) < .05 and sdk("getPlaybackRate") == 1.5
        assert sdk("getPaused")
        sdk("setPlaybackRate", 1)
        assert abs(video.evaluate(SAMPLE_AUDIO) - 880) < 24
        assert not sdk("getPaused")
        sdk("pause")
        assert sdk("selectDefaultAudioTrack")["kind"] == "main"
        audio_picker = player.get_by_role("combobox", name="Audio track")
        audio_picker.select_option("dubbed:es")
        expect(audio_picker).to_be_enabled()
        assert sdk("getEnabledAudioTrack")["language"] == "es"
        audio_picker.select_option("original")
        expect(audio_picker).to_be_enabled()
        assert sdk("getEnabledAudioTrack")["kind"] == "main"
        assert abs(video.evaluate(SAMPLE_AUDIO) - 440) < 24
        sdk("pause")
        assert sdk("getBuffered")[0][1] > 0 and sdk("getPlayed")[0][1] > sdk("getPlayed")[0][0]
        assert all(event(name) for name in ("play", "playing", "pause", "timeupdate", "seeking", "seeked",
                                            "volumechange", "progress", "durationchange"))

        page.evaluate("""() => {
            window.removed = 0;
            const listener = () => removed++;
            sdk.on('volumechange', listener);
            sdk.off('volumechange', listener);
            sdk.on('playbackratechange', listener);
            sdk.off('playbackratechange');
        }""")
        sdk("setVolume", .4)
        sdk("setPlaybackRate", 2)
        sdk("setCurrentTime", duration - .18)
        sdk("play")
        page.wait_for_function("events.ended?.length")
        assert sdk("getEnded") and sdk("getCurrentChapter") is None
        assert page.evaluate("removed") == 0

        # The publisher's own fullscreen button has a real user gesture.
        # For video PiP, the fixture can relay a trusted in-player click
        # through the publisher's SDK while the player still has activation.
        page.evaluate("""(base) => {
            const request = method => {
                modeResult = call(method).then(() => 'ok', error => error.name);
            };
            window.modeResult = null;
            const button = document.createElement('button');
            button.id = 'publisher-fullscreen';
            button.textContent = 'Publisher fullscreen';
            button.onclick = () => request('requestFullscreen');
            document.body.prepend(button);
            window.addEventListener('message', ({source, origin, data}) => {
                if (source === document.querySelector('#player').contentWindow && origin === base &&
                    data?.fixtureDisplay === 'requestPictureInPicture') request(data.fixtureDisplay);
            });
        }""", base)
        assert not sdk("getFullscreen") and not sdk("getPictureInPicture")
        fullscreen_available = video.evaluate("video => document.fullscreenEnabled && !!video.requestFullscreen")
        page.locator("#publisher-fullscreen").click()
        fullscreen_result = page.evaluate("modeResult")
        if fullscreen_available:
            assert fullscreen_result == "ok"
            page.wait_for_function("events.fullscreenchange?.at(-1)?.fullscreen === true")
            assert sdk("getFullscreen") and page.evaluate("document.fullscreenElement.id") == "player"
            sdk("exitFullscreen")
            page.wait_for_function("events.fullscreenchange?.at(-1)?.fullscreen === false")
            assert error("requestPictureInPicture") in ("NotAllowedError", "NotSupportedError", "SecurityError")
        else:
            assert fullscreen_result in ("NotAllowedError", "NotSupportedError")
        record_property("fullscreen", fullscreen_result)
        assert not sdk("getFullscreen")

        video.evaluate("""(video, site) => {
            const button = document.createElement('button');
            button.id = 'fixture-pip';
            button.textContent = 'Request PiP through publisher';
            button.onclick = () => parent.postMessage({fixtureDisplay: 'requestPictureInPicture'}, site);
            document.body.prepend(button);
        }""", site)
        if video.evaluate("video => document.pictureInPictureEnabled && !!video.requestPictureInPicture"):
            page.evaluate("modeResult = null")
            player.locator("#fixture-pip").click()
            page.wait_for_function("modeResult !== null")
            pip_result = page.evaluate("modeResult")
            assert pip_result == "ok"
            page.wait_for_function("events.enterpictureinpicture?.length")
            assert sdk("getPictureInPicture") and video.evaluate("video => document.pictureInPictureElement === video")
            sdk("exitPictureInPicture")
            page.wait_for_function("events.leavepictureinpicture?.length")
        else:
            pip_result = error("requestPictureInPicture")
            assert pip_result in ("NotSupportedError", "SecurityError", "NotAllowedError")
        record_property("picture_in_picture", pip_result)
        assert not sdk("getPictureInPicture")

        # A sibling with the expected origin cannot control the iframe or emit SDK events.
        counts = page.evaluate("events.volumechange.length")
        page.evaluate("""() => {
            window.siblingSent = false;
            addEventListener('message', event => {
                if (event.data?.fixtureDone) siblingSent = true;
            });
        }""")
        page.frame_locator("#sibling").locator("body").evaluate("""(_, args) => {
            parent.postMessage({channel: args.channel, event: 'volumechange', value: {volume: .05}}, args.site);
            parent.frames[0].postMessage({channel: args.channel, id: 'sibling', method: 'setVolume', value: .05}, args.base);
            parent.postMessage({fixtureDone: true}, args.site);
        }""", {"channel": "cueporch-player-v1", "site": site, "base": base})
        page.wait_for_function("siblingSent")
        assert sdk("getVolume") == .4
        assert page.evaluate("events.volumechange.length") == counts
        denied = browser.new_page()
        with denied.expect_response(lambda reply: reply.url == embed) as reply:
            denied.goto(denied_site)
        assert reply.value.status == 403

        disabled = {"allow_seek": False, "speed": False, "captions": False, "audio_tracks": False,
                    "fullscreen": False, "pip": False}
        assert client.put(appearance, headers=auth, json=settings | disabled).status_code == 200
        current_embed = page.locator("#player").get_attribute("src")
        with page.expect_response(lambda reply: reply.url == current_embed + "&limited=1"):
            page.locator("#player").evaluate("(frame) => frame.src += '&limited=1'")
        expect(video).to_be_visible()
        assert sdk("getSeekable") == [] and error("setCurrentTime", 1) == "NotAllowedError"
        assert error("setPlaybackRate", 1.25) == "NotAllowedError"
        assert sdk("getTextTracks") == [] and sdk("getAudioTracks") == []
        assert error("selectDefaultAudioTrack") == "NoAlternateAudioTracksError"
        assert error("requestFullscreen") == "NotAllowedError"
        assert error("requestPictureInPicture") in ("NotAllowedError", "NotSupportedError")
        assert event("error")["method"] == "requestPictureInPicture"
        assert client.put(appearance, headers=auth, json=settings).status_code == 200
        with page.expect_response(lambda reply: reply.url == embed + "&denied-display=1"):
            page.locator("#player").evaluate("""(frame, src) => {
                frame.allowFullscreen = false;
                frame.allow = "autoplay; fullscreen 'none'; picture-in-picture 'none'";
                frame.src = src;
            }""", embed + "&denied-display=1")
        expect(video).to_be_visible()
        assert error("requestFullscreen") == "NotAllowedError"
        assert error("requestPictureInPicture") in ("SecurityError", "NotSupportedError")
        assert not sdk("getFullscreen") and not sdk("getPictureInPicture")
        with page.expect_response(lambda reply: reply.url == embed):
            page.locator("#player").evaluate("""(frame, src) => {
                frame.allowFullscreen = true;
                frame.allow = "autoplay; fullscreen; picture-in-picture";
                frame.src = src;
            }""", embed)
        expect(video).to_be_visible()
        sdk("ready")

        # Publishing settings revoke existing media grants and deny new frames.
        paths = video.evaluate("""video => [video.src, video.querySelector('track').src,
            document.querySelector('[data-archive-audio] [data-src]').dataset.src]""")
        assert client.put(work + "/privacy", headers=auth, json=privacy | {"visibility": "private",
                                                                        "embed": "disabled", "domains": []}).status_code == 200
        for path in paths:
            route = urlsplit(path)
            with client.get(route.path + ("?" + route.query if route.query else ""), headers={"Range": "bytes=0-63"}) as denied_media:
                assert denied_media.status_code == 404
        video.evaluate("""video => {
            const source = new URL(video.src);
            source.searchParams.set('reload', 'after-revocation');
            video.src = source.href;
            video.load();
        }""")
        page.wait_for_function("events.error?.at(-1)?.code > 0")
        assert event("error")["code"] > 0 and error("getDuration") == "MediaError"

        # The iframe's WindowProxy persists across the navigation. Messages
        # from its new origin must still be ignored by the original SDK.
        denied_publisher.code = "<p>Different origin</p>"
        page.locator("#player").evaluate("(frame, src) => frame.src = src", denied_site + "/sender")
        expect(player.locator("p")).to_have_text("Different origin")
        counts = page.evaluate("events.volumechange.length")
        page.evaluate("siblingSent = false")
        player.locator("body").evaluate("""(_, site) => {
            parent.postMessage({channel: 'cueporch-player-v1', event: 'volumechange', value: {volume: .05}}, site);
            parent.postMessage({fixtureDone: true}, site);
        }""", site)
        page.wait_for_function("siblingSent")
        assert page.evaluate("events.volumechange.length") == counts
        assert page.evaluate("""async () => {
            const waiting = sdk.ready().catch(error => error.message);
            sdk.disconnect();
            return await waiting;
        }""") == "Player has been disconnected."
        with page.expect_response(lambda reply: reply.url == embed) as reply:
            page.reload()
        assert reply.value.status == 404


def test_load_video_switches_public_works_and_enforces_current_grants(tmp_path, monkeypatch):
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setenv("CUEPORCH_PEERTUBE_ORIGIN", "")
    monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: None)
    collection = tmp_path / "collection"
    (collection / "objects").mkdir(parents=True)
    (collection / "manifest.json").write_text('{"institution":"station","schema":1,"works":[]}')
    operator = token_urlsafe(32)
    auth = {"Authorization": "Bearer " + operator}
    with ExitStack() as stack:
        source = stack.enter_context(build_server(tmp_path / "vimeo"))
        stack.enter_context(service_worker(source))
        origin = f"http://127.0.0.1:{source.server_port}"
        app = create_app(collection, tmp_path / "workspace.sqlite", operator, "station", simulation=origin)
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                stack.callback(stop)
        service = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
        publisher = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), PublisherPage))
        different = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), PublisherPage))
        for server in (service, publisher, different):
            stack.enter_context(service_worker(server))
        base, site, foreign = [f"http://127.0.0.1:{server.server_port}" for server in (service, publisher, different)]
        client = app.test_client()
        public = {"visibility": "public", "embed": "anywhere", "domains": [], "download": False}
        scoped = public | {"embed": "domains", "domains": [urlsplit(site).netloc]}

        def upload(title, width, privacy):
            media = generate_replacement(tmp_path / f"{title}.mp4", width=width, seconds=4)
            with media.open("rb") as stream:
                receipt = client.post("/api/library/uploads", headers=auth, data={
                    "file": (stream, f"{title}.mp4"), "upload_id": token_hex(16), "privacy": json.dumps(privacy),
                })
            assert receipt.status_code == 201, receipt.get_data(as_text=True)
            return receipt.json["id"]

        initial = upload("Domain scoped", 256, scoped)
        next_work = upload("Open program", 288, public)
        transfer = client.post("/api/migration", headers=auth, json={"dry_run": True})
        assert transfer.status_code == 202, transfer.get_data(as_text=True)

        def wait_transfer(expected):
            deadline = monotonic() + 25
            while monotonic() < deadline:
                status = client.get("/api/migration", headers=auth).json
                if status["state"] in (expected, "failed"):
                    assert status["state"] == expected, status
                    return
                sleep(0.1)
            raise AssertionError(f"Vimeo transfer did not become {expected}")

        wait_transfer("inventoried")
        assert client.post("/api/migration", headers=auth, json={"dry_run": False}).status_code == 202
        wait_transfer("transferred")
        migrated = work_id("station", "vimeo", "71")
        restored = client.put(f"/api/library/work/{migrated}/source-privacy", headers=auth, json={})
        assert restored.status_code == 200, restored.get_data(as_text=True)
        publisher.code = (
            f'<iframe id="player" src="{base}/embed/work/{initial}?api=1&muted=1&autopause=0" '
            f'referrerpolicy="origin" allow="autoplay"></iframe><iframe id="sibling" src="{foreign}"></iframe>'
        )
        different.code = (f'<iframe id="player" src="{base}/embed/work/{next_work}?api=1&muted=1" '
                          'referrerpolicy="origin" allow="autoplay"></iframe>')
        playwright = stack.enter_context(sync_playwright())
        browser = stack.enter_context(chromium(playwright, args=["--autoplay-policy=no-user-gesture-required"]))
        context = stack.enter_context(browser.new_context())
        page = context.new_page()
        page.goto(site)

        def connect(target):
            target.evaluate("""async base => {
                const {Player} = await import(base + '/player.js');
                window.sdk = new Player(document.querySelector('#player'));
                window.switches = [];
                sdk.on('loaded', event => switches.push(event.id));
                await sdk.ready();
            }""", base)

        def call(target, method, *arguments):
            return target.evaluate("([method, ...args]) => sdk[method](...args)", [method, *arguments])

        def rejection(target, value):
            return target.evaluate("id => sdk.loadVideo(id).catch(error => [error.name, error.message])", value)

        page.add_script_tag(url=base + '/api/player.js')
        assert page.evaluate("""async () => {
            const el = document.createElement('div');
            el.dataset.vimeoId = '71'; document.body.append(el);
            const client = new Vimeo.Player(el);
            try { await client.ready(); return [await client.getVideoId(), await client.getVideoTitle()]; }
            finally { await client.destroy(); el.remove(); }
        }""") == [71, 'Station meeting']
        assert client.get('/embed/vimeo/71').status_code == 404
        assert client.get('/embed/vimeo/99999999', headers={'Referer': site}).status_code == 404
        connect(page)
        video = page.frame_locator("#player").locator("video")
        playable = "async v => { await v.play(); await new Promise(done => v.requestVideoFrameCallback(done)); return v.videoWidth; }"
        assert video.evaluate(playable) == 256
        assert call(page, "loadVideo", next_work) == next_work
        assert call(page, "getVideoTitle") == "Open program"
        assert video.evaluate(playable) == 288
        assert call(page, "loadVideo", {"id": 71}) == 71
        assert call(page, "getVideoTitle") == "Station meeting"
        assert call(page, "getAutopause") is False
        assert video.evaluate(playable) == 320
        assert page.evaluate("switches") == [next_work, 71]

        other = context.new_page()
        other.goto(foreign)
        connect(other)
        missing = rejection(other, 555999)
        assert missing[0] == "PrivacyError"
        assert rejection(other, initial) == rejection(other, 72) == missing
        assert call(other, "getVideoTitle") == "Open program"
        assert rejection(page, "https://vimeo.com/71")[0] == "TypeError"

        # A sibling cannot use the first frame's authorization or initiate navigation.
        interloper = page.frame_locator("#sibling").locator("body")
        interloper.evaluate("""(_, data) => {
            window.responses = [];
            window.addEventListener('message', ({data}) => { if (data?.id === 'foreign') responses.push(data); });
            parent.frames[0].postMessage({channel: 'cueporch-player-v1', id: 'foreign',
                                        method: 'resolveLoadVideo', value: data.work}, data.origin);
        }""", {"work": next_work, "origin": base})
        assert call(page, "getVideoTitle") == "Station meeting"
        assert interloper.evaluate("() => responses") == []

        assert call(page, "loadVideo", initial) == initial
        active_media = video.evaluate("v => v.currentSrc || v.src")
        assert client.put(f"/api/library/work/{initial}/privacy", headers=auth, json={
            "visibility": "private", "embed": "disabled", "domains": [],
        }).status_code == 200
        assert page.request.get(active_media).status == 404
        assert rejection(page, next_work) == missing
        assert rejection(other, initial) == missing
        assert page.evaluate("switches") == [next_work, 71, initial]
