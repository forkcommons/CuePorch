# CuePorch acceptance evidence

## Development version 0.3.0

The integration tree merged in PR 224 passed 344 tests. CI skipped the native live-voice and WordPress/WooCommerce cases in that environment. The earlier platform-specific runs below provide separate evidence for their tested revisions. Development version 0.3.0 still needs acceptance on the final native packages. [Acceptance run and JUnit artifact](https://github.com/forkcommons/CuePorch/actions/runs/46535207703) · [Merged pull request](https://github.com/forkcommons/CuePorch/pull/224)

| Workflow | Observed result |
| --- | --- |
| Move a video library | A 121-video synthetic account resumed an interrupted transfer. The test reconciled video identities and checked retained files by digest. [Migration rehearsal](https://github.com/forkcommons/CuePorch/pull/174) |
| Cut over two workspaces | A source-level rehearsal used the browser migration screen to reconcile a three-video synthetic Vimeo account in two independent workspaces. Each retained copy matched the source digest, and two external pages decoded 320px video from their own workspace’s embed map. After reopening one workspace, undo took its CuePorch links private and its external page returned to the saved legacy player. The other workspace’s new embed remained playable. [Rehearsal source](../acceptance/test_vimeo_folder_migration.py) |
| Run the viewing and editing workflows | Native macOS and Linux runners exercised the same 32 groups using real browsers and FFmpeg. The receipts identify the source revision. [Cross-platform source run](https://github.com/forkcommons/CuePorch/actions/runs/46399340821) |
| Restrict store playback | A disposable WordPress and WooCommerce installation exercised grant, playback and revocation. [Store integration](https://github.com/forkcommons/CuePorch/pull/175) |
| Move workspace members | The operator compared a source roster and invited missing people. Accounts retained their own claim and sign-in steps. [Roster migration](https://github.com/forkcommons/CuePorch/pull/186) |
| Undo a registration import | A browser and the registration API exercised undo, preserved existing registrants and rejected an undo token used against a different subject. [Registrant undo](https://github.com/forkcommons/CuePorch/pull/187) |

Vimeo account transfers in these tests use simulated API responses. A transfer from a live customer account, commercial DRM interoperability and enterprise traffic capacity remain unverified.

## Historical 0.2.0 package acceptance details

Application and packaging source commit 3fc8ed7c1f68ffee015abde61dd94d6da298bfd9. Check each delivered package against SHA256SUMS. Public native CI [run 44455922753](https://github.com/forkcommons/CuePorch/actions/runs/44455922753) installed and exercised the macOS and Ubuntu packages. Windows tests used the final signed EXE in a separate per-user installation. The setup, installed launcher, service and uninstaller all passed Authenticode verification with Scott Converse as publisher and a timestamp countersignature.

| Installed platform | Fresh and upgraded screening | Real PeerTube publication |
|---|---|---|
| Windows x64 | [Results](installed-windows-020.json) | [Results](windows-hosted-proof.json) |
| macOS 15 Apple Silicon | [Results](macos-installed-tests.json) | [Results](macos-hosted-playback.json) |
| Ubuntu 24.04 amd64 | [Results](linux-installed-tests.json) | [Results](linux-hosted-playback.json) |

Each installed test rehearsed a new library and a library created with the original 0.1.0 code. The simulator exposed three Vimeo records. Two yielded playable media and one was reported missing. An authorized venue played a viewing copy. An anonymous request was denied. Upgrade checks compared preserved object hashes, keys, grants, route and review setting. Real PeerTube tests staged both recoverable works privately, published the eligible one, decoded the public embed and repeated the import with stable job and video identities.

On Windows an additional copy of an existing 0.1.0 station library retained its watch URL, external video identity and operator keys and decoded the hosted film. [Upgrade playback](windows-legacy-route.json) · [Windows signatures](windows-signatures.json)

These tests used short fixtures and simulated the source account. Full-scale migration time, production Vimeo OAuth and station cutover remain unmeasured. The feature comparison records the historical baseline. The 0.2.0 changes concern packaging, installation and the desktop runtime. Existing gaps include historical analytics, commerce, showcase reconstruction and Vimeo-specific player scripting.
