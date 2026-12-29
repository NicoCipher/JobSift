from dataclasses import replace
from types import SimpleNamespace
from unittest import TestCase

import httpx

from job_scout.application_proof import probe_application
from job_scout.headcountlabs_verify import _PrivateObservedForm, _PrivateSelectedCandidate

GH = "https://job-boards.greenhouse.io/fixture/jobs/123"
WD = "https://fixture.wd5.myworkdayjobs.com/en-US/Careers/job/Remote/Engineer_R-99"
FORM = ('<form method="post" enctype="multipart/form-data"><input type="email" name="email">'
        '<input type="file" name="resume"><button type="submit">Apply</button></form>')


class TestHostedEvidence(TestCase):
    def test_observation_cannot_move_between_candidates(self):
        for source, board, posting, canonical, application in (
            ("greenhouse", "fixture", "123", GH, GH),
            ("workday", "fixture.wd5.myworkdayjobs.com:fixture:Careers", "R-99", WD, WD + "/apply"),
        ):
            with self.subTest(source=source):
                job = SimpleNamespace(id="fixture", source=source, source_board_id=board,
                                      source_job_id=posting, canonical_url=canonical, apply_url=application)
                transport = httpx.MockTransport(lambda _: httpx.Response(
                    200, text=FORM, headers={"Content-Type": "text/html"}))
                with httpx.Client(transport=transport) as client:
                    proof = probe_application(job, client, remaining_requests=1)
                observed = _PrivateObservedForm.capture(job, proof)
                self.assertIsNotNone(observed)
                candidate = _PrivateSelectedCandidate(job.id, source, board, posting, canonical, application,
                                                      proof.status, observed)
                self.assertTrue(observed.matches(candidate))
                self.assertIsNone(candidate.delivery_evidence)
                for key in ("job_id", "provider", "board", "posting", "canonical", "apply"):
                    self.assertFalse(observed.matches(replace(candidate, **{key: "other"})))
                for changes in ({"status": "form_closed_signal"}, {"body_sha256": None},
                                {"body_sha256": "x" * 64}, {"requests": True}, {"requests": 3},
                                {"form_url": application + "/other"}):
                    self.assertIsNone(_PrivateObservedForm.capture(job, replace(proof, **changes)))
