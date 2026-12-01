interface FigmaFrame {
  type: "FRAME";
  name: string;
  parent: {type: string} | null;
  getTopLevelFrame(): FigmaFrame | undefined;
  exportAsync(options: {format: "MP4"; fps: 30; quality: "HIGH"}): Promise<Uint8Array>;
}

interface FigmaVideoShape {
  name: string;
  x: number;
  y: number;
  resize(width: number, height: number): void;
  fills: readonly {type: "VIDEO"; scaleMode: "FIT"; videoHash: string}[];
}

declare const __html__: string;
declare const figma: {
  showUI(markup: string, dimensions: {width: number; height: number}): void;
  ui: {onmessage: (message: unknown) => Promise<void>; postMessage(message: object): void};
  createVideoAsync(bytes: Uint8Array): Promise<{hash: string}>;
  createRectangle(): FigmaVideoShape;
  currentPage: {selection: readonly (
    FigmaFrame | FigmaVideoShape | {getTopLevelFrame(): FigmaFrame | undefined}
  )[]};
  viewport: {center: {x: number; y: number}; scrollAndZoomIntoView(nodes: readonly FigmaVideoShape[]): void};
};

figma.showUI(__html__, {width: 350, height: 290});
figma.ui.onmessage = async message => {
  if (!message || typeof message !== "object" || !("type" in message)) return;
  try {
    if (message.type === "import") {
      if (!("name" in message) || typeof message.name !== "string" ||
          !/\.(mp4|mov|webm)$/i.test(message.name) || !("bytes" in message) ||
          !(message.bytes instanceof Uint8Array) || !message.bytes.length || message.bytes.length > 100_000_000) {
        throw new Error("Choose an MP4, MOV, or WebM file under 100 MB.");
      }
      const video = await figma.createVideoAsync(message.bytes);
      const shape = figma.createRectangle();
      shape.name = message.name;
      shape.resize(480, 270);
      shape.x = figma.viewport.center.x - 240;
      shape.y = figma.viewport.center.y - 135;
      shape.fills = [{type: "VIDEO", scaleMode: "FIT", videoHash: video.hash}];
      figma.currentPage.selection = [shape];
      figma.viewport.scrollAndZoomIntoView([shape]);
      figma.ui.postMessage({status: "Video added to the canvas."});
    } else if (message.type === "export") {
      const [node] = figma.currentPage.selection;
      const frame = node && "getTopLevelFrame" in node
        ? ("type" in node && node.type === "FRAME" && node.parent?.type === "PAGE" ? node : node.getTopLevelFrame())
        : undefined;
      if (!frame || figma.currentPage.selection.length !== 1) {
        throw new Error("Select one animated frame or a layer within it.");
      }
      const bytes = await frame.exportAsync({format: "MP4", fps: 30, quality: "HIGH"});
      if (!bytes.length) throw new Error("Figma returned an empty video export.");
      figma.ui.postMessage({bytes, name: frame.name + ".mp4"});
    }
  } catch (error) {
    figma.ui.postMessage({status: error instanceof Error ? error.message : "Figma could not complete this action."});
  }
};
