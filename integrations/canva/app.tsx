import React, {useState} from "react";
import {upload, type VideoRef} from "@canva/asset";
import {addElementAtPoint, requestExport} from "@canva/design";
import {requestOpenExternalUrl} from "@canva/platform";
import {editorHost, insertCuePorchVideo, prepareCanvaExport} from "./workflow";

const host = editorHost<VideoRef>({upload, addElementAtPoint, requestExport, requestOpenExternalUrl});

export function App() {
  const [notice, setNotice] = useState("");
  const [working, setWorking] = useState(false);
  const [files, setFiles] = useState<string[]>([]);

  async function run(action: () => Promise<void>) {
    if (working) return;
    setWorking(true);
    setNotice("");
    try {
      await action();
    } catch (error) {
      setNotice(error instanceof Error ? error.message : "Canva could not complete this action.");
    } finally {
      setWorking(false);
    }
  }

  return <main>
    <h1>CuePorch</h1>
    <form onSubmit={event => {
      event.preventDefault();
      const form = new FormData(event.currentTarget);
      void run(async () => {
        await insertCuePorchVideo(host, {
          video: String(form.get("video")), thumbnail: String(form.get("thumbnail")),
          description: String(form.get("description")), generated: form.has("generated"),
        });
        setNotice("Video added to the design.");
      });
    }}>
      <h2>Add a video to Canva</h2>
      <p>Use public, downloadable media you have permission to copy into Canva. The thumbnail host must allow Canva to load the image.</p>
      <p><label>Download MP4 URL <input name="video" type="url" required /></label></p>
      <p><label>Thumbnail image URL <input name="thumbnail" type="url" required /></label></p>
      <p><label>Video description <input name="description" required /></label></p>
      <p><label><input name="generated" type="checkbox" /> Created or substantially altered with AI</label></p>
      <button disabled={working}>Add video to Canva</button>
    </form>
    <h2>Export an MP4 to CuePorch</h2>
    <p>Save the exported MP4 into your watched editor-export folder or upload it to the Library.</p>
    <button disabled={working} onClick={() => void run(async () => {
      setFiles([]);
      const exported = await prepareCanvaExport(host);
      setFiles(exported);
      if (!exported.length) setNotice("No video exported.");
    })}>Prepare MP4 export</button>
    {files.map((url, index) => <button key={url} disabled={working} onClick={() => void run(async () => {
      if (!await host.openUrl(url)) setNotice("Download canceled.");
    })}>Open MP4 download {files.length > 1 ? index + 1 : ""}</button>)}
    <p role="status">{notice}</p>
  </main>;
}
