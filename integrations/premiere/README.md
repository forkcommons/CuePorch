# CuePorch Review for Premiere Pro

CuePorch 0.3.0 development source includes a UXP panel for Adobe Premiere Pro 25.6 or newer. It imports open CuePorch review threads as markers and exports the active sequence for private Library intake.

## Prepare a development copy

From the CuePorch repository root, install the UI dependencies and compile the panel with the same TypeScript compiler as the CuePorch browser interface.

```sh
npm --prefix ui ci --ignore-scripts --no-audit
node ui/node_modules/typescript/bin/tsc --strict --target ES2022 --module commonjs --outDir build/premiere-panel integrations/premiere/panel.ts
node -e "for (const f of ['manifest.json','index.html']) require('node:fs').copyFileSync('integrations/premiere/'+f,'build/premiere-panel/'+f)"
```

Open the generated manifest in Adobe UXP Developer Tool and load it into Premiere with developer mode enabled. The panel appears in Premiere’s **Window > UXP Plugins** menu. [Adobe development setup](https://developer.adobe.com/premiere-pro/uxp/plugins/)

To enable linked Library operations, replace the example domain in the generated manifest’s `requiredPermissions.network.domains` with your workspace’s exact HTTPS origin before loading. Use one copy of the panel per approved origin or list each approved origin. The panel sends no workspace credentials to Adobe.

## Import the feedback

1. In CuePorch, open the video’s **Review link** dialog and select **Comments** on the relevant link.
2. Choose the video version and select **Download Premiere markers**.
3. In Premiere, activate the matching sequence. The export uses elapsed time from the first frame of the reviewed video. Use the matching complete sequence so those positions line up.
4. In **CuePorch Review**, select **Import review markers** and open the downloaded JSON file.

The panel imports each open top-level thread as a Comment marker and reports how many markers it added or skipped. Marker import is one undoable action. Reimporting the same comments keeps any existing imported markers in place. The panel reads the chosen local file under Adobe’s file picker permission. The exported file includes the author and original text and should be handled with the same care as the review itself.

## Export a sequence to the Library

1. Set `CUEPORCH_EDITOR_EXPORT_FOLDER` on the CuePorch service to a dedicated folder that both the service and Premiere can access. Restart CuePorch, then choose a Library destination in **Integrations → Editor exports → Manage editor exports** and select **Watch for exports**.
2. Open the sequence in Premiere. In **CuePorch Review**, select **Export active sequence**. Choose an Adobe `.epr` preset that produces MP4, then choose the same watched folder.
3. Premiere renders the full sequence. Once the panel has saved the export, check **Editor exports** in CuePorch for the import result. A completed import is private and uses the selected Library destination.

The panel uses Adobe's in-app export from the current sequence, and CuePorch recognizes the file after the panel gives the render its final name. Separate exports get separate filenames. For Adobe Media Encoder, choose the same watched folder as its finished-output location. [Premiere EncoderManager reference](https://developer.adobe.com/premiere-pro/uxp/ppro-reference/classes/encodermanager) · [Media Encoder export and watch folders](https://helpx.adobe.com/media-encoder/desktop/encoding-and-exporting/encode-export-video-audio.html)

## Work with a linked Library

1. In the CuePorch workspace, open **Integrations → Link Premiere Pro to your workspace**. Create a link code as an Owner, Administrator or operator. Select the replacement permission only if you need to replace an existing video.
2. Enter the workspace URL and paste the code in **Linked Library** in Premiere. The code is valid for 30 minutes and applies to this workspace. The panel keeps it in memory. Revoke it in the workspace or select **Unlink workspace** in the panel. Signing out of the originating team session also ends its panel access.
3. Search or select a video and choose **Insert at playhead on V1 and A1**. Select a folder to retain the downloaded MP4 for the Premiere project. The action adds the clip to the project and inserts it at the active sequence's playhead. Premiere can undo the timeline insertion.
4. If the link permits replacing videos, select the existing Library video and choose **Replace selected video from MP4**. Pick a local cut. CuePorch keeps the earlier version. If another editor has changed the current cut, search again and verify the destination before retrying.

The panel can transfer MP4 files up to 128 MB. Workspace sharing rules, holds, deletion and protected playback apply, and the workspace checks the link for every transfer. Retain a local copy where your institution allows it. [Premiere project imports](https://developer.adobe.com/premiere-pro/uxp/ppro-reference/classes/project) · [Premiere timeline insertion](https://developer.adobe.com/premiere-pro/uxp/ppro-reference/classes/sequenceeditor)

Source acceptance uses a simulated Premiere host with CuePorch's actual watcher, ingest and private browser playback. Adobe development loading and marketplace distribution are pending.
