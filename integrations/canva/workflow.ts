export interface VideoSource {
  video: string;
  thumbnail: string;
  description: string;
  generated: boolean;
}

export interface CanvaHost {
  uploadVideo(source: VideoSource): Promise<void>;
  exportVideo(): Promise<readonly {url: string}[] | null>;
  openUrl(url: string): Promise<boolean>;
}

interface CanvaMethods<Ref> {
  upload(options: {
    type: "video"; mimeType: "video/mp4"; url: string; thumbnailImageUrl: string;
    aiDisclosure: "none" | "app_generated";
  }): Promise<{ref: Ref}>;
  addElementAtPoint(options: {
    type: "video"; ref: Ref; altText: {text: string; decorative: false};
  }): Promise<void>;
  requestExport(options: {acceptedFileTypes: [{type: "video"; zipped: "never"}]}):
    Promise<{status: "completed"; exportBlobs: readonly {url: string}[]} | {status: "aborted"}>;
  requestOpenExternalUrl(options: {url: string}): Promise<{status: "completed" | "aborted"}>;
}

export function editorHost<Ref>(sdk: CanvaMethods<Ref>): CanvaHost {
  return {
    async uploadVideo({video, thumbnail, description, generated}) {
      const asset = await sdk.upload({
        type: "video", mimeType: "video/mp4", url: video, thumbnailImageUrl: thumbnail,
        aiDisclosure: generated ? "app_generated" : "none",
      });
      await sdk.addElementAtPoint({type: "video", ref: asset.ref, altText: {text: description, decorative: false}});
    },
    async exportVideo() {
      const result = await sdk.requestExport({acceptedFileTypes: [{type: "video", zipped: "never"}]});
      return result.status === "completed" ? result.exportBlobs : null;
    },
    async openUrl(url) {
      return (await sdk.requestOpenExternalUrl({url: httpsUrl(url)})).status === "completed";
    },
  };
}

function httpsUrl(value: string) {
  let url: URL;
  try {
    url = new URL(value.trim());
  } catch {
    throw new Error("Enter a complete HTTPS address.");
  }
  if (url.protocol !== "https:" || url.username || url.password || url.hash) {
    throw new Error("Enter a complete HTTPS address.");
  }
  return url.href;
}

export async function insertCuePorchVideo(host: CanvaHost, source: VideoSource) {
  const video = httpsUrl(source.video);
  const url = new URL(video);
  if (!/^\/file-links\/[a-f0-9-]{36}\/\d+p\.mp4$/.test(url.pathname) ||
      url.search !== "?download=1") {
    throw new Error("Copy the Download MP4 URL from CuePorch Video file links.");
  }
  const description = source.description.trim();
  if (!description) throw new Error("Describe the video for accessibility.");
  await host.uploadVideo({video, thumbnail: httpsUrl(source.thumbnail), description, generated: source.generated});
}

export async function prepareCanvaExport(host: CanvaHost) {
  const files = await host.exportVideo();
  return files?.map(({url}) => httpsUrl(url)) ?? [];
}
