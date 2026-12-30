# Goal

**DRAFT. Scott has not approved the goal or the number.**

Let a person leave Vimeo in one sitting and lose nothing.

## The number

A new user on a clean PC, with only the public download and the
[Desktop Quickstart](docs/quickstart-desktop.md), has their first video playing in
**5 minutes** (300 seconds). The clock starts when Setup starts. It stops when the
video plays.

The Quickstart says CuePorch is "running locally ... in five minutes". This goal
is stricter: it asks for a playing video in that time. Before this file, no check
measured that on the public download.

## Who it is for

A small organization or a creator with a video library and no IT staff. The
minute after the first video plays, they decide if they will move the rest.

## The judges

There are two. Each prints `PASS`, `FAIL` or `NOT CLEAN` and writes a JSON report.
Each tests the **public** release download on a PC without CuePorch, then
uninstalls it. The other checks in `acceptance/` prove that features work. These
two prove the goal.

### 1. First video: `python acceptance/first_video_walk.py`

Proves the number above. It also proves by hash that the video that played is
the stored viewing copy.

### 2. Lose nothing: `python acceptance/lose_nothing.py`

Moves a Vimeo library and counts what arrived. It keeps two ledgers. It reads
the source ledger from the Vimeo API itself, with no CuePorch code. For each
video it hashes the best file that Vimeo offers, and each caption file. After the
move it reads the destination ledger from CuePorch, downloads each stored media
file back and hashes the real bytes. Each source item goes into one of three piles:

- **arrived**: the same bytes or the same record are in CuePorch.
- **lost**: Vimeo offered it and CuePorch does not hold it. One lost item is a FAIL.
- **not offered**: the Vimeo API did not give it out. The owner must export it
  by hand. The report names each one.

It counts: video records, titles, durations, the best media file of each video,
caption files, showcases that really exist in CuePorch, their titles and their
members. A recording that is only in a live event is counted as a video when
Vimeo gives it out.

It also counts:

- **Folders**: each folder, its parent and its colour, and the folder of each video.
- **Comments**: each live comment and reply, with its author, text and time.
- **Privacy**: the Vimeo settings that CuePorch keeps on record (who can watch,
  where it can be embedded, download, comment and add permissions) and each
  allowed embed domain. The move must keep every video private. A video that
  is visible right after the move, or whose watch page answers a visitor with
  no key, is a FAIL.
- **Previous versions**: the file of each old version, its caption files and
  the extra audio tracks of every version, byte for byte.

Two more piles exist for these:

- **left behind on purpose**: Vimeo gives the item out, and CuePorch does not
  move it by design. Today that is a caption of a previous version, or an
  audio track, that is switched off in Vimeo. This pile does not fail the
  judge. Scott has not decided if it should.
- **made visible by the move**: must be empty.
- **in CuePorch but not in Vimeo**: a comment, folder placement or embed
  domain that Vimeo does not list. Must be empty.

Comments, the Vimeo settings on record, and the files, captions and audio of
old versions have no download route in CuePorch. The judge reads them from the
data folder of the installed app: the database file `institution.sqlite`, the
library record `collection/manifest.json` and the files in `collection/objects`.
So these checks depend on how this release stores its data.

If a part of the source cannot be read (HTTP 403 or 404), the report lists it
under `could_not_read` and the judge cannot pass. The same applies when a
listing gives fewer rows than its own total. This rule covers the video list,
captions, showcases, the version list of each video, a folder list that the
account announces, and a reply list that a comment announces.

Some refusals do not fail the judge, because Vimeo answers the same way when
there is nothing to give. The report names each one: a live event list, a
comment list, the embed domains of one video, one version, and the caption or
audio list of one version. A wrong token scope can hide comments this way.

By default it moves the full account-free rehearsal source: 7 videos, one
live event recording and 250 extra videos that each have a file, plus folders, channels,
groups, comments, old versions and more. In the full library each video file has its
own bytes, so a file stored under the wrong video is caught. `--library basic`
gives 3 videos; the two that have a file share the same bytes. With
`--real-vimeo` and a token in `VIMEO_ACCESS_TOKEN` it moves a real account.
**The real-account mode has never been run.**

### What the judges do not prove

- Setup runs silent. A person clicks through the Setup pages.
- The app starts headless with a temporary data folder. A person uses the Start menu.
- The download carries no Mark of the Web, so the SmartScreen prompt that a
  person sees is not in the time.
- The first-video clip is a 2-second synthetic video. A person has a real file.
- The rehearsal library holds many files, not big files. Each one is the same
  4-second clip with a small mark, served from the same PC. Large files, slow
  or broken links, rate limits, other formats and a full disk are not tested.
- The judges run on Windows x64 only. The macOS and Linux packages exist, but
  these judges do not test them yet.
- The lose-nothing judge does not count yet: descriptions, tags, categories,
  licences and content ratings, the account profile, uploader names, dates,
  360 projection settings, unlisted links, review status, review links and
  review comments, embed appearance, thumbnails, chapters and credits,
  channels, groups, live event settings, forms, analytics, the team roster,
  showcase descriptions, logos, styles and member order, and smaller viewing
  copies next to the best file. Its report prints this list.
- The judge does not test a privacy rule in force. CuePorch keeps each moved
  video private until the owner restores a rule. The judge checks that the
  video is private and that the Vimeo setting is on record.
- A previous-version caption that CuePorch converts from SRT to VTT is counted
  as arrived when it holds the same lines. Its cue times are not compared.
- For old versions, the judge does not compare the number, date and duration,
  or the language and type labels of captions and audio.
- Caption files of the current version are compared with the hash that
  CuePorch recorded. Their stored bytes are not read.
- "In one sitting" has no number yet for a real library.

## Scott's, not Claude's

Licence. Which features exist. Which platforms. This goal and this number.

## Not the goal

Feature parity as a list. More features. A faster install that is less safe.
