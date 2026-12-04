"""Bounded meeting-recording fixtures for the signed package acceptance client."""

import base64
from datetime import datetime, timezone
import hashlib

from flask import Flask, Response, redirect, request


MEET_SCOPE = "https://www.googleapis.com/auth/meetings.space.readonly https://www.googleapis.com/auth/drive.meet.readonly"
ZOOM_SCOPE = "cloud_recording:read:list_user_recordings cloud_recording:read:list_recording_files"
NOW = datetime(2026, 12, 3, 12, tzinfo=timezone.utc)
PROVIDERS = {
    "google-meet": ({"oauth2.googleapis.com:443", "meet.googleapis.com:443", "www.googleapis.com:443"},
                    "Google Meet", "accounts.google.com", f"Recording · {NOW:%Y-%m-%d %H:%M UTC}",
                    "conferenceRecords/festival/recordings/ready"),
    "zoom": ({"zoom.us:443", "api.zoom.us:443", "tenant.zoom.us:443", "cdn.zoomcdn.net:443"},
             "Zoom", "zoom.us", f"Zoom screening · {NOW:%Y-%m-%d %H%M UTC}", "festival"),
    "webex": ({"webexapis.com:443", "recordings.webex.com:443"},
              "Webex", "webexapis.com", f"Webex screening · {NOW:%Y-%m-%d %H%M UTC}", "festival"),
}


def create_fixture(provider, calls, media, filename, item):
    fixture = Flask(provider)
    stamp = NOW.isoformat()
    scope = {"google-meet": MEET_SCOPE, "zoom": ZOOM_SCOPE, "webex": "meeting:recordings_read"}[provider]

    def payload():
        calls["downloads"] += 1
        return Response(media[:-1] if calls["tamper"] else media, mimetype="video/mp4")

    @fixture.post("/token")
    @fixture.post("/oauth/token")
    @fixture.post("/v1/access_token")
    def token():
        assert request.form["client_id"] == "fixture-client"
        if provider != "zoom":
            assert request.form["client_secret"] == "fixture-secret"
        else:
            assert "client_secret" not in request.form and "Authorization" not in request.headers
        verifier = hashlib.sha256(request.form["code_verifier"].encode()).digest()
        assert base64.urlsafe_b64encode(verifier).decode().rstrip("=") == calls["challenge"]
        return dict(access_token="fixture-access", refresh_token="fixture-refresh", expires_in=3600,
                    token_type="Bearer", scope=scope)

    @fixture.post("/revoke")
    @fixture.post("/oauth/revoke")
    def revoke():
        assert request.form["token"] == ("fixture-access" if provider == "zoom" else "fixture-refresh")
        calls["revoked"] = True
        return "", 200

    @fixture.before_request
    def check_bearer():
        if request.path.startswith(("/v2/", "/v1/recordings", "/drive/", "/rec/download/")):
            assert request.headers["Authorization"] == "Bearer fixture-access"

    if provider == "google-meet":
        recording = dict(name=item, state="FILE_GENERATED", startTime=stamp,
                         driveDestination={"file": "meet_festival"})

        @fixture.get("/v2/conferenceRecords")
        def conferences():
            return dict(conferenceRecords=[dict(name="conferenceRecords/festival", space="spaces/weekly",
                                                startTime=stamp, endTime=stamp)])

        @fixture.get("/v2/conferenceRecords/festival/recordings")
        def meet_recordings():
            not_ready = dict(name="conferenceRecords/festival/recordings/waiting", state="ENDED")
            return dict(recordings=[recording, not_ready])

        @fixture.get("/v2/conferenceRecords/festival/recordings/ready")
        def meet_recording():
            return recording

        @fixture.get("/drive/v3/files/meet_festival")
        def drive_file():
            if request.args.get("alt") == "media":
                return payload()
            return dict(id="meet_festival", name="Meet screening.mp4", mimeType="video/mp4", version="1",
                        size=str(len(media)), sha256Checksum=hashlib.sha256(media).hexdigest(),
                        capabilities={"canDownload": True})
    elif provider == "zoom":
        files = [dict(id="gallery", file_type="MP4", status="completed", recording_type="gallery_view",
                      file_size=len(media), download_url="https://tenant.zoom.us/rec/download/gallery"),
                 dict(id="speaker", file_type="MP4", status="completed", recording_type="shared_screen_with_speaker_view",
                      file_size=len(media), download_url="https://tenant.zoom.us/rec/download/speaker")]
        meeting = dict(uuid=item, id=426609133, topic="Zoom screening", start_time=stamp, recording_files=files)

        @fixture.get("/v2/users/me/recordings")
        def zoom_recordings():
            return dict(meetings=[meeting])

        @fixture.get("/v2/meetings/festival/recordings")
        def zoom_recording():
            return meeting

        @fixture.get("/rec/download/speaker")
        def zoom_download():
            return redirect("https://cdn.zoomcdn.net/content/speaker")

        @fixture.get("/content/speaker")
        def zoom_cdn():
            assert "Authorization" not in request.headers
            calls["cdn_bearer_withheld"] = True
            return payload()
    else:
        recording = dict(id=item, topic="Webex screening", createTime=stamp, format="MP4", status="available",
                         sizeBytes=len(media), meetingSeriesId="festival")

        @fixture.get("/v1/recordings")
        def webex_recordings():
            return dict(items=[recording])

        @fixture.get("/v1/recordings/festival")
        def webex_recording():
            return recording | dict(temporaryDirectDownloadLinks={
                "recordingDownloadLink": "https://recordings.webex.com/signed/festival",
            })

        @fixture.get("/signed/festival")
        def webex_download():
            assert "Authorization" not in request.headers
            calls["cdn_bearer_withheld"] = True
            return payload()

    return fixture
