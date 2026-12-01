# CuePorch Library for Adobe Express

The add-on copies a Library video into the current Adobe Express page and saves the current page’s MP4 rendition back to a selected CuePorch workspace and folder. Exports arrive as private Library videos. The add-on uses the Adobe Express Add-on SDK’s UI runtime for both operations. [Video import](https://developer.adobe.com/express/add-ons/docs/guides/learn/how-to/use-videos) · [Page renditions](https://developer.adobe.com/express/add-ons/docs/guides/learn/how-to/create-renditions)

## Workspace and development setup

- Run the matching CuePorch source build. Set `CUEPORCH_ADOBE_EXPRESS_ADDON_ORIGINS` to the exact add-on panel origin and restart the workspace service. For Adobe’s default local developer server this is `https://localhost:5241`. Multiple explicitly authorized origins can be separated by commas. Use the add-on panel’s origin, which may differ from the Adobe Express editor’s origin.
- In Adobe’s plain JavaScript add-on project, put this directory’s `manifest.json`, `index.html`, and generated `panel.js` in `src` and load it through Adobe’s Add-on Development panel. Rebuild `panel.js` from `panel.ts` with the repository’s TypeScript compiler and this directory’s `tsconfig.json`. The bundle has no CuePorch credentials. [Adobe development setup](https://developer.adobe.com/express/add-ons/docs/guides/getting-started/local-development/dev-tooling)
- Enter the CuePorch workspace origin in the add-on. Choose **Add a Library video** or **Export current page to Library**. The participating workspace window uses your signed-in Owner or Administrator session, or accepts an operator credential when no authorized session is active. Select a video or a destination folder to start the transfer.
- Operators can enable **Require approval for Adobe Express transfers** in the workspace approval settings. This adds a confirmation button after selection. The setting starts off. Existing sign-in, media eligibility, and origin restrictions apply in both modes.

CuePorch rechecks workspace access and eligible media at transfer time. Protected, held, creator Private Mode, and recently deleted videos are excluded. Workspace permissions for outbound sharing apply to Library copies. The add-on receives the selected video bytes and never receives CuePorch sign-in credentials or persistent file links. Removing an item’s access prevents future transfers from CuePorch. Copies already made into an Adobe Express document are controlled in that document.

Source acceptance uses a local simulated Adobe Express host in headless Chromium with real MP4 media. Loading in Adobe’s hosted developer session and Adobe marketplace distribution remain unverified.
