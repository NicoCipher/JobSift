import hashlib
import unittest

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from job_scout.canonical_display_pin import PIN_MARKER, open_display_pin, seal_display_pin, validate_recipient
from job_scout.private_link_report import _b64, recipient_public_key

KEY = X25519PrivateKey.from_private_bytes(bytes(range(32)))
OTHER = X25519PrivateKey.from_private_bytes(bytes(range(32, 64)))
PUBLIC = recipient_public_key(KEY)
DIGEST = hashlib.sha256(PUBLIC.encode("ascii")).hexdigest()
EXPECTED = {"run_id": "123", "head_sha": "a" * 40, "attempt": 1,
            "profile_id": "b" * 16, "pin_sha256": "c" * 64}
VALUE = {"runId": EXPECTED["run_id"], "headSha": EXPECTED["head_sha"],
         "profileId": EXPECTED["profile_id"], "pinSha256": EXPECTED["pin_sha256"],
         "clientName": "Actual managed synthetic", "destinationName": "Actual synthetic destination"}


class PinTests(unittest.TestCase):
    def test_exact_six_fields_only_and_private(self):
        marker = seal_display_pin(PUBLIC, DIGEST, VALUE, **EXPECTED)
        self.assertTrue(marker.startswith(PIN_MARKER))
        self.assertEqual(open_display_pin(KEY, marker, **EXPECTED), VALUE)
        for field in ("clientName", "destinationName", "profileId", "pinSha256"):
            self.assertNotIn(VALUE[field], marker)
        self.assertNotEqual(marker, seal_display_pin(PUBLIC, DIGEST, VALUE, **EXPECTED))

    def test_wrong_recipient_binding_or_tamper_fails(self):
        marker = seal_display_pin(PUBLIC, DIGEST, VALUE, **EXPECTED)
        with self.assertRaises(ValueError):
            open_display_pin(OTHER, marker, **EXPECTED)
        for wrong in ({"run_id": "124"}, {"attempt": 2}, {"head_sha": "d" * 40},
                      {"profile_id": "e" * 16}, {"pin_sha256": "f" * 64}):
            with self.assertRaises(ValueError):
                open_display_pin(KEY, marker, **(EXPECTED | wrong))
        position = len(PIN_MARKER) + 30
        tampered = marker[:position] + ("A" if marker[position] != "A" else "B") + marker[position + 1:]
        with self.assertRaises(ValueError):
            open_display_pin(KEY, tampered, **EXPECTED)

    def test_invalid_labels_profile_or_extra_fields_hold(self):
        for patch in ({"clientName": " "}, {"destinationName": "bad\nname"}, {"clientName": "x" * 121},
                      {"profileId": "0" * 16}, {"pinSha256": "0" * 64}, {"spreadsheet": "private"}):
            with self.assertRaises(ValueError):
                seal_display_pin(PUBLIC, DIGEST, VALUE | patch, **EXPECTED)

    def test_wrong_digest_and_low_order_preflight(self):
        with self.assertRaises(ValueError):
            validate_recipient(PUBLIC, "0" * 64)
        low = _b64(bytes(32))
        with self.assertRaises(ValueError):
            validate_recipient(low, hashlib.sha256(low.encode("ascii")).hexdigest())
