"""Private Vimeo group recreation from a saved source inventory."""

import json
import sqlite3
import unittest

from werkzeug.exceptions import HTTPException

import institution  # Loads the application modules in their normal order.
import audience_groups
import library_trash
import vimeo_group_recreation


def database():
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.executescript(institution.SCHEMA + audience_groups.SCHEMA + library_trash.SCHEMA
                      + vimeo_group_recreation.SCHEMA)
    return con


def source_group(**changes):
    group = dict(
        id="vimeo-group-601", uri="/groups/601", source_id="601",
        title="Local Filmmakers", description="Public community group",
        source_visibility="public", source_privacy={"view": "anybody", "join": "invite"},
        source_member_count=12, source_video_count=3,
        members=["work-72", "work-71"], source_members=["72", "71", "999"],
        missing=["999"], membership_complete=True, issues=[],
    )
    group.update(changes)
    return group


def current():
    return {
        uid: {"id": uid, "files": [{"role": "playback", "format": "mp4"}]}
        for uid in ("work-72", "work-71")
    }


VIEWER = {"id": "viewer-1"}


class VimeoGroupRecreation(unittest.TestCase):
    def test_preview_requires_a_complete_list_and_a_signed_in_viewer(self):
        con = database()
        groups = [source_group(), source_group(source_id="602", membership_complete=False)]
        vimeo_group_recreation.annotate(con, "station", groups, None, True)
        self.assertEqual("sign in to create", groups[0]["recreation"]["state"])
        self.assertEqual("source video list incomplete", groups[1]["recreation"]["state"])
        self.assertIsNone(groups[1]["recreation"]["action"])

        vimeo_group_recreation.annotate(con, "station", groups, VIEWER["id"], False)
        self.assertEqual(("ready after transfer", None),
                         (groups[0]["recreation"]["state"], groups[0]["recreation"]["action"]))
        vimeo_group_recreation.annotate(con, "station", groups, VIEWER["id"], True)
        self.assertEqual(("ready", "create"),
                         (groups[0]["recreation"]["state"], groups[0]["recreation"]["action"]))
        self.assertEqual({"view": "anybody", "join": "invite"}, groups[0]["recreation"]["source_rules"])

    def test_creation_is_members_only_mapped_and_repeat_safe(self):
        con = database()
        group = source_group()
        created = vimeo_group_recreation.create(con, "station", group, VIEWER, current())
        self.assertTrue(created["created"])
        self.assertEqual(("vimeo-group-601", "members", 2),
                         (created["destination"]["slug"], created["destination"]["access"],
                          created["destination"]["video_count"]))
        self.assertEqual(["999"], created["missing"])

        group_row = con.execute("SELECT * FROM audience_group WHERE slug='vimeo-group-601'").fetchone()
        self.assertEqual(("members", VIEWER["id"], "Local Filmmakers", 0),
                         (group_row["access"], group_row["owner"], group_row["title"],
                          con.execute("SELECT COUNT(*) FROM audience_group_member").fetchone()[0]))
        self.assertEqual({("work", "work-72"), ("work", "work-71")},
                         {tuple(row) for row in con.execute(
                             "SELECT kind,slug FROM audience_group_video")})
        self.assertEqual(0, con.execute("SELECT COUNT(*) FROM audience_group_invite").fetchone()[0])
        self.assertEqual(0, con.execute("SELECT COUNT(*) FROM audience_group_playback_grant").fetchone()[0])
        saved = con.execute("SELECT * FROM vimeo_group_cutover WHERE account='station' AND source_id='601'").fetchone()
        definition = json.loads(saved["definition"])
        self.assertEqual(("/groups/601", {"view": "anybody", "join": "invite"}, ["999"], ["72", "71", "999"]),
                         (definition["source_uri"], definition["source_privacy"], definition["missing"],
                          definition["source_members"]))
        self.assertEqual(["work-72", "work-71"], definition["destination_videos"])

        revision = group_row["revision"]
        changed_source = source_group(
            title="Renamed upstream", description="Changed access rules",
            source_privacy={"view": "members"}, members=["work-72"], source_members=["72"],
            missing=[], source_video_count=1,
        )
        repeated = vimeo_group_recreation.create(con, "station", changed_source, VIEWER, current())
        self.assertFalse(repeated["created"])
        self.assertEqual(created["destination"]["slug"], repeated["destination"]["slug"])
        unchanged = con.execute("SELECT * FROM audience_group WHERE slug='vimeo-group-601'").fetchone()
        self.assertEqual((revision, "Local Filmmakers", 2),
                         (unchanged["revision"], unchanged["title"],
                          con.execute("SELECT COUNT(*) FROM audience_group_video").fetchone()[0]))

        groups = [changed_source]
        vimeo_group_recreation.annotate(con, "station", groups, VIEWER["id"], True)
        self.assertIn("title", groups[0]["recreation"]["changed"])
        self.assertIn("video list", groups[0]["recreation"]["changed"])
        self.assertIn("access rules", groups[0]["recreation"]["changed"])

    def test_unavailable_local_video_is_flagged_not_added(self):
        con = database()
        group = source_group(
            members=["work-72", "work-71", "work-73"], source_members=["72", "71", "73"],
            missing=[], source_video_count=3,
        )
        saved = vimeo_group_recreation.create(con, "station", group, VIEWER, current())
        self.assertEqual((["work-73"], 2), (saved["skipped_videos"], saved["destination"]["video_count"]))
        self.assertEqual(2, con.execute("SELECT COUNT(*) FROM audience_group_video").fetchone()[0])
        definition = json.loads(con.execute(
            "SELECT definition FROM vimeo_group_cutover WHERE source_id='601'").fetchone()[0])
        self.assertEqual(["work-73"], definition["skipped_videos"])

    def test_partial_or_foreign_mapping_does_not_become_a_complete_import(self):
        con = database()
        with self.assertRaises(HTTPException) as error:
            vimeo_group_recreation.create(
                con, "station", source_group(membership_complete=False), VIEWER, current())
        self.assertEqual(409, error.exception.code)
        self.assertEqual(0, con.execute("SELECT COUNT(*) FROM audience_group").fetchone()[0])
        self.assertEqual(0, con.execute("SELECT COUNT(*) FROM vimeo_group_cutover").fetchone()[0])

        created = vimeo_group_recreation.create(con, "station", source_group(), VIEWER, current())
        self.assertTrue(created["created"])
        with self.assertRaises(HTTPException) as error:
            vimeo_group_recreation.create(con, "station", source_group(), {"id": "viewer-2"}, current())
        self.assertEqual(409, error.exception.code)
        self.assertEqual(1, con.execute("SELECT COUNT(*) FROM audience_group").fetchone()[0])

    def test_mapping_is_independent_per_workspace(self):
        first, second = database(), database()
        self.assertTrue(vimeo_group_recreation.create(
            first, "station", source_group(), VIEWER, current())["created"])
        self.assertIn("601", vimeo_group_recreation.targets(first, "station"))
        self.assertEqual({}, vimeo_group_recreation.targets(second, "station"))
        other = [source_group()]
        vimeo_group_recreation.annotate(second, "station", other, VIEWER["id"], True)
        self.assertEqual("ready", other[0]["recreation"]["state"])
