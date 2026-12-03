"""Workspace activity metadata stored alongside membership activity."""

import time


MEDIA_OPERATIONS = {
    "video_uploaded", "video_version_replaced", "video_version_restored", "video_removal_requested",
    "library_item_moved", "library_item_removal_requested",
    "folder_created", "folder_changed", "folder_removal_requested", "video_moved",
    "review_link_created", "video_privacy_requested", "live_event_created", "live_event_scheduled",
    "live_event_privacy_changed", "live_event_deleted",
}


def note(con, actor, action, subject, detail=None):
    con.execute("INSERT INTO team_membership_event(actor,action,subject,detail,at) VALUES(?,?,?,?,?)",
                (actor, action, subject, detail, time.time()))
