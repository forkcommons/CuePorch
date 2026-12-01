import sdk, {type VideoRendition} from "https://express.adobe.com/static/add-on-sdk/sdk.js";

type Operation = "import" | "export";
interface Transfer {
  popup: Window;
  origin: string;
  request: string;
  operation: Operation;
  check: number;
  ready?: boolean;
  sent?: boolean;
  rendition?: VideoRendition;
}

const workspace = document.querySelector<HTMLInputElement>("#workspace")!;
const add = document.querySelector<HTMLButtonElement>("#add")!;
const save = document.querySelector<HTMLButtonElement>("#export")!;
const status = document.querySelector<HTMLElement>("#status")!;
let active: Transfer | undefined;

function workspaceOrigin() {
  const url = new URL(workspace.value);
  const local = ["localhost", "127.0.0.1", "[::1]"].includes(url.hostname);
  if ((url.protocol !== "https:" && !(local && url.protocol === "http:")) ||
      url.username || url.password || url.search || url.hash || url.pathname !== "/") {
    throw new Error("Enter the workspace’s HTTPS origin.");
  }
  return url.origin;
}

function finish(session: Transfer, message: string, close = true) {
  if (active !== session) return;
  clearInterval(session.check);
  if (close) session.popup.close();
  active = undefined;
  add.disabled = save.disabled = false;
  status.textContent = message;
}

function sendRendition(session: Transfer) {
  if (active !== session || !session.ready || !session.rendition || session.sent) return;
  session.sent = true;
  const {blob, title} = session.rendition;
  session.popup.postMessage({type: "cueporch-express-export", request: session.request, blob, title}, session.origin);
}

window.addEventListener("message", async event => {
  const session = active;
  if (!session || event.source !== session.popup || event.origin !== session.origin ||
      event.data?.request !== session.request) return;
  const data = event.data;
  if (session.operation === "export") {
    if (data.type === "cueporch-express-ready") {
      session.ready = true;
      sendRendition(session);
    } else if (data.type === "cueporch-express-saved" && session.sent) {
      finish(session, "The current page was saved to CuePorch Library.", false);
    }
  } else if (data.type === "cueporch-express-video" && !session.sent &&
      data.blob instanceof Blob && data.blob.type === "video/mp4" && data.blob.size &&
      typeof data.title === "string") {
    session.sent = true;
    try {
      await sdk.app.document.addVideo(data.blob, {title: data.title});
      finish(session, "The Library video was added to the current page.");
    } catch {
      finish(session, "Adobe Express could not add this video.");
    }
  }
});

async function launch(operation: Operation) {
  if (active) return;
  let session: Transfer | undefined;
  try {
    const origin = workspaceOrigin();
    const request = Array.from(crypto.getRandomValues(new Uint8Array(16)),
      value => value.toString(16).padStart(2, "0")).join("");
    const picker = new URL("/operator/adobe-express", origin);
    picker.search = new URLSearchParams({origin: location.origin, request, operation}).toString();
    const popup = window.open(picker, "_blank", "popup,width=640,height=700");
    if (!popup) throw new Error("Allow the CuePorch workspace window to open.");
    const check = window.setInterval(() => {
      if (popup.closed && session) finish(session, "The CuePorch transfer was closed.");
    }, 500);
    active = session = {popup, origin, request, operation, check};
    add.disabled = save.disabled = true;
    status.textContent = "Complete the transfer in the CuePorch workspace window.";
    if (operation === "export") {
      if (!await sdk.app.document.exportAllowed()) {
        throw new Error("Adobe Express does not allow exporting this document.");
      }
      const {Range, RenditionFormat, RenditionIntent} = sdk.constants;
      const [rendition] = await sdk.app.document.createRenditions(
        {range: Range.currentPage, format: RenditionFormat.mp4}, RenditionIntent.export,
      );
      if (!rendition?.blob?.size || rendition.blob.type !== "video/mp4") {
        throw new Error("Adobe Express did not return a video for the current page.");
      }
      session.rendition = rendition;
      sendRendition(session);
    }
  } catch (error) {
    const message = error instanceof Error ? error.message : "The video transfer failed.";
    if (session) finish(session, message);
    else status.textContent = message;
  }
}

sdk.ready.then(() => {
  add.onclick = () => void launch("import");
  save.onclick = () => void launch("export");
  add.disabled = save.disabled = false;
}).catch(() => { status.textContent = "The Adobe Express host is unavailable."; });
