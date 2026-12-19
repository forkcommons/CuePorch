"""Exercise portable workspace governance export and restore."""
from contextlib import ExitStack, closing
import json
import secrets
import sqlite3

import pytest

from cueporch import checksum, dump, work_id
from desktop_service import main
from institution import create_app
from portable_governance import COUNT_KEYS, restore_governance


INSTITUTION = "station"
MEMBER = "portable-governance-member-0001"
GROUP = "portable-governance-group-0001"
FOLDER_ROOT = "portable-governance-folder-root"
FOLDER_CHILD = "portable-governance-folder-child"
WORK_PUBLIC = work_id(INSTITUTION, "portable-governance", "public")
WORK_PRIVATE = work_id(INSTITUTION, "portable-governance", "private")
PASSWORD_SENTINEL = "portable-password-hash-sentinel"
SHARE_SENTINEL = "portable-share-key-sentinel"


def _rule(modes, *, domains=False, outbound=False, file_links=False):
    return dict(modes=list(modes), domains=domains, outbound=outbound, file_links=file_links)


OPEN_RULE = _rule(
    ["private", "password", "unlisted", "public", "embed_only"],
    domains=True, outbound=True, file_links=True,
)
RESTRICTED_RULE = _rule(["private"])
PLUS_RULE = _rule(["private", "unlisted"])
LOCAL_POLICY = {
    "admin": OPEN_RULE,
    "contributor": _rule(["private", "unlisted"], outbound=True),
    "contributor_plus": _rule(["private", "unlisted", "public"], domains=True, outbound=True),
    "viewer": RESTRICTED_RULE,
}
SCOPE_POLICY = {
    "admin": OPEN_RULE,
    "contributor": RESTRICTED_RULE,
    "contributor_plus": PLUS_RULE,
    "viewer": RESTRICTED_RULE,
}
AI_SETTINGS = {
    "features": {"caption": dict(enabled=True, administrators=False)},
    "dictionary": [dict(language="en", source="hello", preferred="hi")],
    "viewer_questions": True,
    "result_limit": 50,
    "member_restrictions": {MEMBER: ["ai_script"]},
}
PRIVACY_PUBLIC = dict(visibility="public", embed="anywhere", domains=[], download=True)
PRIVACY_PRIVATE = dict(visibility="private", embed="disabled", domains=[], download=False)
PRIVACY_CHANGE = dict(visibility="unlisted", embed="domains", domains=["example.org"], download=False)
PRIVACY_FOLDER = dict(visibility="unlisted", embed="disabled", domains=[], download=False)
WORKS = [
    dict(id=WORK_PUBLIC, provider="portable-governance", source_id="public",
         title="Portable public work", publication="private", files=[]),
    dict(id=WORK_PRIVATE, provider="portable-governance", source_id="private",
         title="Portable private work", publication="private", files=[]),
]


def archive(path, document):
    path.mkdir()
    rights = path / "rights-and-routes.json"
    rights.write_text(json.dumps(document), encoding="utf8")
    (path / "SHA256.json").write_text(json.dumps({rights.name: checksum(rights)}), encoding="utf8")
    return path


@pytest.fixture
def launch(monkeypatch, tmp_path):
    monkeypatch.setattr("institution.library_worker.start", lambda *_: lambda: None)
    stacks = []

    def start(name, institution=INSTITUTION, works=None):
        home = tmp_path / name
        (home / "collection" / "objects").mkdir(parents=True)
        dump(home / "collection" / "manifest.json",
             dict(schema=1, institution=institution, works=works or []))
        key = secrets.token_urlsafe(32)
        stack = ExitStack()
        app = create_app(home / "collection", home / "institution.sqlite", key, institution)
        for extension, stop in app.extensions.items():
            if extension.startswith("stop_") and callable(stop):
                stack.callback(stop)
        stacks.append(stack)
        return home, app.test_client(), {"Authorization": "Bearer " + key}

    yield start
    for stack in reversed(stacks):
        stack.close()


def _seed_references(database):
    with closing(sqlite3.connect(database)) as con, con:
        con.execute(
            "INSERT INTO team_member(id,email,name,role,password_hash,joined,removed) "
            "VALUES(?,?,?,?,?,?,NULL)",
            (MEMBER, "portable-governance@example.test", "Portable Member",
             "viewer", "portable-member-password-hash", 10.0),
        )
        con.execute("INSERT INTO team_group(id,name,revision) VALUES(?,?,?)",
                    (GROUP, "Portable Governance Group", "group-rev-1"))
        con.execute("INSERT INTO library_folder(id,parent,name,color) VALUES(?,NULL,?,?)",
                    (FOLDER_ROOT, "Governance", "#112233"))
        con.execute("INSERT INTO library_folder(id,parent,name,color) VALUES(?,?,?,?)",
                    (FOLDER_CHILD, FOLDER_ROOT, "Published", "#445566"))


def _seed_governance(database):
    with closing(sqlite3.connect(database)) as con, con:
        con.execute("INSERT INTO team_member_suspension(member,reason,at) VALUES(?,?,?)",
                    (MEMBER, "Portable review hold", 123.5))
        con.execute("INSERT INTO team_public_search_policy(singleton,prohibited) VALUES(1,1)")
        con.execute("INSERT INTO team_account_edit_policy(singleton,limited) VALUES(1,1)")
        con.execute("INSERT INTO team_sharing_policy(singleton,revision,rules) VALUES(1,?,?)",
                    ("sharing-rev-1", json.dumps(LOCAL_POLICY)))
        con.execute("INSERT INTO team_sharing_policy_scope(scope,rules) VALUES(?,?)",
                    ("folder:" + FOLDER_CHILD, json.dumps(SCOPE_POLICY)))
        con.execute("INSERT INTO team_ai_policy(singleton,revision,settings) VALUES(1,?,?)",
                    ("ai-rev-1", json.dumps(AI_SETTINGS)))
        con.execute("INSERT INTO team_group_role(team_group,role) VALUES(?,?)",
                    (GROUP, "contributor_plus"))
        con.execute("INSERT INTO team_member_role_override(member) VALUES(?)", (MEMBER,))
        con.execute(
            "INSERT INTO library_privacy(work,settings,password_hash,revision,share_key,policy_role) "
            "VALUES(?,?,?,?,?,?)",
            (WORK_PUBLIC, json.dumps(PRIVACY_PUBLIC), PASSWORD_SENTINEL,
             "privacy-rev-public", SHARE_SENTINEL + "-public", "contributor_plus"),
        )
        con.execute(
            "INSERT INTO library_privacy(work,settings,password_hash,revision,share_key,policy_role) "
            "VALUES(?,?,?,?,?,?)",
            (WORK_PRIVATE, json.dumps(PRIVACY_PRIVATE), PASSWORD_SENTINEL,
             "privacy-rev-private", SHARE_SENTINEL + "-private", "contributor"),
        )
        con.execute(
            """INSERT INTO library_privacy_change
               (work,settings,password_hash,revision,share_key,approval,listing,policy_role)
               VALUES(?,?,?,?,?,?,?,?)""",
            (WORK_PUBLIC, json.dumps(PRIVACY_CHANGE), PASSWORD_SENTINEL, "change-rev-1",
             SHARE_SENTINEL + "-change", "approval-1", "featured", "admin"),
        )
        con.execute(
            "INSERT INTO library_folder_privacy(folder,settings,password_hash,policy_role) "
            "VALUES(?,?,?,?)",
            (FOLDER_CHILD, json.dumps(PRIVACY_FOLDER), PASSWORD_SENTINEL, "contributor_plus"),
        )


def test_portable_governance_round_trip_scrubs_credentials_and_is_idempotent(
        monkeypatch, tmp_path, launch, capsys):
    source, _, _ = launch("source", works=WORKS)
    _seed_references(source / "institution.sqlite")
    _seed_governance(source / "institution.sqlite")
    portable = tmp_path / "portable"
    monkeypatch.setattr("sys.argv", ["cueporch-service", "--data", str(source),
                                     "--export-archive", str(portable)])
    main()

    rights = portable / "rights-and-routes.json"
    raw = rights.read_text(encoding="utf8")
    exported = json.loads(raw)
    assert set(COUNT_KEYS) <= set(exported)
    assert PASSWORD_SENTINEL not in raw and SHARE_SENTINEL not in raw
    assert '"password_hash"' not in raw and '"share_key"' not in raw
    assert exported["team_member_suspension"] == [
        dict(member=MEMBER, reason="Portable review hold", at=123.5),
    ]
    assert exported["team_public_search_policy"] == [dict(singleton=1, prohibited=1)]
    assert exported["team_account_edit_policy"] == [dict(singleton=1, limited=1)]
    assert exported["team_sharing_policy"] == [
        dict(singleton=1, revision="sharing-rev-1", rules=LOCAL_POLICY),
    ]
    assert exported["team_sharing_policy_scope"] == [
        dict(scope=FOLDER_CHILD, rules=SCOPE_POLICY),
    ]
    ai_row, = exported["team_ai_policy"]
    assert ai_row["singleton"] == 1 and ai_row["revision"] == "ai-rev-1"
    assert ai_row["settings"]["result_limit"] == 50
    assert ai_row["settings"]["viewer_questions"] is True
    assert ai_row["settings"]["dictionary"] == AI_SETTINGS["dictionary"]
    assert ai_row["settings"]["member_restrictions"] == {MEMBER: ["ai_script"]}
    assert ai_row["settings"]["features"]["caption"] == dict(enabled=True, administrators=False)
    assert exported["team_group_role"] == [dict(team_group=GROUP, role="contributor_plus")]
    assert exported["team_member_role_override"] == [dict(member=MEMBER)]
    privacy = {row["work"]: row for row in exported["library_privacy"]}
    assert privacy[WORK_PUBLIC] == dict(
        work=WORK_PUBLIC, settings=PRIVACY_PUBLIC, revision="privacy-rev-public",
        policy_role="contributor_plus",
    )
    assert privacy[WORK_PRIVATE] == dict(
        work=WORK_PRIVATE, settings=PRIVACY_PRIVATE, revision="privacy-rev-private",
        policy_role="contributor",
    )
    assert exported["library_privacy_change"] == [dict(
        work=WORK_PUBLIC, settings=PRIVACY_CHANGE, revision="change-rev-1",
        approval="approval-1", listing="featured", policy_role="admin",
    )]
    assert exported["library_folder_privacy"] == [dict(
        folder=FOLDER_CHILD, settings=PRIVACY_FOLDER, policy_role="contributor_plus",
    )]
    for row in exported["library_privacy"] + exported["library_privacy_change"]:
        assert "password_hash" not in row and "share_key" not in row
    assert "password_hash" not in exported["library_folder_privacy"][0]

    destination, _, _ = launch("destination", works=WORKS)
    database = destination / "institution.sqlite"
    _seed_references(database)
    monkeypatch.setattr("sys.argv", ["cueporch-service", "--data", str(destination),
                                     "--restore-governance", str(portable)])
    main()
    expected_counts = {key: 1 for key in COUNT_KEYS}
    expected_counts["library_privacy"] = 2
    assert json.loads(capsys.readouterr().out) == expected_counts

    with closing(sqlite3.connect(database)) as con:
        con.row_factory = sqlite3.Row
        assert [dict(row) for row in con.execute(
            "SELECT member,reason,at FROM team_member_suspension ORDER BY member",
        )] == [dict(member=MEMBER, reason="Portable review hold", at=123.5)]
        assert con.execute(
            "SELECT prohibited FROM team_public_search_policy WHERE singleton=1",
        ).fetchone()[0] == 1
        assert con.execute(
            "SELECT limited FROM team_account_edit_policy WHERE singleton=1",
        ).fetchone()[0] == 1
        policy = con.execute(
            "SELECT revision,rules FROM team_sharing_policy WHERE singleton=1",
        ).fetchone()
        assert policy["revision"] == "sharing-rev-1"
        assert json.loads(policy["rules"]) == LOCAL_POLICY
        scopes = con.execute(
            "SELECT scope,rules FROM team_sharing_policy_scope ORDER BY scope",
        ).fetchall()
        assert [(row["scope"], json.loads(row["rules"])) for row in scopes] == [
            (FOLDER_CHILD, SCOPE_POLICY),
        ]
        ai = con.execute(
            "SELECT revision,settings FROM team_ai_policy WHERE singleton=1",
        ).fetchone()
        assert ai["revision"] == "ai-rev-1"
        assert json.loads(ai["settings"]) == ai_row["settings"]
        assert [tuple(row) for row in con.execute(
            "SELECT team_group,role FROM team_group_role ORDER BY team_group",
        )] == [(GROUP, "contributor_plus")]
        assert [tuple(row) for row in con.execute(
            "SELECT member FROM team_member_role_override ORDER BY member",
        )] == [(MEMBER,)]

        privacy_rows = {
            row["work"]: row for row in con.execute(
                "SELECT work,settings,password_hash,revision,share_key,policy_role "
                "FROM library_privacy ORDER BY work",
            )
        }
        public = privacy_rows[WORK_PUBLIC]
        assert json.loads(public["settings"]) == PRIVACY_PUBLIC
        assert public["revision"] == "privacy-rev-public"
        assert public["policy_role"] == "contributor_plus"
        assert public["password_hash"] is None
        assert public["share_key"] and public["share_key"] != SHARE_SENTINEL + "-public"
        private = privacy_rows[WORK_PRIVATE]
        assert json.loads(private["settings"]) == PRIVACY_PRIVATE
        assert private["revision"] == "privacy-rev-private"
        assert private["policy_role"] == "contributor"
        assert private["password_hash"] is None and private["share_key"] is None

        change = con.execute(
            "SELECT settings,password_hash,revision,share_key,approval,listing,policy_role "
            "FROM library_privacy_change WHERE work=?",
            (WORK_PUBLIC,),
        ).fetchone()
        assert json.loads(change["settings"]) == PRIVACY_CHANGE
        assert (change["revision"], change["approval"], change["listing"], change["policy_role"]) == (
            "change-rev-1", "approval-1", "featured", "admin",
        )
        assert change["password_hash"] is None
        assert change["share_key"] and change["share_key"] != SHARE_SENTINEL + "-change"

        folder_privacy = con.execute(
            "SELECT settings,password_hash,policy_role FROM library_folder_privacy WHERE folder=?",
            (FOLDER_CHILD,),
        ).fetchone()
        assert json.loads(folder_privacy["settings"]) == PRIVACY_FOLDER
        assert folder_privacy["password_hash"] is None
        assert folder_privacy["policy_role"] == "contributor_plus"
        public_share_key, change_share_key = public["share_key"], change["share_key"]

    capsys.readouterr()
    main()
    assert json.loads(capsys.readouterr().out) == {key: 0 for key in COUNT_KEYS}
    with closing(sqlite3.connect(database)) as con:
        assert con.execute(
            "SELECT share_key FROM library_privacy WHERE work=?",
            (WORK_PUBLIC,),
        ).fetchone()[0] == public_share_key
        assert con.execute(
            "SELECT share_key FROM library_privacy_change WHERE work=?",
            (WORK_PUBLIC,),
        ).fetchone()[0] == change_share_key


def test_portable_governance_rejects_invalid_archives_and_restores_legacy_archive(tmp_path, launch):
    destination, _, _ = launch("negative-destination")
    database = destination / "institution.sqlite"
    _seed_references(database)
    legacy = archive(tmp_path / "legacy", dict(
        schema=1, institution=INSTITUTION,
        library_privacy=[dict(work=WORK_PUBLIC, settings=PRIVACY_PRIVATE,
                              revision="legacy-privacy-revision")],
    ))
    expected = {key: 0 for key in COUNT_KEYS}
    expected["library_privacy"] = 1
    assert restore_governance(legacy, database) == expected
    with closing(sqlite3.connect(database)) as con:
        con.row_factory = sqlite3.Row
        row = con.execute(
            "SELECT settings,password_hash,revision,share_key,policy_role "
            "FROM library_privacy WHERE work=?",
            (WORK_PUBLIC,),
        ).fetchone()
        assert json.loads(row["settings"]) == PRIVACY_PRIVATE
        assert row["revision"] == "legacy-privacy-revision"
        assert row["password_hash"] is None and row["share_key"] is None
        assert row["policy_role"] is None
    assert restore_governance(legacy, database) == {key: 0 for key in COUNT_KEYS}

    rights = legacy / "rights-and-routes.json"
    rights.write_text(rights.read_text(encoding="utf8") + " ", encoding="utf8")
    with pytest.raises(ValueError, match="checksum"):
        restore_governance(legacy, database)

    foreign = archive(tmp_path / "foreign", dict(schema=1, institution="elsewhere"))
    with pytest.raises(ValueError, match="institutions do not match"):
        restore_governance(foreign, database)

    malformed_ai = archive(tmp_path / "malformed-ai", dict(
        schema=1, institution=INSTITUTION,
        team_ai_policy=[dict(singleton=1, revision="bad", settings=dict(result_limit="bad"))],
    ))
    with pytest.raises(ValueError, match="Archived AI policy settings are invalid"):
        restore_governance(malformed_ai, database)

    duplicate_scope = archive(tmp_path / "duplicate-scope", dict(
        schema=1, institution=INSTITUTION,
        team_sharing_policy_scope=[
            dict(scope=FOLDER_CHILD, rules=SCOPE_POLICY),
            dict(scope="folder:" + FOLDER_CHILD, rules=SCOPE_POLICY),
        ],
    ))
    with pytest.raises(ValueError, match="scope key is invalid"):
        restore_governance(duplicate_scope, database)

    missing_reference = archive(tmp_path / "missing-reference", dict(
        schema=1, institution=INSTITUTION,
        team_public_search_policy=[dict(singleton=1, prohibited=1)],
        library_folder_privacy=[dict(folder="missing-folder", settings=PRIVACY_FOLDER,
                                     policy_role="admin")],
    ))
    with pytest.raises(ValueError, match="missing folder"):
        restore_governance(missing_reference, database)
    with closing(sqlite3.connect(database)) as con:
        assert con.execute("SELECT count(*) FROM team_public_search_policy").fetchone()[0] == 0

    stale = archive(tmp_path / "stale", dict(schema=2, institution=INSTITUTION))
    with pytest.raises(ValueError, match="usable portable governance configuration"):
        restore_governance(stale, database)
