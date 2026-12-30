from types import SimpleNamespace
from unittest import TestCase

import httpx

from job_scout.application_proof import probe_application

GH = "https://job-boards.greenhouse.io/fixture/jobs/123"
WD = "https://fixture.wd5.myworkdayjobs.com/en-US/Careers/job/Remote/Engineer_R-99"
FORM = ('<form method="post" enctype="multipart/form-data"><input type="email" name="email">'
        '<input type="file" name="resume"><button type="submit">Apply</button></form>')


class TestHostedApplication(TestCase):
    def test_observed_form_required(self):
        for provider, board, posting, canonical, application in (
            ("greenhouse", "fixture", "123", GH, GH),
            ("workday", "fixture.wd5.myworkdayjobs.com:fixture:Careers", "R-99", WD, WD + "/apply"),
        ):
            for url, html, accepted, requests in (
                (application, FORM, True, 1),
                (application, '<form method="get"><input name="q"></form>' + FORM, True, 1),
                (application, FORM + FORM, False, 1),
                (application, FORM.replace('name="email"', 'id="email"'), False, 1),
                (application, FORM.replace('name="resume"', 'id="resume"'), False, 1),
                (application, FORM.replace('enctype="multipart/form-data"', ''), False, 1),
                (application, FORM.replace("<button", '<button formenctype="text/plain"'), False, 1),
                (application, "<p>Vacancy open</p><button>Apply</button>", False, 1),
                (application, "Applications are closed" + FORM, False, 1),
                (application, "<p>This job posting has been withdrawn.</p>" + FORM, False, 1),
                (application, "<p>The application deadline has passed.</p>" + FORM, False, 1),
                (application, "<p>Application deadline has expired.</p>" + FORM, False, 1),
                (application, "<p>This vacancy has expired.</p>" + FORM, False, 1),
                (application, "<p>Withdrawn applications can be resubmitted.</p>" + FORM, True, 1),
                (application, "<p>You may withdraw your application.</p>" + FORM, True, 1),
                (application, "<p>The application deadline is tomorrow.</p>" + FORM, True, 1),
                (application, FORM.replace("post", "dialog"), False, 1),
                (application, FORM.replace("<form", "<form hidden"), False, 1),
                (application, FORM.replace("<button", "<button disabled"), False, 1),
                (application, FORM.replace("<button", '<button formmethod="get"'), False, 1),
                (application, FORM.replace("resume", "avatar"), False, 1),
                (application, FORM.replace("<form", '<form action="/other"'), False, 1),
                (application.replace("/Remote/", "/Other/").replace("/123", "/124"), FORM, False, 0),
                (None, FORM, False, 0),
            ):
                with self.subTest(provider=provider, url=url, html=html):
                    job = SimpleNamespace(source=provider, source_board_id=board, source_job_id=posting,
                                          canonical_url=canonical, apply_url=url)
                    calls = []

                    def respond(request, *, calls=calls, html=html):
                        calls.append((request.method, str(request.url)))
                        return httpx.Response(200, text=html, headers={"Content-Type": "text/html"})

                    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
                        proof = probe_application(job, client, remaining_requests=1)
                    self.assertEqual(calls, [("GET", application)] * requests)
                    self.assertEqual(proof.status == "visible_application_controls", accepted, proof)
                    self.assertEqual(proof.form_url, application if accepted else None)
                    self.assertEqual(bool(proof.body_sha256), accepted)
                    if html.startswith((
                        "Applications are closed",
                        "<p>This job posting has been withdrawn.",
                        "<p>The application deadline has passed.",
                        "<p>Application deadline has expired.",
                        "<p>This vacancy has expired.",
                    )):
                        self.assertEqual(proof.status, "form_closed_signal")
