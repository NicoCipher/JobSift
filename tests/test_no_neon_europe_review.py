from datetime import UTC, datetime
from unittest import TestCase
from unittest.mock import Mock

import httpx
import pytest

from validation.no_neon_discovery.europe import EUROPE_BOARD_URLS, collect_europe_review

NOW = datetime(2026, 12, 19, 13, tzinfo=UTC)
PERSONIO_BODY = b"""<workzag-jobs><position><id>42</id><name>Software Engineer</name>
<createdAt>2026-12-19T12:00:00Z</createdAt></position></workzag-jobs>"""
TEAMTAILOR_BODY = b"""<rss><channel><item>
<guid>2dbf291a-eaca-491c-a362-658e05a040fe</guid>
<link>https://career.teamtailor.com/jobs/42-engineer</link>
<title>Engineer</title><pubDate>Sat, 19 Dec 2026 12:00:00 +0000</pubDate>
</item></channel></rss>"""


def response(source, content, *, url=None, status=200, headers=None):
    return httpx.Response(
        status,
        request=httpx.Request("GET", url or EUROPE_BOARD_URLS[source]),
        headers=headers or {"Content-Type": "application/xml"},
        content=content,
    )


class EuropeanReviewTest(TestCase):
    def test_personio_does_not_promote_creation_date(self):
        get = Mock(return_value=response("personio", PERSONIO_BODY))
        report = collect_europe_review("personio", NOW, get=get)
        get.assert_called_once_with(EUROPE_BOARD_URLS["personio"])
        self.assertEqual(report["requests"], 1)
        self.assertEqual(report["raw_rows"], 1)
        (lead,) = report["review_only"]
        self.assertIsNone(lead["posting_signal"])
        self.assertEqual(lead["delivery_disposition"], "unverified_review_only")

    def test_teamtailor_does_not_promote_recent_advertised_date(self):
        get = Mock(return_value=response("teamtailor", TEAMTAILOR_BODY))
        report = collect_europe_review("teamtailor", NOW, get=get)
        get.assert_called_once_with(EUROPE_BOARD_URLS["teamtailor"])
        (lead,) = report["review_only"]
        self.assertEqual(lead["posting_signal"], "2026-12-19T12:00:00+00:00")
        self.assertEqual(lead["review_reason"], "advertised_date_only")

    def test_actual_recruitee_offers_shape_does_not_claim_original_date(self):
        xml = b"""<offers><offer><id>42</id><slug>example</slug><title>Engineer</title>
<company_name>Tellent</company_name><careers_url>https://careers.tellent.com/o/example</careers_url>
<published_at>2026-12-19 12:00:00 UTC</published_at></offer></offers>"""
        get = Mock(return_value=response("recruitee", xml))
        report = collect_europe_review("recruitee", NOW, get=get)
        self.assertEqual(report["status"], "reviewed_not_delivery_verified")
        self.assertEqual(report["requests"], 1)
        self.assertEqual(report["normalized"], 1)
        (lead,) = report["review_only"]
        self.assertEqual(lead["review_reason"], "published_date_not_original_vacancy_proof")
        get.assert_called_once_with(EUROPE_BOARD_URLS["recruitee"])
        bad = response("recruitee", xml.replace(b"careers.tellent.com", b"example.com"))
        self.assertEqual(collect_europe_review("recruitee", NOW, get=lambda _: bad)["status"], "parse_failed")

    def test_wrong_board_redirect_rate_limit_incomplete_or_bad_xml(self):
        for data, expected_status in (
            ({"url": "https://foreign.example/jobs.rss"}, "unexpected_response"),
            ({"status": 301}, "unexpected_response"),
            ({"status": 429}, "rate_limited"),
            ({"headers": {"Content-Type": "application/xml", "Content-Length": "1"}},
             "incomplete_or_oversized"),
            ({"content": b"<rss><channel>"}, "parse_failed"),
        ):
            with self.subTest(expected_status=expected_status):
                capture = response("teamtailor", **({"content": TEAMTAILOR_BODY} | data))
                get = Mock(return_value=capture)
                report = collect_europe_review("teamtailor", NOW, get=get)
                self.assertEqual(report["status"], expected_status)
                self.assertEqual(report["requests"], 1)
                self.assertIsNone(report["raw_rows"])
                self.assertEqual(report["review_only"], [])
                get.assert_called_once()


RECRUITEE_BODY = b"""<offers><offer><id>42</id><slug>example</slug><title>Engineer</title>
<company_name>Tellent</company_name><careers_url>https://careers.tellent.com/o/example</careers_url>
<published_at>2026-12-19 12:00:00 UTC</published_at></offer></offers>"""


def test_local_review_checkpoint_restarts_and_reuses_only_valid_unchanged_feeds(tmp_path, monkeypatch, capsys):
    import json
    import os
    import sys
    from datetime import timedelta
    from functools import partial

    from validation.no_neon_discovery import search

    body_by_url = {
        EUROPE_BOARD_URLS["personio"]: PERSONIO_BODY,
        EUROPE_BOARD_URLS["teamtailor"]: TEAMTAILOR_BODY.replace(b"Sat, 19 Dec 2026 12", b"Wed, 16 Dec 2026 14"),
        EUROPE_BOARD_URLS["recruitee"]: RECRUITEE_BODY,
    }
    network = []
    warm = False

    def fake(request):
        url = str(request.url)
        assert request.method == "GET" and url in body_by_url
        assert request.headers.get("Accept-Encoding") == "identity"
        assert request.headers.get("If-None-Match") == ('"revision-one"' if warm else None)
        body = b"" if warm else body_by_url[url]
        network.append((url, len(body)))
        return httpx.Response(
            304 if warm else 200, headers={"Content-Type": "application/xml", "ETag": '"revision-one"'},
            stream=httpx.ByteStream(body),
        )

    original = search.search
    monkeypatch.setattr(search, "_https_transport", lambda _: httpx.MockTransport(fake))
    path = tmp_path / "feeds.private.json"
    monkeypatch.setattr(sys, "argv", ["search", "--skip-discovery", "--review-feed-checkpoint", str(path)])
    mask = os.umask(0o077)
    try:
        def run(when):
            monkeypatch.setattr(search, "search", partial(
                original, now=when, company_search=lambda **_: {"status": "offline"},
                job_search=lambda *_: {"status": "offline"},
                optional_search=lambda *_: {"status": "offline"},
            ))
            search.main()
            return json.loads(capsys.readouterr().out)

        first = run(NOW)
        warm = True
        restarted = run(NOW + timedelta(hours=2))
    finally:
        os.umask(mask)

    assert stat_mode(path) == 0o600
    assert sum(n for _, n in network[:3]) == sum(map(len, body_by_url.values()))
    assert sum(n for _, n in network[3:]) == 0
    assert len(network) == 6
    for source in EUROPE_BOARD_URLS:
        assert first["providers"][source]["raw_rows"] == restarted["providers"][source]["raw_rows"] == 1
        assert restarted["providers"][source]["feed_not_modified"] is True
        assert restarted["providers"][source]["response_bytes"] == 0
        assert restarted["providers"][source]["feed_delta"] == {"new": 0, "changed": 0, "unchanged": 1}
    assert len(first["providers"]["teamtailor"]["review_only"]) == 1
    assert restarted["providers"]["teamtailor"]["review_only"] == []
    for source in ("personio", "recruitee"):
        assert first["providers"][source]["review_only"] == restarted["providers"][source]["review_only"]
        assert restarted["providers"][source]["review_only"][0]["delivery_disposition"] == "unverified_review_only"
    assert restarted["links_published"] == 0 and not restarted["delivery_history_checked"]
    assert "<workzag-jobs>" not in path.read_text()


def stat_mode(path):
    return path.stat().st_mode & 0o777


def test_review_feed_records_diffs_without_closure_and_rejects_unbound_304(tmp_path):
    from datetime import timedelta

    from validation.no_neon_discovery.review_feed_checkpoint import ReviewFeedCheckpoint

    state = ReviewFeedCheckpoint()
    bad_304 = response("personio", b"", status=304)
    assert collect_europe_review("personio", NOW, get=lambda _: bad_304, checkpoint=state)["raw_rows"] is None
    first = collect_europe_review(
        "personio", NOW, checkpoint=state,
        get=lambda _: response("personio", PERSONIO_BODY,
                               headers={"Content-Type": "application/xml", "ETag": '"one"'}),
    )
    assert first["feed_delta"] == {"new": 1, "changed": 0, "unchanged": 0}
    def refresh(_, *, headers):
        assert headers == {"If-None-Match": '"one"'}
        return response(
            "personio", PERSONIO_BODY.replace(b"Software Engineer", b"Backend Engineer"),
            headers={"Content-Type": "application/xml", "ETag": '"two"'},
        )
    second = collect_europe_review("personio", NOW + timedelta(minutes=1), get=refresh, checkpoint=state)
    assert second["feed_delta"] == {"new": 0, "changed": 1, "unchanged": 0}
    rejected = collect_europe_review("personio", NOW, get=lambda *_a, **_k: bad_304, checkpoint=state)
    assert rejected["status"] == "unexpected_response"
    assert state.states["personio"].etag == '"two"'
    path = tmp_path / "bad"
    state.save(path)
    path.write_bytes(path.read_bytes().replace(b"Backend", b"Forged "))
    assert not ReviewFeedCheckpoint.load(path, EUROPE_BOARD_URLS).states


def test_checkpoint_refuses_unrelated_file_and_symlink(tmp_path):
    from validation.no_neon_discovery.review_feed_checkpoint import ReviewFeedCheckpoint

    unrelated = tmp_path / "unrelated"
    unrelated.touch(mode=0o600)
    unrelated.write_bytes(b'{"notes":"do not replace"}')
    symlink = tmp_path / "link"
    symlink.symlink_to(unrelated)
    for candidate in (unrelated, symlink):
        with pytest.raises(ValueError, match="refusing to overwrite"):
            ReviewFeedCheckpoint().save(candidate)
    assert unrelated.read_bytes() == b'{"notes":"do not replace"}'
    assert symlink.is_symlink()
