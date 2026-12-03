import {mediaPreview, type CameraVisual} from "./recording_composition.js";
import {gather, speakerRequest, SpeakerRequestError} from "./speaker_connection.js";
import {speakerChat} from "./speaker_chat.js";

interface Speaker {
  id: string; name: string; revision: string | null; admitted: boolean; joined: boolean;
  on_air: boolean; connected: boolean; needs_answer: boolean;
}
interface Room {review: boolean; speakers: Speaker[];}
interface Feed {
  revision: string; pc: RTCPeerConnection; stream: MediaStream; preview: CameraVisual | null;
  health?: HTMLParagraphElement; measuring?: boolean;
  previousVideo?: Pick<RTCInboundRtpStreamStats, "id" | "timestamp" | "bytesReceived">;
}

function microphoneOnlyPreview(name: string) {
  const canvas = document.createElement("canvas");
  canvas.width = 480;
  canvas.height = 270;
  canvas.setAttribute("role", "img");
  const context = canvas.getContext("2d");
  if (context) {
    context.fillStyle = "#101827";
    context.fillRect(0, 0, canvas.width, canvas.height);
    context.textAlign = "center";
    context.fillStyle = "#9db8ff";
    context.font = "600 20px system-ui, sans-serif";
    context.fillText("MICROPHONE ONLY", canvas.width / 2, 112);
    context.fillStyle = "#f8fafc";
    context.font = "600 30px system-ui, sans-serif";
    context.fillText(name.length > 34 ? name.slice(0, 33) + "…" : name, canvas.width / 2, 156);
    context.fillStyle = "#94a3b8";
    context.font = "400 18px system-ui, sans-serif";
    context.fillText("No camera", canvas.width / 2, 192);
  }
  return canvas;
}

export function setupSpeakers(path: string, credential: () => string, onChange: () => void) {
  const panel = document.querySelector<HTMLDetailsElement>("#studioSpeakers")!;
  const roster = panel.querySelector<HTMLOListElement>("#studioSpeakerList")!;
  const invite = panel.querySelector<HTMLFormElement>("#inviteSpeaker")!;
  const link = panel.querySelector<HTMLInputElement>("#studioSpeakerLink")!;
  const review = panel.querySelector<HTMLInputElement>("#reviewSpeakers")!;
  const inviteName = invite.elements.namedItem("name") as HTMLInputElement;
  const status = panel.querySelector<HTMLElement>("#studioSpeakerStatus")!;
  const chat = speakerChat(path, credential);
  const feeds = new Map<string, Feed>();
  const connecting = new Map<string, string>();
  let room: Room | null = null;
  let refreshBusy = false;
  let editBusy = false;
  let closed = false;
  let lastSeen = 0;
  let rendered = "";

  function api<T>(suffix = "", method = "GET", data?: object) {
    return speakerRequest<T>(path + suffix, credential(), method, data);
  }

  function report(error: unknown) { status.textContent = error instanceof Error ? error.message : String(error); }

  function remove(id: string) {
    const feed = feeds.get(id);
    if (!feed) return;
    feeds.delete(id);
    feed.pc.close();
    feed.stream.getTracks().forEach(track => track.stop());
    if (feed.preview) {
      feed.preview.remove();
      if (feed.preview instanceof HTMLVideoElement) feed.preview.srcObject = null;
    }
  }

  function connectedFeeds() {
    return (room?.speakers || []).flatMap(speaker => {
      const feed = feeds.get(speaker.id);
      return feed && feed.pc.connectionState === "connected" && feed.stream.getTracks().length
        ? [{id: speaker.id, name: speaker.name, stream: feed.stream, preview: feed.preview, onAir: speaker.on_air}]
        : [];
    });
  }

  function activeFeeds() {
    return connectedFeeds().filter(feed => feed.onAir);
  }

  function action(label: string, when: () => Promise<void>, disabled = false) {
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = label;
    button.disabled = disabled;
    button.onclick = () => void edit(when);
    return button;
  }

  function render() {
    const state = room?.speakers || [];
    const rosterState = JSON.stringify(state.map(speaker => {
      const feed = feeds.get(speaker.id);
      return [speaker, feed?.pc.connectionState, Boolean(feed?.preview)];
    }));
    if (rosterState === rendered) return;
    rendered = rosterState;
    const focused = document.activeElement?.closest<HTMLElement>("[data-speaker]")?.dataset.speaker;
    const focusText = document.activeElement?.textContent;
    roster.replaceChildren(...state.map(speaker => {
      const row = document.createElement("li");
      row.dataset.speaker = speaker.id;
      const feed = feeds.get(speaker.id);
      const connection = feed?.pc.connectionState;
      const ready = connection === "connected";
      const microphoneOnly = feed?.preview instanceof HTMLCanvasElement;
      const label = document.createElement("p");
      label.textContent = `${speaker.name}${microphoneOnly ? " · Microphone only" : ""} · ${!speaker.joined ? "Invited" : !speaker.admitted ? "Waiting for admission" :
        ready ? (speaker.on_air ? "On air" : "Connected · Off air") : !speaker.connected ? "Disconnected" : "Connecting"}`;
      row.append(label);
      if (feed?.preview) {
        feed.preview.setAttribute("aria-label", `${microphoneOnly ? "Microphone-only preview" : "Preview"} of ${speaker.name}`);
        if (feed.preview instanceof HTMLVideoElement) {
          feed.preview.width = 192;
          void feed.preview.play().catch(() => {});
        } else {
          feed.preview.style.width = "192px";
          feed.preview.style.height = "auto";
        }
        row.append(feed.preview);
      }
      if (feed) {
        feed.health = undefined;
        if (ready) {
          feed.health = document.createElement("p");
          feed.health.setAttribute("aria-label", speaker.name + " connection measurements");
          feed.health.textContent = "Measuring speaker connection…";
          row.append(feed.health);
        }
      }
      const endpoint = "/" + speaker.id;
      if (speaker.joined && !speaker.admitted) row.append(action("Admit " + speaker.name, () => api(endpoint, "PUT", {admit: true})));
      if (speaker.admitted) row.append(action(`${speaker.on_air ? "Take off air" : "Put on air"} · ${speaker.name}`,
        () => api(endpoint, "PUT", {on_air: !speaker.on_air}), !ready));
      row.append(action("Remove " + speaker.name, () => api(endpoint, "DELETE")));
      return row;
    }));
    if (focused) {
      const item = [...roster.children].find(row => (row as HTMLElement).dataset.speaker === focused);
      [...(item?.querySelectorAll("button") || [])].find(button => button.textContent === focusText)?.focus();
    }
    onChange();
  }

  async function connect(speaker: Speaker, revision: string) {
    const suffix = "/" + speaker.id;
    connecting.set(speaker.id, revision);
    let feed: Feed | undefined;
    try {
      const offer = await api<{revision: string; offer: string; ice: RTCIceServer[]}>(suffix);
      if (closed || offer.revision !== revision) return;
      const pc = new RTCPeerConnection({iceServers: offer.ice});
      const stream = new MediaStream();
      feed = {revision, pc, stream, preview: null};
      const into = feed;
      feeds.set(speaker.id, into);
      pc.ontrack = ({track}) => {
        if (feeds.get(speaker.id) !== into) return;
        into.stream.addTrack(track);
        track.addEventListener("ended", onChange, {once: true});
        if (into.stream.getVideoTracks().length && !(into.preview instanceof HTMLVideoElement)) {
          if (into.preview) into.preview.remove();
          into.preview = mediaPreview(into.stream);
        } else if (!into.preview && into.stream.getAudioTracks().length) {
          into.preview = microphoneOnlyPreview(speaker.name);
        }
        render();
        onChange();
      };
      pc.onconnectionstatechange = () => {
        if (feeds.get(speaker.id) === into) render();
      };
      await pc.setRemoteDescription({type: "offer", sdp: offer.offer});
      const answer = await gather(pc, await pc.createAnswer());
      if (feeds.get(speaker.id) === into) await api(suffix, "PUT", {revision, answer});
    } catch (error) {
      if (feed && feeds.get(speaker.id) === feed) remove(speaker.id);
      if (!(error instanceof SpeakerRequestError && [404, 409].includes(error.status))) report(error);
    } finally {
      if (connecting.get(speaker.id) === revision) connecting.delete(speaker.id);
      render();
    }
  }

  async function refresh() {
    if (closed || refreshBusy || !credential()) return;
    refreshBusy = true;
    try {
      const result = await api<Room>();
      if (closed) return;
      room = result;
      chat.show(panel.open);
      lastSeen = performance.now();
      if (!editBusy) review.checked = result.review;
      for (const [id, feed] of feeds) {
        if (!result.speakers.some(speaker => speaker.id === id && speaker.revision === feed.revision && speaker.connected)) remove(id);
      }
      for (const speaker of result.speakers) {
        if (speaker.connected && speaker.needs_answer && speaker.revision && !feeds.has(speaker.id) && !connecting.has(speaker.id)) {
          void connect(speaker, speaker.revision);
        }
      }
      render();
    } catch (error) {
      if (performance.now() - lastSeen > 15000 || (error instanceof SpeakerRequestError && error.status === 404)) {
        room = null;
        chat.show(false);
        for (const id of feeds.keys()) remove(id);
        render();
      }
      if (panel.open) report(error);
    } finally { refreshBusy = false; }
  }

  async function measure(feed: Feed) {
    if (!feed.health || feed.measuring || feed.pc.connectionState !== "connected") return;
    feed.measuring = true;
    try {
      if (!feed.stream.getVideoTracks().length) {
        if (feed.health) feed.health.textContent = "Microphone-only connection. No video track.";
        return;
      }
      const stats = await feed.pc.getStats();
      const values: string[] = [];
      stats.forEach((entry: RTCStats) => {
        if (entry.type === "inbound-rtp") {
          const video = entry as RTCInboundRtpStreamStats;
          if (video.kind !== "video") return;
          if (typeof video.framesPerSecond === "number") values.push(Math.round(video.framesPerSecond) + " fps");
          const previous = feed.previousVideo;
          if (previous?.id === video.id && typeof previous.bytesReceived === "number" &&
              typeof video.bytesReceived === "number" && video.timestamp > previous.timestamp) {
            const rate = 8 * (video.bytesReceived - previous.bytesReceived) / (video.timestamp - previous.timestamp);
            if (rate >= 0) values.push(rate.toFixed(1) + " kbps video");
          }
          feed.previousVideo = video;
        }
        if (entry.type === "transport") {
          const transport = entry as RTCTransportStats;
          const pair = transport.selectedCandidatePairId
            ? stats.get(transport.selectedCandidatePairId) as RTCIceCandidatePairStats | undefined
            : undefined;
          if (typeof pair?.currentRoundTripTime === "number") {
            values.push(Math.round(1000 * pair.currentRoundTripTime) + " ms round trip");
          }
        }
      });
      if (feed.health) feed.health.textContent = values.join(" · ") || "Speaker connection measurements unavailable.";
    } catch {
      if (feed.health) feed.health.textContent = "Speaker connection measurements unavailable.";
    } finally {
      feed.measuring = false;
    }
  }

  async function edit(work: () => Promise<void>) {
    if (editBusy) return;
    editBusy = true;
    try { await work(); } catch (error) { report(error); }
    finally { editBusy = false; await refresh(); }
  }

  invite.onsubmit = event => {
    event.preventDefault();
    void edit(async () => {
      const issued = await api<{link: string}>("", "POST", {name: inviteName.value});
      link.value = new URL(issued.link, document.body.dataset.publicUrl || location.origin).href;
      link.select();
      inviteName.value = "";
      status.textContent = "Invitation ready to share.";
    });
  };
  review.onchange = () => void edit(() => api("", "PUT", {review: review.checked}));
  panel.ontoggle = () => { if (panel.open) void refresh(); else chat.show(false); };
  const timer = window.setInterval(() => {
    if (panel.open || room || feeds.size) void refresh();
    if (panel.open && !document.hidden) for (const feed of feeds.values()) void measure(feed);
  }, 1500);
  return {activeFeeds, connectedFeeds, close() { closed = true; chat.close(); window.clearInterval(timer); for (const id of feeds.keys()) remove(id); }};
}
