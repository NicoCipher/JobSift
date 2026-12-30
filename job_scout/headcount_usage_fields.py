"""Pure Headcount quota-field checks; no storage, transport, or credentials."""
from __future__ import annotations

import json
import re
from datetime import UTC, date, datetime, timedelta
from email.utils import format_datetime, parsedate_to_datetime

_MAX_NUMBER = 1_000_000_000
_TIME_BASIS = {
    "requestMetrics": "admitted_at_utc_day",
    "returnedRecordMetrics": "finalized_at_utc_day",
    "pendingAndRejections": "included_on_admission_day",
}
_COUNTERS = (
    "request_events", "charged_requests", "pending_requests", "rate_limited_requests", "usage_limited_requests",
    "http_status_2xx", "http_status_3xx", "http_status_4xx", "http_status_5xx", "returned_records",
    "job_records_returned", "company_records_returned",
)


DAILY_REQUEST_CAP = 1_000
FREE_TIER_RECORD_ALLOWANCE = 100_000
ANALYTICS_BODY_CAP = 128 * 1024


def usage_window(now):
    aware = _utc(now)
    start = datetime(aware.year, aware.month, 1, tzinfo=UTC)
    tomorrow = datetime(aware.year, aware.month, aware.day, tzinfo=UTC) + timedelta(days=1)
    return start.strftime("%Y-%m-%dT%H:%M:%SZ"), min(tomorrow, start + timedelta(days=31)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _utc(value):
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("trusted UTC observation unavailable")
    return value.astimezone(UTC)


def _canonical_utc(value):
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)", value,
    ):
        raise ValueError("explicit UTC proof unavailable")
    return datetime.fromisoformat(value).astimezone(UTC)


def _header(response, name, *, optional=False):
    values = response.headers.get_list(name)
    if optional and not values:
        return None
    if len(values) != 1 or not values[0] or "," in values[0]:
        raise ValueError("quota header unavailable or ambiguous")
    return values[0]


def _uint(value):
    if not isinstance(value, str) or not re.fullmatch(r"(?:0|[1-9][0-9]{0,9})", value):
        raise ValueError("invalid quota counter")
    result = int(value)
    if result > _MAX_NUMBER:
        raise ValueError("invalid quota counter")
    return result


def _int(value):
    return type(value) is int and 0 <= value <= _MAX_NUMBER


def _triad(response, base, limit):
    used = _uint(_header(response, base + "-Used"))
    total = _uint(_header(response, base + "-Limit"))
    remaining = _uint(_header(response, base + "-Remaining"))
    if total != limit or used > total or remaining != total - used:
        raise ValueError("quota header arithmetic inconsistent")
    return used


def _unique_json(response):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("ambiguous response body")
            result[key] = value
        return result

    def invalid(_):
        raise ValueError("invalid response body")

    return json.loads(response.content, object_pairs_hook=pairs, parse_constant=invalid)


def _month_reset(now):
    return datetime(now.year + (now.month == 12), 1 if now.month == 12 else now.month + 1, 1, tzinfo=UTC)


def _analytics_records(body, request, sent, received, daily_used):
    from_ts, to_ts = usage_window(sent)
    if sorted(request.url.params.multi_items()) != [("from", from_ts), ("to", to_ts)]:
        raise ValueError("analytics scope is not exact unfiltered month window")
    timestamp = _canonical_utc(body.get("query_timestamp"))
    if not sent <= timestamp <= received or body.get("time_basis") != _TIME_BASIS or "group_by" not in body or body["group_by"] is not None:
        raise ValueError("analytics time/group authority unavailable")
    rows = body.get("data")
    if not isinstance(rows, list) or len(rows) > 31:
        raise ValueError("analytics rows invalid")
    days = set()
    total = 0
    for row in rows:
        if not isinstance(row, dict) or row.get("group") != "all" or not isinstance(row.get("day"), str):
            raise ValueError("analytics group/day invalid")
        day = date.fromisoformat(row["day"])
        if day.isoformat() != row["day"] or day in days or not sent.date().replace(day=1) <= day <= sent.date():
            raise ValueError("analytics period invalid")
        days.add(day)
        if not all(_int(row.get(name)) for name in _COUNTERS) or row["pending_requests"] != 0:
            raise ValueError("analytics counters invalid")
        if (row["returned_records"] != row["job_records_returned"] + row["company_records_returned"]
                or any(row[name] > row["request_events"] for name in _COUNTERS[1:9])
                or sum(row[name] for name in _COUNTERS[5:9]) > row["request_events"]):
            raise ValueError("analytics counters inconsistent")
        if day == sent.date() and row["charged_requests"] > daily_used:
            raise ValueError("analytics admission count contradicts daily header")
        total += row["returned_records"]
    return total


def _check_response_freshness(response, sent, received):
    age = _header(response, "Age", optional=True)
    if age is not None and _uint(age) != 0:
        raise ValueError("response freshness unavailable")
    date_headers = response.headers.get_list("Date")
    if date_headers:
        if len(date_headers) != 1:
            raise ValueError("response freshness unavailable")
        server_date = parsedate_to_datetime(date_headers[0])
        if (server_date.tzinfo is None or server_date.utcoffset() != timedelta(0)
                or format_datetime(server_date.astimezone(UTC), usegmt=True) != date_headers[0]
                or not sent.replace(microsecond=0) <= server_date <= received.replace(microsecond=0)):
            raise ValueError("response freshness unavailable")
