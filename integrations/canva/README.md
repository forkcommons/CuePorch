# CuePorch for Canva

The file workflow uses Canva's native **Uploads** and **Share → Download → MP4 Video**. Upload a copy downloaded using CuePorch's Library permissions. Save finished designs into the configured editor-export folder or upload the MP4 directly into CuePorch. The receiving Library entry is private when sent through automatic editor intake.

To run the optional development app inside Canva, create a design-editor app in the Canva Developer Portal using the official Apps SDK starter. Copy `app.tsx` and `workflow.ts` into its design-editor intent folder, replacing its sample `app.tsx`. Keep the starter's entry point and build scripts. Enable `canva:design:content:read`, `canva:design:content:write`, and `canva:asset:private:write` for the app. Preview it in a design using Canva's development workflow.

In CuePorch, use **Video file links → Prepare file links** for a cut you can distribute as a public download. Paste an HTTPS **Download MP4** URL, a separately hosted HTTPS thumbnail that Canva can fetch with CORS, and a short description. Use a file under 100 MB. The design app sends these addresses only when you choose **Add video to Canva**. Canva's servers must be able to reach the site. Use native local-file upload for an authorized private or loopback-only copy. Canva keeps a copy in its own library. Revoking CuePorch's direct file links stops future fetching without deleting existing Canva assets.

Choose **Prepare MP4 export**, finish Canva's built-in export, then choose **Open MP4 download**. Save the file in the configured folder. The app uses Canva's export dialog and native external opener, with no transfer of workspace credentials.

[Canva app setup](https://www.canva.dev/docs/apps/quickstart/) · [Video assets](https://www.canva.dev/docs/apps/creating-videos/) · [Asset size and CORS](https://www.canva.dev/docs/apps/uploading-assets/) · [Export dialog](https://www.canva.dev/docs/apps/api/latest/design-request-export/) · [External opener](https://www.canva.dev/docs/apps/api/latest/platform-request-open-external-url/)
