from email.message import Message
from unittest import TestCase
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError

from validation.personio_public_feed_v1.collect import collect_personio_leads
from validation.personio_public_feed_v1.review import MAX_FEED_BYTES

URL = "https://fixture.jobs.personio.de/xml?language=en"
BODY = b"<workzag-jobs><position><id>7</id><name>Software Engineer</name></position></workzag-jobs>"


def response(opener, *, url=URL, body=BODY, content_type="application/xml", length=None):
    result = opener.return_value.open.return_value.__enter__.return_value
    result.status = 200
    result.geturl.return_value = url
    result.headers = Message()
    result.headers["Content-Type"] = content_type
    result.headers["Content-Length"] = str(len(body) if length is None else length)
    result.read.return_value = body


class PersonioCollectionTest(TestCase):
    @patch("validation.personio_public_feed_v1.collect.build_opener")
    def test_one_exact_request_produces_review_leads(self, opener: MagicMock):
        response(opener)
        lead, = collect_personio_leads("fixture", "de")
        self.assertEqual(lead.position_id, "7")
        self.assertIsNone(lead.original_posted_at)
        opener.return_value.open.assert_called_once()
        request = opener.return_value.open.call_args.args[0]
        self.assertEqual(request.full_url, URL)
        self.assertNotIn("Authorization", request.headers)
        opener.return_value.open.return_value.__enter__.return_value.read.assert_called_once_with(
            MAX_FEED_BYTES + 1,
        )

    @patch("validation.personio_public_feed_v1.collect.build_opener")
    def test_invalid_board_makes_no_request(self, opener: MagicMock):
        self.assertIsNone(collect_personio_leads("https://fixture.jobs.personio.de", "de"))
        opener.assert_not_called()

    @patch("validation.personio_public_feed_v1.collect.build_opener")
    def test_non_xml_redirect_oversize_and_short_read_are_uncertain(self, opener: MagicMock):
        for options in (
            {"content_type": "text/html"},
            {"url": "https://other.jobs.personio.de/xml?language=en"},
            {"body": b" " * (MAX_FEED_BYTES + 1)},
            {"length": len(BODY) + 1},
        ):
            with self.subTest(keys=tuple(options)):
                response(opener, **options)
                self.assertIsNone(collect_personio_leads("fixture", "de"))

    @patch("validation.personio_public_feed_v1.collect.build_opener")
    def test_rate_limit_and_http_redirect_do_not_retry(self, opener: MagicMock):
        for code in (302, 429):
            with self.subTest(code=code):
                opener.reset_mock()
                opener.return_value.open.side_effect = HTTPError(URL, code, "test", {}, None)
                self.assertIsNone(collect_personio_leads("fixture", "de"))
                opener.return_value.open.assert_called_once()
