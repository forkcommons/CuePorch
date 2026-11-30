"""PlayReady signaling for the operator-provisioned CENC profile."""

from base64 import b64encode
from struct import pack
from uuid import UUID

from protected_dash_media import atom
from widevine_proxy import provisioning_inputs


SYSTEM = UUID("9a04f079-9840-4286-ab92-e65be0885f95")
KEY_SYSTEM = "com.microsoft.playready.recommendation"
WRM_NS = "http://schemas.microsoft.com/DRM/2007/03/PlayReadyHeader"


def provisioning(payload):
    kid, key, bearer = provisioning_inputs(payload)
    guid = b64encode(UUID(bytes=kid).bytes_le).decode("ascii")
    # The browser uses the same-origin CuePorch license route. The header
    # has no independent license URL, custom data, or embedded license.
    header = (f'<WRMHEADER xmlns="{WRM_NS}" version="4.2.0.0"><DATA><PROTECTINFO><KIDS>'
              f'<KID ALGID="AESCTR" VALUE="{guid}"></KID></KIDS></PROTECTINFO></DATA></WRMHEADER>').encode("utf-16-le")
    pro = pack("<IHHH", 10 + len(header), 1, 1, len(header)) + header
    pssh = atom(b"pssh", bytes(4) + SYSTEM.bytes + pack(">I", len(pro)) + pro)
    return kid, key, pssh, bearer
