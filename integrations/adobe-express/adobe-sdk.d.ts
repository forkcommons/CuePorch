declare module "https://express.adobe.com/static/add-on-sdk/sdk.js" {
  export interface VideoRendition {blob: Blob; title: string}
  const sdk: {
    ready: Promise<void>;
    constants: {
      Range: {currentPage: "currentPage"};
      RenditionFormat: {mp4: "video/mp4"};
      RenditionIntent: {export: "export"};
    };
    app: {
      document: {
        addVideo(data: Blob, attributes: {title: string}): Promise<void>;
        exportAllowed(): Promise<boolean>;
        createRenditions(options: {range: "currentPage"; format: "video/mp4"}, intent: "export"): Promise<VideoRendition[]>;
      };
    };
  };
  export default sdk;
}
