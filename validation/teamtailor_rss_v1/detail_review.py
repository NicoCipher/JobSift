"""Offline Teamtailor detail evidence. Never treats datePosted as original publication."""
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

from validation.teamtailor_rss_v1.review import _HOST, _JOB_PATH


@dataclass(frozen=True)
class AdvertisedDetail:
    disposition: str
    advertised_at: datetime | None = None
    first_publication_verified: bool = False


def review_captured_detail(*, canonical_url, feed_url, posting, apply_control_visible, allowed_countries, now):
    if now.utcoffset() is None:
        raise ValueError("An explicit clock offset is required.")
    try:
        expected, actual = urlsplit(feed_url), urlsplit(canonical_url)
        a, b = _JOB_PATH.fullmatch(expected.path), _JOB_PATH.fullmatch(actual.path)
    except (TypeError, ValueError):
        return AdvertisedDetail("listing_mismatch")
    if not (a and b and a.group(1) == b.group(1) and expected.scheme == actual.scheme == "https"
            and expected.netloc == actual.netloc and _HOST.fullmatch(actual.netloc)
            and not any((expected.query, expected.fragment, actual.query, actual.fragment))):
        return AdvertisedDetail("listing_mismatch")
    if not isinstance(posting, dict) or posting.get("@type") != "JobPosting":
        return AdvertisedDetail("metadata_missing")
    if apply_control_visible is not True:
        return AdvertisedDetail("apply_unconfirmed")
    if posting.get("jobLocationType") != "TELECOMMUTE":
        return AdvertisedDetail("remote_unconfirmed")
    countries = posting.get("applicantLocationRequirements")
    countries = [countries] if isinstance(countries, dict) else countries
    if not isinstance(countries, list) or not countries or not all(
        isinstance(c, dict) and c.get("@type") == "Country" and isinstance(c.get("name"), str)
        and c["name"].strip().casefold() in allowed_countries for c in countries
    ):
        return AdvertisedDetail("region_unconfirmed")
    raw = posting.get("datePosted")
    try:
        date = datetime.fromisoformat(raw) if isinstance(raw, str) else None
    except ValueError:
        date = None
    if date is None or date.utcoffset() is None or date > now:
        return AdvertisedDetail("advertised_date_unusable")
    date = date.astimezone(UTC)
    return AdvertisedDetail("stale_advertised" if date < now - timedelta(hours=72) else "fresh_advertised_manual_review", date)



def main() -> int:
    """Evaluate one saved, operator-captured public JobPosting record. Never fetch URLs."""
    import argparse
    import json
    from dataclasses import asdict

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=argparse.FileType("rb"))
    parser.add_argument("--country", action="append", required=True)
    parser.add_argument("--as-of", required=True)
    args = parser.parse_args()
    try:
        with args.capture as capture:
            body = capture.read(65_537)
        if len(body) > 65_536:
            raise ValueError("capture too large")
        payload = json.loads(body)
        url = payload["canonical_url"]
        source = payload["candidate_url"]
        posting = payload["posting"]
        result = review_captured_detail(
            canonical_url=url, feed_url=source, posting=posting,
            apply_control_visible=payload.get("apply_control_visible"),
            allowed_countries={country.strip().casefold() for country in args.country},
            now=datetime.fromisoformat(args.as_of),
        )
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        parser.error("expected a valid bounded capture and an explicit evaluation timezone")
    report = asdict(result)
    report["advertised_at"] = result.advertised_at.isoformat() if result.advertised_at else None
    report["review_only"] = True
    if result.disposition == "fresh_advertised_manual_review":
        report["listing_url"] = url
        report["title"] = posting.get("title")
        report["applicant_location"] = posting.get("applicantLocationRequirements")
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
