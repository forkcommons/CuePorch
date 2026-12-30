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

If a part of the source cannot be read (HTTP 403 or 404), the report lists it
under `could_not_read` and the judge cannot pass. The same applies when a
listing gives fewer rows than its own total. One exception: an account with no
readable live event list gets a note, not a FAIL.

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
  360 projection settings, unlisted links, review status and review links,
  privacy and embed settings, thumbnails, chapters and credits, folders,
  channels, groups, comments, previous versions, alternate audio, live event
  settings, forms, analytics, the team roster, showcase descriptions, logos,
  styles and member order, and smaller viewing copies next to the best file.
  Its report prints this list.
- Caption files are compared with the hash that CuePorch recorded. CuePorch
  does not serve caption files for download, so their stored bytes are not read.
- "In one sitting" has no number yet for a real library.

## Scott's, not Claude's

Licence. Which features exist. Which platforms. This goal and this number.

## Not the goal

Feature parity as a list. More features. A faster install that is less safe.
