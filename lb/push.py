"""Web Push for the lb dashboard PWA, with no third-party library.

Pushes carry NO payload: the browser's push service (Apple, Google, Mozilla)
only learns "wake up". The service worker then fetches /alerts from the
scheduler over the tailnet and shows the notification itself. So only the
VAPID signature (RFC 8292, ES256) is needed, not payload encryption (RFC 8291),
and no alert text leaves the tailnet.
"""
from __future__ import annotations

import base64
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

try:   # python3-cryptography: on wombat (Ubuntu ships it); only needed to sign
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
except ImportError:   # pragma: no cover
    hashes = serialization = ec = decode_dss_signature = None

# Endpoints we will POST to: the browsers' push services only (the subscribe
# call is unauthenticated, so it must not become a way to make wombat fetch URLs).
PUSH_HOSTS = (".push.apple.com", "fcm.googleapis.com", ".push.services.mozilla.com",
              ".notify.windows.com", "android.googleapis.com")


def b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def allowed_endpoint(url: str) -> bool:
    u = urllib.parse.urlsplit(url)
    host = (u.hostname or "").lower()
    return u.scheme == "https" and any(host == h.lstrip(".") or host.endswith(h) for h in PUSH_HOSTS)


class Vapid:
    def __init__(self, path: str, subject: str):
        self.subject = subject
        if os.path.exists(path):
            with open(path, "rb") as f:
                self.key = serialization.load_pem_private_key(f.read(), None)
        else:
            self.key = ec.generate_private_key(ec.SECP256R1())
            old = os.umask(0o077)
            try:
                with open(path, "wb") as f:
                    f.write(self.key.private_bytes(serialization.Encoding.PEM,
                                                   serialization.PrivateFormat.PKCS8,
                                                   serialization.NoEncryption()))
            finally:
                os.umask(old)
        self.public = b64u(self.key.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint))

    def jwt(self, endpoint: str) -> str:
        u = urllib.parse.urlsplit(endpoint)
        head = b64u(json.dumps({"typ": "JWT", "alg": "ES256"}).encode())
        body = b64u(json.dumps({"aud": f"{u.scheme}://{u.netloc}", "exp": int(time.time()) + 12 * 3600,
                                "sub": self.subject}).encode())
        der = self.key.sign(f"{head}.{body}".encode(), ec.ECDSA(hashes.SHA256()))
        r, s = decode_dss_signature(der)
        return f"{head}.{body}.{b64u(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}"

    def send(self, endpoint: str, ttl: int = 3600, urgency: str = "high") -> int:
        """POST an empty push. Returns the HTTP status (201 ok; 404/410 = gone)."""
        if not allowed_endpoint(endpoint):
            return 400
        req = urllib.request.Request(endpoint, data=b"", method="POST", headers={
            "TTL": str(ttl), "Urgency": urgency, "Content-Length": "0",
            "Authorization": f"vapid t={self.jwt(endpoint)}, k={self.public}"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status
        except urllib.error.HTTPError as e:
            return e.code
        except OSError:
            return 0
