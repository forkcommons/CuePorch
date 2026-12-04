"""Organization identity navigation follows the pages actually registered."""

from contextlib import ExitStack

from cueporch import dump
from institution import create_app
from test_organization_account_link import OWNER, _create_organization, _workspace_app
from test_organization_directory import _workspace


def test_organization_identity_navigation_follows_registered_link_page(tmp_path):
    home = tmp_path / "primary"
    _workspace(home, "Primary station", OWNER)
    _create_organization(home)
    desktop = _workspace_app(home, home, OWNER)

    server_home = tmp_path / "server"
    (server_home / "collection" / "objects").mkdir(parents=True)
    dump(
        server_home / "collection" / "manifest.json",
        {"schema": 1, "institution": "Studio", "works": []},
    )
    server = create_app(
        server_home / "collection",
        server_home / "institution.sqlite",
        OWNER,
        "Studio",
    )

    with ExitStack() as cleanup:
        for current in (desktop, server):
            for key, stop in list(current.extensions.items()):
                if key.startswith("stop_") and callable(stop):
                    cleanup.callback(stop)

        desktop_page = desktop.test_client().get("/team")
        assert desktop_page.status_code == 200
        assert b'href="/team/organization-link"' in desktop_page.data
        assert b">Organization identity<" in desktop_page.data
        assert desktop.test_client().get("/team/organization-link").status_code == 200

        server_page = server.test_client().get("/team")
        assert server_page.status_code == 200
        assert b'data-team-navigation' in server_page.data
        assert b"Organization identity" not in server_page.data
        assert b'href="/team/organization-link"' not in server_page.data
        assert server.test_client().get("/team/organization-link").status_code == 404
