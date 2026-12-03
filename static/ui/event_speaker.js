import { gather, speakerRequest, SpeakerRequestError } from "./speaker_connection.js";
import { speakerChat } from "./speaker_chat.js";
import { readStudioImage } from "./live_slides.js";
import { StudioPrompter } from "./studio_prompter.js";
const endpoint = document.body.dataset.speakerEndpoint;
const button = (id) => document.getElementById(id);
const join = button("joinSpeaker"), joinAudio = button("joinSpeakerAudio"), camera = button("toggleSpeakerCamera"), mic = button("toggleSpeakerMic"), leave = button("leaveSpeaker");
const preview = document.querySelector("#guestSpeakerPreview");
const deviceCheck = document.querySelector("#guestDeviceCheck");
const micLevel = document.querySelector("#guestMicLevel");
const micStatus = document.querySelector("#guestMicStatus");
const status = document.querySelector("#guestSpeakerStatus");
const name = document.querySelector("#guestSpeakerName");
const presentation = document.querySelector("#guestPresentation");
const slideProgram = document.querySelector("#guestSlideProgram");
const slidePreview = document.querySelector("#guestSlidePreview");
const slideNumber = document.querySelector("#guestSlideNumber");
const slideUpload = document.querySelector("#guestSlideUpload");
const uploadStatus = document.querySelector("#guestSlideUploadStatus");
const previousSlide = button("previousGuestSlide"), nextSlide = button("nextGuestSlide");
const slidesPath = `${endpoint}/slides`;
const invite = location.hash.substring(1);
const storageKey = `cueporch-speaker:${endpoint}`;
let token = sessionStorage.getItem(storageKey) || "";
let stream = null;
let connection = null;
let revision = null;
let setup = false;
let timer = 0;
let disconnectedAt = 0;
let shownSlide = null;
let currentImage = "";
let imageRequest;
let movingSlide = false;
let meterContext = null;
let meterSource = null;
let meter = null;
let meterFrame = 0;
let meterSamples = new Float32Array(0);
let meterStarted = 0;
let heardSignal = false;
let micBlocked = false;
const chat = speakerChat(endpoint, () => token);
const prompter = new StudioPrompter(() => stream?.getAudioTracks().find(track => track.enabled && track.readyState === "live"), () => token, endpoint + "/teleprompter/voice");
let previousFrame = performance.now();
function scrollPrompt(now) {
    prompter.scroll(now - previousFrame);
    previousFrame = now;
    requestAnimationFrame(scrollPrompt);
}
requestAnimationFrame(scrollPrompt);
function stop() {
    clearTimeout(timer);
    stopMicCheck();
    connection?.close();
    connection = null;
    revision = null;
    stream?.getTracks().forEach(track => track.stop());
    stream = null;
    preview.srcObject = null;
    preview.hidden = camera.hidden = mic.hidden = leave.hidden = true;
    chat.show(false);
    presentation.hidden = true;
    prompter.show(false);
    showSlides(null);
}
function message(error) { status.textContent = error instanceof Error ? error.message : String(error); }
function mediaMessage(error, microphoneOnly) {
    if (!(error instanceof Error))
        return String(error);
    const device = microphoneOnly ? "microphone" : "camera or microphone";
    const again = microphoneOnly ? "Join with microphone only" : "Join with camera and mic";
    switch (error.name) {
        case "NotAllowedError":
        case "SecurityError":
            return `${microphoneOnly ? "Microphone" : "Camera or microphone"} access was blocked. Allow access in this browser, then select ${again} again.`;
        case "NotFoundError":
            return `No ${device} was found. Connect a device, then select ${again} again.`;
        case "NotReadableError":
            return `The ${device} is busy in another app. Close that app, then select ${again} again.`;
        case "OverconstrainedError":
            return `This browser cannot use the selected ${microphoneOnly ? "microphone" : "camera or microphone"}. Choose another device, then select ${again}.`;
        default:
            return error.message;
    }
}
function setMicStatus(text) {
    if (micStatus.textContent !== text)
        micStatus.textContent = text;
}
function stopMicCheck() {
    cancelAnimationFrame(meterFrame);
    meterSource?.disconnect();
    meter?.disconnect();
    if (meterContext)
        void meterContext.close().catch(() => { });
    meterContext = meterSource = meter = null;
    meterFrame = 0;
    micBlocked = false;
    micLevel.value = 0;
    deviceCheck.hidden = true;
}
function checkMic() {
    const track = stream?.getAudioTracks()[0];
    if (!track) {
        micLevel.value = 0;
        setMicStatus("No microphone is available. Select Leave speaker room, check the device, then join again.");
        return;
    }
    if (track.readyState === "ended") {
        micLevel.value = 0;
        setMicStatus("Microphone disconnected. Select Leave speaker room, reconnect the device, then join again.");
        return;
    }
    if (!track.enabled) {
        micLevel.value = 0;
        setMicStatus("Microphone is muted. Select Unmute microphone to check it.");
        micBlocked = true;
        meterFrame = requestAnimationFrame(checkMic);
        return;
    }
    if (track.muted) {
        micLevel.value = 0;
        setMicStatus("Microphone is muted by the browser or system. Unmute it, then check again.");
        micBlocked = true;
        meterFrame = requestAnimationFrame(checkMic);
        return;
    }
    if (micBlocked && meter) {
        micBlocked = false;
        heardSignal = false;
        meterStarted = performance.now();
        setMicStatus("Checking the microphone…");
    }
    if (!meter)
        return;
    meter.getFloatTimeDomainData(meterSamples);
    let energy = 0;
    for (const sample of meterSamples)
        energy += sample * sample;
    const level = Math.min(1, 4 * Math.sqrt(energy / meterSamples.length));
    micLevel.value = level;
    const now = performance.now();
    if (level > 0.02) {
        heardSignal = true;
        setMicStatus("Microphone is picking up sound. This is a local check only.");
    }
    else if (!heardSignal && now - meterStarted > 3500) {
        setMicStatus("No microphone signal yet. Check the selected microphone or unmute it.");
    }
    meterFrame = requestAnimationFrame(checkMic);
}
function startMicCheck(media) {
    stopMicCheck();
    deviceCheck.hidden = false;
    meterStarted = performance.now();
    heardSignal = false;
    setMicStatus("Checking the microphone…");
    const track = media.getAudioTracks()[0];
    if (!track) {
        setMicStatus("No microphone was shared. Leave the speaker room, allow microphone access, then join again.");
        return;
    }
    try {
        meterContext = new AudioContext();
        meterSource = meterContext.createMediaStreamSource(new MediaStream([track]));
        meter = meterContext.createAnalyser();
        meter.fftSize = 512;
        meterSource.connect(meter);
        const silent = meterContext.createGain();
        silent.gain.value = 0;
        meter.connect(silent).connect(meterContext.destination);
        meterSamples = new Float32Array(meter.fftSize);
        void meterContext.resume().catch(() => { });
        meterFrame = requestAnimationFrame(checkMic);
    }
    catch {
        setMicStatus("The microphone could not be checked in this browser. Use Speaker chat to coordinate with the producer.");
    }
}
function releaseSlideImage() {
    imageRequest?.abort();
    if (currentImage)
        URL.revokeObjectURL(currentImage);
    currentImage = "";
    slidePreview.removeAttribute("src");
    slidePreview.hidden = true;
}
function showSlides(next) {
    if (!next || next.id !== shownSlide?.id)
        releaseSlideImage();
    else if (next.revision < shownSlide.revision)
        return;
    else if (next.revision === shownSlide.revision && (currentImage || imageRequest))
        return;
    shownSlide = next;
    slideProgram.hidden = !next;
    if (!next)
        return;
    previousSlide.disabled = next.page === 0;
    nextSlide.disabled = next.page + 1 >= next.pages;
    slideNumber.textContent = `Slide ${next.page + 1} of ${next.pages}`;
    imageRequest?.abort();
    const pending = new AbortController();
    imageRequest = pending;
    void readStudioImage(`${slidesPath}/${next.id}/${next.revision}`, token, AbortSignal.any([pending.signal, AbortSignal.timeout(6000)])).then(({ url }) => {
        if (imageRequest !== pending || shownSlide !== next) {
            URL.revokeObjectURL(url);
            return;
        }
        if (currentImage)
            URL.revokeObjectURL(currentImage);
        currentImage = url;
        slidePreview.src = url;
        slidePreview.hidden = false;
    }).catch(() => {
        if (imageRequest === pending)
            releaseSlideImage();
    }).finally(() => { if (imageRequest === pending)
        imageRequest = undefined; });
}
async function turnSlide(direction) {
    if (!shownSlide || movingSlide)
        return;
    const { id, revision } = shownSlide;
    movingSlide = true;
    try {
        const next = await speakerRequest(slidesPath, token, "PUT", { id, revision, direction });
        if (shownSlide?.id === id)
            showSlides(next);
    }
    catch (error) {
        if (error instanceof SpeakerRequestError && error.status === 404) {
            if (shownSlide?.id === id)
                showSlides(null);
        }
        else {
            slideNumber.textContent = String(error);
        }
    }
    finally {
        movingSlide = false;
    }
}
previousSlide.onclick = () => void turnSlide(-1);
nextSlide.onclick = () => void turnSlide(1);
slideUpload.onsubmit = async (event) => {
    event.preventDefault();
    const submit = slideUpload.querySelector("button");
    if (submit.disabled)
        return;
    submit.disabled = true;
    uploadStatus.textContent = "Preparing the presentation…";
    try {
        const response = await fetch(slidesPath, { method: "POST", headers: { Authorization: `Bearer ${token}` },
            body: new FormData(slideUpload), signal: AbortSignal.timeout(145000) });
        if (!response.ok) {
            const detail = new DOMParser().parseFromString(await response.text(), "text/html").querySelector("p")?.textContent;
            throw new Error(detail || "The presentation could not be shared.");
        }
        const { title } = await response.json();
        slideUpload.reset();
        uploadStatus.textContent = `Shared ${title} with the producer.`;
    }
    catch (error) {
        uploadStatus.textContent = error instanceof Error ? error.message : String(error);
    }
    finally {
        submit.disabled = false;
    }
};
async function makeOffer(state, media) {
    connection?.close();
    disconnectedAt = 0;
    const peer = new RTCPeerConnection({ iceServers: state.ice });
    connection = peer;
    for (const track of media.getTracks())
        peer.addTrack(track, media);
    try {
        const offer = await gather(peer, await peer.createOffer());
        if (stream !== media || connection !== peer)
            return;
        revision = (await speakerRequest(endpoint, token, "PUT", { offer })).revision;
    }
    catch (error) {
        peer.close();
        if (connection === peer)
            connection = null;
        throw error;
    }
}
async function update() {
    const media = stream;
    if (!media)
        return;
    try {
        const state = await speakerRequest(endpoint, token);
        if (stream !== media)
            return;
        name.textContent = state.name;
        name.hidden = false;
        chat.show(state.admitted);
        presentation.hidden = !state.admitted;
        prompter.show(state.admitted);
        showSlides(state.slides);
        if (!state.admitted) {
            status.textContent = "Waiting for the producer to admit you.";
            return;
        }
        const health = connection?.connectionState;
        if (health === "disconnected")
            disconnectedAt ||= performance.now();
        else
            disconnectedAt = 0;
        if (!connection || health === "failed" || (disconnectedAt && performance.now() - disconnectedAt > 7000)) {
            await makeOffer(state, media);
            status.textContent = "Connecting to the producer.";
            return;
        }
        if (state.revision === revision && state.answer && !connection.remoteDescription) {
            await connection.setRemoteDescription({ type: "answer", sdp: state.answer });
        }
        status.textContent = connection.connectionState === "connected"
            ? (state.on_air ? "You are on air." : "Connected to the speaker room. Your feed is off air.")
            : "Connecting to the producer.";
    }
    catch (error) {
        if (error instanceof SpeakerRequestError && error.status === 404) {
            stop();
            sessionStorage.removeItem(storageKey);
            status.textContent = "Your speaker invitation expired or was removed.";
        }
        else {
            message(error);
        }
    }
    finally {
        if (stream === media)
            timer = window.setTimeout(() => void update(), 1500);
    }
}
async function startJoin(microphoneOnly) {
    if (setup || stream)
        return;
    setup = join.disabled = joinAudio.disabled = true;
    try {
        if (!navigator.mediaDevices) {
            throw new Error(`Open the secure speaker link to use ${microphoneOnly ? "a microphone" : "a camera and microphone"}.`);
        }
        stream = await navigator.mediaDevices.getUserMedia(microphoneOnly ? { audio: true } : { video: true, audio: true });
        if (!token) {
            token = (await speakerRequest(endpoint, invite, "POST")).session;
            sessionStorage.setItem(storageKey, token);
            history.replaceState(null, "", location.pathname);
        }
        preview.srcObject = microphoneOnly ? null : stream;
        preview.hidden = microphoneOnly;
        camera.hidden = microphoneOnly;
        mic.hidden = leave.hidden = false;
        startMicCheck(stream);
        join.hidden = joinAudio.hidden = true;
        void update();
    }
    catch (error) {
        stop();
        message(mediaMessage(error, microphoneOnly));
    }
    finally {
        setup = join.disabled = joinAudio.disabled = false;
    }
}
join.onclick = () => void startJoin(false);
joinAudio.onclick = () => void startJoin(true);
function toggle(kind, control, on, off) {
    const track = stream?.getTracks().find(item => item.kind === kind);
    if (!track)
        return;
    track.enabled = !track.enabled;
    control.textContent = track.enabled ? on : off;
}
camera.onclick = () => toggle("video", camera, "Turn camera off", "Turn camera on");
mic.onclick = () => {
    toggle("audio", mic, "Mute microphone", "Unmute microphone");
    void meterContext?.resume().catch(() => { });
    prompter.setContext(false, false);
};
leave.onclick = async () => {
    stop();
    sessionStorage.removeItem(storageKey);
    try {
        await speakerRequest(endpoint, token, "DELETE");
        status.textContent = "You left the speaker room.";
    }
    catch (error) {
        message(error);
    }
};
window.addEventListener("pagehide", () => { stop(); chat.close(); });
if (!token && !invite) {
    join.disabled = joinAudio.disabled = true;
    status.textContent = "Open the complete invitation link to join.";
}
