"""Publish native video to a connected LinkedIn member profile."""

from dataclasses import replace
import re

from flask import abort

import linkedin_upload
from workspace_oauth import Connection, provider_request, response_object


OAUTH = replace(
    linkedin_upload.OAUTH,
    key="linkedin-profile",
    name="LinkedIn Profile",
    scope="w_member_social r_liteprofile",
    analytics_scope="r_member_social",
)
V2_API = "https://api.linkedin.com/v2"
V2_HEADERS = {"X-Restli-Protocol-Version": "2.0.0"}
PROFILE = re.compile(r"[A-Za-z0-9_-]{1,128}")


def profile(data):
    ident = data.get("id")
    if not isinstance(ident, str) or not PROFILE.fullmatch(ident):
        abort(502, "LinkedIn returned an invalid profile ID.")
    parts = [
        part.strip()
        for part in (data.get("localizedFirstName"), data.get("localizedLastName"))
        if isinstance(part, str) and part.strip()
    ]
    name = " ".join(parts)[:200] if parts else ident
    return dict(id=ident, name=name)


class ProfileConnection(Connection):
    def __init__(self, tx, operator):
        super().__init__(OAUTH, tx, operator)

    def exchange(self, fields, previous_refresh=None):
        tokens = super().exchange(fields, previous_refresh)
        if previous_refresh is None:
            with provider_request("GET", V2_API + "/me",
                                  headers={"Authorization": "Bearer " + tokens["access"], **V2_HEADERS}) as response:
                if response.status_code != 200:
                    linkedin_upload.denied(response)
                tokens["profile"] = profile(response_object(response))
        return tokens

    def refresh(self, saved):
        return super().refresh(saved) | {"profile": saved["profile"]}

    def pages(self, con):
        row = self.connection(con)
        if not row:
            return {}
        saved = self.tokens(row).get("profile")
        if not isinstance(saved, dict) or not isinstance(saved.get("id"), str) or not PROFILE.fullmatch(saved["id"]):
            abort(502, "The connected LinkedIn profile could not be read. Reconnect LinkedIn Profile.")
        name = saved.get("name")
        return {saved["id"]: dict(id=saved["id"],
                                  name=name if isinstance(name, str) and name.strip() else saved["id"])}
