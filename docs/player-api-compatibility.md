# CuePorch player API compatibility

Generate a CuePorch iframe with **Include player API script**, then replace the Vimeo import with the CuePorch host’s ES module at `/player.js`. Pass the existing CuePorch iframe element to `new Player(iframe)`. [Vimeo Player.js reference](https://github.com/vimeo/player.js#methods)

```js
import { Player } from "https://video.example.org/player.js";

const player = new Player(document.querySelector("#film-player"));
const onPlay = ({ seconds }) => console.log(seconds);
player.on("play", onPlay);
await player.ready();
await player.setCurrentTime(20);
// Switch to a migrated public Vimeo video by its original numeric ID.
await player.loadVideo(76979871);
// A CuePorch work UUID also identifies a public video on this host.

// On page teardown:
player.off("play", onPlay);
player.disconnect();
```

To keep an existing publisher page that creates its player from a migrated numeric Vimeo ID, load the classic script from your own CuePorch host. The player uses that host for playback. Your video’s privacy and allowed embedding domains still apply.

```html
<div id="film" data-vimeo-id="76979871"></div>
<script src="https://video.example.org/api/player.js"></script>
<script>const film = new Vimeo.Player('film');</script>
```

You can also pass the ID explicitly with `new Vimeo.Player('film', {id: 76979871})`. Use the generated sharing iframe for videos that need a password or an unlisted link.

## Methods

Every row is exercised by the [cross-origin source acceptance](../acceptance/test_embed_player_api.py) with a real browser, application server, publisher site and retained MP4. The API applies to CuePorch-hosted video embeds with `api=1`.

| Vimeo call | CuePorch behavior and exercised outcome |
| --- | --- |
| `ready`, `on`, `off` | Calls can queue before the handshake. `ready()` resolves when the bridge responds. `off(event, handler)` removes that handler, and `off(event)` removes all callbacks for the event. `getVersion()` reports CuePorch protocol version `1` (`cueporch-player-v1`). |
| `play`, `pause`, `getPaused`, `getEnded`, `getSeeking` | Native playback state and the actual end of the clip. Browser autoplay policies still apply. |
| `getAutopause`, `setAutopause` | Autopause defaults to on for API-enabled sibling embeds from the same CuePorch origin. When one starts, the other participating players with autopause enabled pause. Use `autopause=0` in the iframe URL or `setAutopause(false)` for a player that should keep playing. The setting applies to the current iframe. Other pages and nonparticipating frames stay independent. |
| `getCurrentTime`, `setCurrentTime`, `getDuration` | Seconds from the media. A successful seek returns the accepted time. Listen for `seeked` to sequence work after the browser finishes the seek. Disabled seeking rejects and invalid time returns `RangeError`. |
| `addCuePoint`, `removeCuePoint`, `getCuePoints`, `cuepoint` | Stores publisher-supplied cue data in the current iframe session. The browser reports the cue ID, time and data during playback. Out-of-range times and unknown IDs reject. |
| `getChapters`, `getCurrentChapter`, `chapterchange` | Reads the chapter title, start time in seconds and one-based index from the authorized player. Seeking or playing into another chapter emits the new chapter. The current chapter is null outside chapter coverage. |
| `getCameraProps`, `setCameraProps`, `camerachange` | Active 360° players read and update yaw, pitch, roll and vertical field of view in degrees. Pass only the properties you want to change. Bounds are 0–360 for yaw, −90–90 for pitch, −180–180 for roll and 1–179 for field of view. Out-of-range calls reject with `RangeError`. API changes and the viewer’s drag, keyboard and reset controls emit the resulting properties. Flat and unavailable panorama views reject with `UnsupportedError`. |
| `getBuffered`, `getPlayed`, `getSeekable` | Browser ranges as `[start, end]` pairs in seconds. An empty array means no ranges were reported. A player with seeking disabled returns an empty seekable list. |
| `getVolume`, `setVolume`, `getMuted`, `setMuted`, `getLoop`, `setLoop` | Read back the actual browser properties. Volume is 0–1. Muted and loop are booleans. Devices may reserve volume control for the operating system. |
| `getPlaybackRate`, `setPlaybackRate` | Supports 0.5× through 2×. Values outside that range reject with `RangeError`. Disabling speed control in the embed settings also disables writes through the SDK. |
| `loadVideo`, `loaded` | Switches the existing iframe to a local public embed. Pass a CuePorch work UUID, a migrated Vimeo numeric ID or decimal string, or an object with `id`. The promise returns the supplied ID after the replacement frame handshakes and its media metadata is ready. The SDK keeps subscriptions and emits `loaded` with `{id}`. Time, program tracks, cue points and viewer controls belong to the new player document. |
| `remotePlaybackPrompt`, `getRemotePlaybackAvailability`, `getRemotePlaybackState` | Eligible public embeds share the viewer device picker with the SDK. Availability is `available` or `unavailable`. State is `connecting`, `connected` or `disconnected`. The player emits the remote playback availability and connection events. Prompting requires user activation in the player and can fail when the browser or publisher does not permit casting. [Vimeo remote playback contract](https://github.com/vimeo/player.js#remoteplaybackprompt-promisevoid-error) · [Receiver fixture](../acceptance/test_archive_remote_playback.py) |
| `getVideoTitle`, `getVideoWidth`, `getVideoHeight` | The iframe title label and the native dimensions of the active rendition. The fixture reports 256 × 144. |
| `getQualities`, `getQuality`, `setQuality` | The active video's selector returns `{id, label, active}` choices. `sdr` is the standard copy, `hdr` is the available HDR copy, and eligible higher SDR copies use their shorter-edge resolution as an ID, such as `1080p` or `2160p`. These are manual selections. A successful `setQuality(id)` returns the applied ID after the rendition loads. An unknown ID rejects with `TypeError`. Without an eligible selector the list is empty and get/set reject with `NotSupportedError`. If access or the publisher setting changes on an open iframe, calls reject with `NotAllowedError`. [Player.js quality contract](https://github.com/vimeo/player.js#getqualities-promiseobject-error) · [Cross-origin quality fixture](../acceptance/test_sdr_quality.py) |
| `requestFullscreen`, `exitFullscreen`, `getFullscreen` | A publisher button can fullscreen the iframe after the player confirms the embed’s policy allows it. The test observes entry and exit from a trusted click. The SDK scopes exit to its player. |
| `requestPictureInPicture`, `exitPictureInPicture`, `getPictureInPicture` | Controls video picture-in-picture where the browser implements it. When the browser requires activation in the player, use the in-player button. The fixture exercises the SDK with a trusted click inside the frame and observes the video entering and leaving that mode. |
| `getTextTracks`, `enableTextTrack`, `disableTextTrack` | Exposes permitted captions and subtitles. Select by language and optional kind. Pass `false` as the third argument to receive cues while keeping them hidden. The test verifies the WebVTT cue, mode, picker state and errors for a missing language or kind. |
| `getAudioTracks`, `getEnabledAudioTrack`, `getDefaultAudioTrack`, `selectAudioTrack`, `selectDefaultAudioTrack` | Exposes the embed’s alternate audio choices. CuePorch’s dubbed and description tracks map to `translation` and `descriptions`. The main track language can be null. The test switches between decoded 440 Hz original audio and an 880 Hz dub and checks position and speed. With no permitted alternate-audio picker, the list is empty and selection rejects. |
| `unload` | Resets the current iframe to its configured starting state without removing the iframe or publisher's event subscriptions. It clears playback position, temporary cue points and viewer session settings, and re-applies the original embed parameters. The iframe still has to pass the same access checks. |
| `destroy` | Disconnects the SDK and removes the iframe, stopping playback and disposing of the embedded document. `disconnect()` alone keeps the iframe in place. |

## Events and errors

The fixture observes `play`, `playing`, `pause`, `ended`, `timeupdate`, `seeking`, `seeked`, `volumechange`, `durationchange`, `progress`, `playbackratechange`, `texttrackchange`, `cuechange` and `error`. Playback events carry `seconds`, `duration`, `percent`, `volume` and `muted`. Progress measures buffered media. Rate and track events report the active selection. Cue events carry cue text and start/end timestamps. An asynchronous media failure emits `{name, message, code}`. Rejected calls carry the applicable error name. An unavailable iframe reports `TimeoutError` if it cannot complete the handshake.

`fullscreenchange` reports `{fullscreen}`. `enterpictureinpicture` and `leavepictureinpicture` report transitions without a payload. Rejected display requests also emit `error` with `{method, name, message}`. The browser and the publisher must permit these features. The generated iframe declares `fullscreen` and `picture-in-picture`. A publisher’s permissions policy and the video’s appearance settings can each disable them. The test exercises both restrictions. A click in a different-origin publisher document does not grant activation to the player document. [Fullscreen standard](https://fullscreen.spec.whatwg.org/) · [Picture-in-picture standard](https://www.w3.org/TR/picture-in-picture/) · [HTML user activation](https://html.spec.whatwg.org/multipage/interaction.html#tracking-user-activation)

The SDK checks both the iframe window and its origin. The player checks the actual parent window and binds the handshake to its origin. The test rejects a sibling’s commands and events, rejects messages after the same iframe navigates to a different origin, denies an unapproved publisher, and verifies that withdrawal denies the existing video, caption and alternate-audio requests. Browser-buffered bytes may remain playable until another fetch is required.

`qualitychange` carries `{quality}` after either the viewer or publisher selects a playable rendition. The fixture decodes 1080p and 2160p on an independent publisher origin, verifies both ways of switching, and checks that `loadVideo` resets the selection and preserves subscriptions. A failed preparation keeps standard playback available. Availability depends on the current publisher controls, access policy, source, audio selection and browser format support. [Player.js quality event](https://github.com/vimeo/player.js#qualitychange) · [Cross-origin quality fixture](../acceptance/test_sdr_quality.py)

## Other integration points

- Use `loadVideo` between public, playable CuePorch embeds on the same host. It honors the publisher domain on both videos and needs the publisher origin supplied by the generated embed's referrer policy. Missing, private, gated and withdrawn videos produce the same `PrivacyError`. Authorization failures leave the current iframe in place. If a replacement frame fails after navigation, the promise rejects. For unlisted, password or registration workflows, build the destination iframe using its own authorized URL.
- The tables above list the implemented methods and events. Synchronized timing, appearance and color editing, interactive overlays, and Vimeo social events are outside this SDK. Unlisted, password and registration workflows remain part of the player page.
- Eligible public watch pages and embeds show **Cast** or **AirPlay** when the browser reports an available receiver. The button opens the browser’s picker from a viewer click. Operators can disable the control per surface. Unlisted, domain-restricted, registration-gated, region-restricted and DRM-protected video is ineligible. Headless tests used real embed playback and simulated the standard and WebKit picker contracts, including unavailable receivers and rejected requests. Physical receiver discovery, playback and disconnect remain unverified. [Remote Playback standard](https://www.w3.org/TR/remote-playback/) · [WebKit AirPlay controls](https://developer.apple.com/documentation/webkitjs/adding_an_airplay_button_to_your_safari_media_controls)
- Use **Video file links** for eligible direct HLS, DASH and MP4 delivery. These links have separate authorization and revocation rules. The iframe API exposes rendition choices and keeps signed media URLs inside the iframe. A cut with alternate audio also gets one MP4 per dubbed, described or commentary track after the links are prepared; the adaptive HLS and DASH links carry the primary audio. [Direct video file links](../USER-MANUAL.md#direct-video-file-links)
