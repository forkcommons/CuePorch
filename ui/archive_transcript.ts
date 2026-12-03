interface Cue {start: number; text: string}

const transcript = document.querySelector<HTMLDetailsElement>("[data-archive-transcript]")!;
const language = transcript.querySelector("select")!;
const search = transcript.querySelector("input")!;
const status = transcript.querySelector<HTMLElement>("[role=status]")!;
const list = transcript.querySelector("ol")!;
const video = document.querySelector("video")!;
let cues: Cue[] = [];
let current: AbortController | undefined;
let active: HTMLElement | undefined;

function follow() {
  let found: HTMLElement | undefined;
  let start = -1;
  for (const row of list.children) {
    const at = Number((row as HTMLElement).dataset.start);
    if (at <= video.currentTime * 1000 && at >= start) {
      found = row as HTMLElement;
      start = at;
    }
  }
  if (found === active) return;
  active?.removeAttribute("aria-current");
  active = found;
  active?.setAttribute("aria-current", "true");
}

function render() {
  const query = search.value.trim().toLocaleLowerCase();
  const rows = document.createDocumentFragment();
  for (const cue of cues) {
    if (!cue.text.toLocaleLowerCase().includes(query)) continue;
    const row = document.createElement("li");
    row.dataset.start = String(cue.start);
    const seconds = Math.floor(cue.start / 1000);
    const time = Math.floor(seconds / 60) + ":" + String(seconds % 60).padStart(2, "0");
    if (transcript.dataset.seek === "yes") {
      const jump = document.createElement("button");
      jump.type = "button";
      jump.textContent = time;
      jump.onclick = () => {
        video.currentTime = cue.start / 1000;
        follow();
      };
      row.append(jump, " ", cue.text);
    } else {
      row.textContent = time + " " + cue.text;
    }
    rows.append(row);
  }
  list.replaceChildren(rows);
  active = undefined;
  follow();
  status.textContent = list.children.length ? "" : "No matching transcript lines.";
}

async function load() {
  current?.abort();
  const request = current = new AbortController();
  cues = [];
  list.replaceChildren();
  status.textContent = "Loading transcript…";
  try {
    const response = await fetch(language.value, {signal: request.signal});
    if (!response.ok) throw new Error();
    const body: {cues: Cue[]} = await response.json();
    if (request.signal.aborted) return;
    cues = body.cues.map(cue => ({
      start: cue.start,
      text: new VTTCue(0, 1, cue.text).getCueAsHTML().textContent ?? "",
    }));
    render();
  } catch {
    if (!request.signal.aborted) status.textContent = "The transcript is unavailable.";
  }
}

language.onchange = () => { void load(); };
search.oninput = () => { if (cues.length) render(); };
transcript.ontoggle = () => { if (transcript.open) void load(); };
video.addEventListener("timeupdate", follow);
