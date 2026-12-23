import io
import unittest
from unittest.mock import Mock
from urllib.error import HTTPError

from validation.teamtailor_rss_v1.collect import collect_board

URL = "https://sample.teamtailor.com/jobs.rss"
XML = b"""<rss><channel><item><guid>2dbf291a-eaca-491c-a362-658e05a040fe</guid>
<link>https://sample.teamtailor.com/jobs/42-engineer</link><title>Engineer</title>
<pubDate>Fri, 18 Dec 2026 15:00:00 +0000</pubDate><remoteStatus>fully</remoteStatus>
</item></channel></rss>"""


class Response(io.BytesIO):
    status = 200

    def __init__(self, body=XML, url=URL, length=None):
        super().__init__(body)
        self.url = url
        self.headers = {} if length is None else {"Content-Length": length}

    def geturl(self):
        return self.url


class TeamtailorCollectionTests(unittest.TestCase):
    def test_exact_native_feed_is_fetched_once(self):
        opener = Mock()
        opener.open.return_value = Response(length=str(len(XML)))
        sample = collect_board("sample", opener=opener)
        self.assertEqual(sample.outcome, "collected")
        self.assertEqual(len(sample.leads), 1)
        self.assertEqual(sample.leads[0].position_id, "42")
        self.assertIsNotNone(sample.leads[0].advertised_at)
        self.assertEqual(opener.open.call_count, 1)
        self.assertEqual(opener.open.call_args.args[0].full_url, URL)

    def test_invalid_board_never_makes_a_request(self):
        opener = Mock()
        for key in ("sample.evil", "sample/jobs", "../sample", "Sample", "sample@other"):
            self.assertEqual(collect_board(key, opener=opener).outcome, "invalid_board")
        opener.open.assert_not_called()

    def test_cross_board_redirect_or_partial_feed_does_not_produce_leads(self):
        opener = Mock()
        opener.open.return_value = Response(url="https://elsewhere.teamtailor.com/jobs.rss")
        self.assertEqual(collect_board("sample", opener=opener).outcome, "unexpected_response")
        opener.open.return_value = Response(length=str(len(XML) + 1))
        result = collect_board("sample", opener=opener)
        self.assertEqual(result.outcome, "incomplete_or_oversized")
        self.assertEqual(result.leads, ())

    def test_rate_limit_is_explicit_and_never_retried(self):
        opener = Mock()
        opener.open.side_effect = HTTPError(URL, 429, "rate limited", {}, None)
        self.assertEqual(collect_board("sample", opener=opener).outcome, "rate_limited")
        self.assertEqual(opener.open.call_count, 1)

