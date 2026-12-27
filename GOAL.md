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

## The judge

```
python acceptance/first_video_walk.py
```

It prints `PASS`, `FAIL` or `NOT CLEAN` and writes a JSON report. It tests the
**public** release download, not a build folder and not a CI artifact.

The other checks in `acceptance/` prove that features work. This judge proves one
different thing: the goal number, on the file that people really get.

What the judge does not prove (its limits are also printed in the report):

- Setup runs silent. A person clicks through the Setup pages.
- The app starts headless with a temporary data folder. A person uses the Start menu.
- The clip is a 2-second synthetic video. A person has a real file.
- The download carries no Mark of the Web, so the SmartScreen prompt that a
  person sees is not in the time.
- The judge runs on Windows x64 only. The macOS and Linux packages exist, but
  this judge does not test them yet.
- The second half of the goal, "lose nothing" (a real Vimeo library moved and
  counted), has no judge yet.

## Scott's, not Claude's

Licence. Which features exist. Which platforms. This goal and this number.

## Not the goal

Feature parity as a list. More features. A faster install that is less safe.
