"""Offline fixture-only schema carrier proof. No real recipient or random key."""
import hashlib
import json
import socket
import unittest
from dataclasses import replace
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from job_scout.private_link_report import recipient_public_key
from validation.protected_index_fixture_contract import jeh_private_coordinate_schema as private
from validation.protected_index_fixture_contract import jeh_feed_once as feed

RETAINED = {"job_id":"synthetic-only", "page_url":"https://jobseveryhour.com/job/synthetic-only/", "feed":feed.FEED}
CANDIDATE = "https://jobs.lever.co/synthetic/5f9c09f6-30b6-4b0d-b3ed-76cd01da73bd"
CONTEXT = private.Context(123, 1, private.BRANCH, "a"*40)
# Publicly known deterministic fixture scalars, never an owner's actual key.
FIXTURE_RECIPIENT = bytes(range(1,33))
FIXTURE_EPHEMERAL = bytes(range(33,65))


class Prototype(unittest.TestCase):
    def setUp(self):
        self.addCleanup(patch.stopall)
        patch.object(socket.socket,"connect", side_effect=AssertionError("network denied")).start()
        patch.object(socket,"getaddrinfo", side_effect=AssertionError("DNS denied")).start()

    def test_actual_field_coordinates_only_and_ambiguity(self):
        result = private.observe_fields({"actualSourceField":CANDIDATE,"actualEchoField":RETAINED["page_url"],
                                         "title":"synthetic ignored title"}, RETAINED)
        self.assertIsNotNone(result)
        self.assertNotIn(CANDIDATE,repr(result))
        self.assertNotIn("actualSourceField",repr(result))
        self.assertNotIn("synthetic-only",str(private._payload(result)))
        self.assertNotIn("ignored title",str(private._payload(result)))
        self.assertEqual(private._payload(result)["candidate_field"], {"path":["actualSourceField"],"type":"string"})
        for extra in ("ftp://other.invalid/a",CANDIDATE,"https%3a%2f%2fother.invalid",{},[CANDIDATE]):
            self.assertIsNone(private.observe_fields({"x":CANDIDATE,"y":RETAINED["page_url"],"z":extra},RETAINED))
        with self.assertRaises(ValueError):
            private.observe_fields({"synthetic-only":CANDIDATE,"y":RETAINED["page_url"]},RETAINED)

    def test_deterministic_ciphertext_exact_pin_and_purpose(self):
        recipient = X25519PrivateKey.from_private_bytes(FIXTURE_RECIPIENT)
        ephemeral = X25519PrivateKey.from_private_bytes(FIXTURE_EPHEMERAL)
        item = private.observe_fields({"actualSourceField":CANDIDATE,"actualEchoField":RETAINED["page_url"]},RETAINED)
        # Patch every generate operation (including preflight) to fixture values.
        with patch.object(X25519PrivateKey,"generate", return_value=ephemeral), patch.object(private.os,"urandom", return_value=b"f"*12):
            sealed = private.seal_observation(recipient_public_key(recipient),item,context=CONTEXT)
        for raw in (CANDIDATE,"actualSourceField","actualEchoField","synthetic-only"):
            self.assertNotIn(raw.encode(),sealed)
        pin=private.IndependentPin(CONTEXT,private.ARTIFACT,hashlib.sha256(sealed).hexdigest())
        self.assertEqual(private.open_observation(recipient,sealed,independently_authenticated_pin=pin),item)
        for wrong in (replace(pin,artifact="other"),replace(pin,envelope_sha256="0"*64),
                      replace(pin,context=replace(CONTEXT,run_id=124)),replace(pin,context=replace(CONTEXT,head_sha="b"*40))):
            with self.assertRaises(ValueError):
                private.open_observation(recipient,sealed,independently_authenticated_pin=wrong)
        with self.assertRaises(ValueError):
            private.open_observation(ephemeral,sealed,independently_authenticated_pin=pin)
        forged=json.loads(sealed)
        forged["ciphertext"]=("A" if forged["ciphertext"][0]!="A" else "B")+forged["ciphertext"][1:]
        altered=private._json(forged)
        with self.assertRaises(ValueError):
            private.open_observation(recipient,altered,independently_authenticated_pin=replace(
                pin,envelope_sha256=hashlib.sha256(altered).hexdigest()))


if __name__=="__main__": unittest.main()
