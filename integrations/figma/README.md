# CuePorch video files for Figma

Build the development plugin from the repository root using the existing UI TypeScript compiler:

```shell
node ui/node_modules/typescript/bin/tsc --strict --target ES2022 --module none --outFile build/figma/main.js integrations/figma/main.ts
```

Create a Figma Design development plugin in Figma. Use its generated manifest and plugin ID, with the fields from `manifest.template.json`. Put that manifest, the compiled `main.js`, and `ui.html` in the same folder, then import the manifest through Figma's development plugins menu. This plugin makes no network requests.

Download an authorized MP4, MOV, or WebM copy from CuePorch. In the plugin choose **Video from CuePorch**, then **Place video in Figma**. Figma supports video placement in eligible Education, Professional, and Organization teams and accepts files up to 100 MB.

To send an animation back, select an animated top-level frame or a layer inside it, then choose **Export selected frame as MP4** and **Download MP4**. Save to your watched CuePorch editor-export folder or upload the file to the Library. Figma handles animation eligibility and encoding.

[Development manifest](https://developers.figma.com/docs/plugins/manifest/) · [Create a video](https://developers.figma.com/docs/plugins/api/properties/figma-createvideoasync/) · [Video fills](https://developers.figma.com/docs/plugins/api/Paint/) · [Export an animated frame](https://developers.figma.com/docs/plugins/api/properties/nodes-exportasync/)
