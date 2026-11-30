"""Exercise targeted, signed and replay-safe SAML SOAP logout."""

from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
import secrets
from urllib.parse import parse_qs, urlsplit

from lxml import etree
from onelogin.saml2.constants import OneLogin_Saml2_Constants as SAML
from onelogin.saml2.utils import OneLogin_Saml2_Utils as Toolkit

from institution import create_app
from team_saml_logout import ASSERTION, DS, PATH, PROTOCOL, SOAP
from test_team_saml import ISSUER, TEAM, saml_document, signing_material


def test_signed_logout_is_session_scoped_and_resists_replay(tmp_path, monkeypatch):
    origin = "https://saml.example"
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", origin)
    monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: None)
    (tmp_path / "objects").mkdir()
    (tmp_path / "manifest.json").write_text('{"institution":"station","schema":1,"works":[]}', encoding="utf8")
    operator = secrets.token_urlsafe(32)
    key, cert = signing_material()
    other_key, other_cert = signing_material()
    app = create_app(tmp_path, tmp_path / "team.sqlite", operator, "station")
    with ExitStack() as stack:
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                stack.callback(stop)
        admin = app.test_client()
        configured = admin.put("/api/team/identity", base_url=origin, headers=TEAM | {
            "Authorization": "Bearer " + operator,
        }, json={
            "enabled": True, "entity_id": ISSUER, "login_url": "https://idp.example/saml", "signing_certificate": cert,
            "email_attribute": "email", "domains": ["station.example"], "jit": True, "signed_logout": True, "revision": "",
        })
        assert configured.status_code == 200

        def sign_in(client, index, subject="federated-user", email="crew@station.example"):
            started = client.get("/team/sso", base_url=origin)
            params = parse_qs(urlsplit(started.location).query)
            login = etree.fromstring(Toolkit.decode_base64_and_inflate(params["SAMLRequest"][0]))
            assertion = saml_document(origin, login.get("ID"), email, subject, key, cert, session_index=index)
            return client.post("/team/sso/acs", base_url=origin, data={
                "RelayState": params["RelayState"][0], "SAMLResponse": assertion,
            })

        target, duplicate, sibling, unrelated = [app.test_client() for _ in range(4)]
        assert sign_in(target, "idp-session-1").status_code == 303
        assert sign_in(duplicate, "idp-session-1").status_code == 303
        assert sign_in(sibling, "idp-session-2").status_code == 303
        assert sign_in(unrelated, "idp-session-1", subject="another-user", email="other@station.example").status_code == 303

        def notice(*, target_origin=origin, stale=False, index="idp-session-1", signed=True, tamper=False,
                   signing_key=key, signing_certificate=cert):
            instant = datetime.now(UTC) - timedelta(minutes=10 if stale else 0)
            envelope = etree.Element(SOAP + "Envelope")
            body = etree.SubElement(envelope, SOAP + "Body")
            logout = etree.Element(PROTOCOL + "LogoutRequest", ID="_" + secrets.token_hex(16), Version="2.0",
                                   IssueInstant=instant.strftime("%Y-%m-%dT%H:%M:%SZ"), Destination=target_origin + PATH)
            etree.SubElement(logout, ASSERTION + "Issuer").text = ISSUER
            etree.SubElement(logout, ASSERTION + "NameID").text = "federated-user"
            if index is not None:
                etree.SubElement(logout, PROTOCOL + "SessionIndex").text = index
            if signed:
                logout = etree.fromstring(Toolkit.add_sign(etree.tostring(logout), signing_key, signing_certificate))
            if tamper:
                logout.find(ASSERTION + "NameID").text = "another-user"
            body.append(logout)
            return etree.tostring(envelope), logout.get("ID")

        def post(data):
            return admin.post(PATH, base_url=origin, data=data, content_type="text/xml")

        def access(client):
            return client.get("/api/team/account", base_url=origin).status_code

        for malformed in (
            notice(signed=False), notice(target_origin="https://another.example"), notice(stale=True),
            notice(index=None), notice(tamper=True), notice(signing_key=other_key, signing_certificate=other_cert),
        ):
            assert post(malformed[0]).status_code == 403
            assert [access(client) for client in (target, sibling, unrelated)] == [200, 200, 200]
        wrapped = etree.fromstring(notice()[0])
        signed_message = wrapped[0][0]
        signed_message.remove(signed_message.find(DS + "Signature"))
        signed_message.append(etree.fromstring(notice()[0])[0][0])
        assert post(etree.tostring(wrapped)).status_code == 403
        assert post(b"x" * (64 * 1024 + 1)).status_code == 413

        data, request_id = notice()
        response = post(data)
        assert response.status_code == 200 and response.cache_control.no_store
        result = etree.fromstring(response.data).find(f"{SOAP}Body/{PROTOCOL}LogoutResponse")
        assert result.get("InResponseTo") == request_id
        assert [access(client) for client in (target, sibling, unrelated)] == [401, 200, 200]
        assert access(duplicate) == 401
        assert sign_in(target, "idp-session-1").status_code == 403
        assert sign_in(target, "idp-session-3").status_code == 303
        assert post(data).status_code == 200
        assert [access(client) for client in (target, sibling, unrelated)] == [200, 200, 200]
