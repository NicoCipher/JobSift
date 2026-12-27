"""Encrypted local checkpoint format, with no live transport or issuer.

Only canonical quota counters are sealable. Callers must supply an independently
verified repository/ref and exact immutable parent. An authenticated ciphertext
does not prove that the parent is the latest authoritative quota checkpoint.
"""
from __future__ import annotations

import os
import re

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from job_scout.storage.shared_index_counter_snapshot import (
    MAX_COUNTER_CHECKPOINT_BYTES,
    decode_counter_checkpoint,
    encode_counter_checkpoint,
)
from job_scout.storage.shared_index_quota import _encode
from job_scout.storage.shared_quota_v2_preview import CursorImage

# Fixed checkpoint purpose, separate from the existing Neon transfer journal.
_PURPOSE = "jobsift-index-counter-checkpoint-v1"


def _associated_data(repository_id: str, ref: str, parent: str) -> bytes:
    if (type(repository_id) is not str or not re.fullmatch(r"[1-9][0-9]{0,19}", repository_id)
            or type(ref) is not str or ref != "refs/heads/jobsift-index-quota-ledger"
            or type(parent) is not str or not re.fullmatch(r"[0-9a-f]{40}", parent)
            or parent == "0" * 40):
        raise ValueError("invalid checkpoint binding")
    return _encode([_PURPOSE, repository_id, ref, parent]).encode("utf-8")


def seal_counter_checkpoint(rows: tuple[CursorImage, ...], *, key: bytes,
                            repository_id: str, ref: str, parent: str) -> bytes:
    if type(key) is not bytes or len(key) != 32:
        raise ValueError("dedicated checkpoint key required")
    aad = _associated_data(repository_id, ref, parent)
    raw = encode_counter_checkpoint(rows)
    nonce = os.urandom(12)
    return nonce + AESGCM(key).encrypt(nonce, raw, aad)


def open_counter_checkpoint(ciphertext: bytes, *, key: bytes, repository_id: str,
                            ref: str, parent: str) -> tuple[CursorImage, ...]:
    if (type(key) is not bytes or len(key) != 32 or type(ciphertext) is not bytes
            or not 28 < len(ciphertext) <= MAX_COUNTER_CHECKPOINT_BYTES + 28):
        raise ValueError("invalid encrypted checkpoint")
    aad = _associated_data(repository_id, ref, parent)
    plaintext = AESGCM(key).decrypt(ciphertext[:12], ciphertext[12:], aad)
    return decode_counter_checkpoint(plaintext)
