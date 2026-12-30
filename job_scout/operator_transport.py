"""Server-only encrypted transport for evidence carried by public Actions logs."""

import base64
import os
import re

from cryptography.hazmat.primitives.ciphers.aead import AESGCM


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def transport_key(raw: str) -> bytes | None:
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", raw):
        return None
    key = base64.urlsafe_b64decode(raw + "=")
    return key if len(key) == 32 and _b64url(key) == raw else None


def seal_evidence(key: bytes, plaintext: bytes, *, context: str) -> str:
    nonce = os.urandom(12)
    data = AESGCM(key).encrypt(nonce, plaintext, context.encode("ascii"))
    return ".".join(("v1", _b64url(nonce), _b64url(data[:-16]), _b64url(data[-16:])))
