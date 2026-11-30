"""Validate identity-provider initiated SAML SOAP logout messages."""

from datetime import UTC, datetime
import json
from hashlib import sha256
import re
import secrets
from time import time

from cryptography.hazmat.primitives.serialization import Encoding
from lxml import etree
from onelogin.saml2.constants import OneLogin_Saml2_Constants as SAML
from onelogin.saml2.utils import OneLogin_Saml2_Utils as Toolkit
from onelogin.saml2.xml_utils import OneLogin_Saml2_XML
import xmlsec

PATH = "/team/sso/logout"
MAX_AGE = 300
MAX_BYTES = 64 * 1024
SOAP = "{" + SAML.NS_SOAP + "}"
ASSERTION = "{" + SAML.NS_SAML + "}"
PROTOCOL = "{" + SAML.NS_SAMLP + "}"
DS = "{" + SAML.NS_DS + "}"
ID = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,255}")
SIGNATURES = (xmlsec.Transform.RSA_SHA256, xmlsec.Transform.RSA_SHA384, xmlsec.Transform.RSA_SHA512,
              xmlsec.Transform.ECDSA_SHA256, xmlsec.Transform.ECDSA_SHA384, xmlsec.Transform.ECDSA_SHA512)
CANONICALIZATION = (xmlsec.Transform.EXCL_C14N, xmlsec.Transform.C14N, xmlsec.Transform.C14N11)


def bounded(value):
    return bool(value and len(value) <= 512 and all(ord(char) >= 32 for char in value))

def claim_hash(value):
    return sha256(value.encode("utf-8")).hexdigest()



def subject_hash(name_id):
    if name_id is None or not bounded(name_id.text):
        return None
    return claim_hash(json.dumps([name_id.text, name_id.get("Format", SAML.NAMEID_UNSPECIFIED),
                                  name_id.get("NameQualifier"), name_id.get("SPNameQualifier")], ensure_ascii=False))


def verify(raw, certificate, issuer, destination):
    """Return only data bound by a verified signature over the complete LogoutRequest."""
    try:
        envelope = etree.fromstring(raw, etree.XMLParser(resolve_entities=False, load_dtd=False, no_network=True))
        if envelope.tag != SOAP + "Envelope" or envelope.getroottree().docinfo.doctype:
            return None
        tags = [child.tag for child in envelope]
        if tags not in ([SOAP + "Body"], [SOAP + "Header", SOAP + "Body"]):
            return None
        if len(tags) == 2 and len(envelope[0]):
            return None
        body = envelope[-1]
        if len(body) != 1 or body[0].tag != PROTOCOL + "LogoutRequest":
            return None
        message = body[0]
        if OneLogin_Saml2_XML.validate_xml(message, "saml-schema-protocol-2.0.xsd") is not message:
            return None
        uid = message.get("ID", "")
        instant = Toolkit.parse_SAML_to_time(message.get("IssueInstant"))
        now = time()
        expires = message.get("NotOnOrAfter")
        if (not ID.fullmatch(uid) or message.get("Version") != "2.0" or message.get("Destination") != destination
                or not now - MAX_AGE < instant <= now + 60 or (expires and Toolkit.parse_SAML_to_time(expires) <= now)
                or message.findtext(ASSERTION + "Issuer") != issuer):
            return None
        subject = subject_hash(message.find(ASSERTION + "NameID"))
        indices = [node.text for node in message.findall(PROTOCOL + "SessionIndex")]
        if not subject or not 1 <= len(indices) <= 16 or not all(map(bounded, indices)):
            return None
        signatures = list(envelope.iter(DS + "Signature"))
        if len(signatures) != 1 or signatures[0].getparent() is not message:
            return None
        signature = signatures[0]
        references = signature.findall(f"{DS}SignedInfo/{DS}Reference")
        if (len(references) != 1 or references[0].get("URI") != "#" + uid
                or envelope.xpath("//@ID") != [uid]):
            return None
        xmlsec.tree.add_ids(envelope, ["ID"])
        context = xmlsec.SignatureContext()
        context.key = xmlsec.Key.from_memory(certificate.public_bytes(Encoding.PEM), xmlsec.KeyFormat.CERT_PEM)
        for algorithm in (*CANONICALIZATION, *SIGNATURES):
            context.enable_signature_transform(algorithm)
        for algorithm in (*CANONICALIZATION, xmlsec.Transform.ENVELOPED, xmlsec.Transform.SHA256,
                          xmlsec.Transform.SHA384, xmlsec.Transform.SHA512):
            context.enable_reference_transform(algorithm)
        context.verify(signature)
        return uid, subject, {claim_hash(index) for index in indices}, instant + MAX_AGE
    except (etree.XMLSyntaxError, xmlsec.Error, TypeError, ValueError, OverflowError):
        return None


def response(entity, request_id):
    envelope = etree.Element(SOAP + "Envelope", nsmap={"soap": SAML.NS_SOAP, "samlp": SAML.NS_SAMLP,
                                                       "saml": SAML.NS_SAML})
    body = etree.SubElement(envelope, SOAP + "Body")
    result = etree.SubElement(body, PROTOCOL + "LogoutResponse", ID="_" + secrets.token_hex(16), Version="2.0",
                              IssueInstant=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                              InResponseTo=request_id)
    etree.SubElement(result, ASSERTION + "Issuer").text = entity
    status = etree.SubElement(result, PROTOCOL + "Status")
    etree.SubElement(status, PROTOCOL + "StatusCode", Value=SAML.STATUS_SUCCESS)
    return etree.tostring(envelope, encoding="utf-8", xml_declaration=True)
