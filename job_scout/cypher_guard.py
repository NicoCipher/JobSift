"""Final duplicate check inside the existing serialized client publisher."""
import hashlib
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

from job_scout.cypher_trial import posting_key
from job_scout.domain.daily_batch import RetryableDestinationConflict as Conflict

# Same registered physical US destination as manual_yield. Other tab is read-only.
US = "7f8a8f269a258747cfbb70bfae21a2d53faebd0bffe2671481236e6dcccfedbb"


def fingerprint(book, tab_id):
    return hashlib.sha256(f"{book}:{tab_id}".encode()).hexdigest()


def europe_tab_id():
    """Private operator setting. Never infer a replacement from live metadata."""
    value = os.getenv("JOBSIFT_CYPHER_EUROPE_TAB_ID")
    if value is None:
        try:
            value = (Path.home() / ".config/jobsift/cypher-europe-tab-id").read_text().strip()
        except (OSError, UnicodeError, RuntimeError):
            raise Conflict("Missing private Europe tab configuration") from None
    if not re.fullmatch(r"0|[1-9][0-9]{0,9}", value) or int(value) > 2147483647:
        raise Conflict("Invalid private Europe tab configuration")
    return int(value)


def identity(url):
    try:
        source, value = posting_key(url.strip())
        if source == "greenhouse":
            if not value[1].isdigit():
                raise ValueError
            return source, value[1]
        if source == "workable" and not re.fullmatch(
            r"/[^/]+/j/[^/]+(?:/apply)?/?", urlsplit(url).path
        ):
            raise ValueError
        return source, value
    except (ValueError, TypeError, AttributeError, IndexError) as exc:
        raise Conflict("Unrecognized posting identity; reconcile privately") from exc


def check(gateway, destination, expected, additions, batch_id, metadata):
    book = destination.spreadsheet_id
    target = fingerprint(book, destination.sheet_id)
    pins = {fingerprint(book, m["sheet_id"]) for m in metadata}
    if US not in pins and target != US:
        return
    if target != US:
        raise Conflict("Secondary tab has no delivery authority")
    if len(metadata) != 2 or len(pins) != 2 or US not in pins:
        raise Conflict("Unexpected workbook layout")
    secondary = fingerprint(book, europe_tab_id())
    if secondary == US or pins != {US, secondary}:
        raise Conflict("Europe tab identity changed")
    seen, roles = set(), set()
    header = list(destination.header)
    link = header.index("Job Link")
    marker = header.index("Batch ID")
    def role(row):
        return tuple(" ".join(row[header.index(k)].casefold().split())
                     for k in ("Company Name", "Job Title"))

    for pin in (secondary, US):
        names = [m["title"] for m in metadata if fingerprint(book, m["sheet_id"]) == pin]
        if len(names) != 1 or (pin == US and names[0] != destination.tab_name):
            raise Conflict("Missing or changed Cypher tab")
        table = gateway.read_table_rows(book, names[0])
        if not table or table[0] != header:
            raise Conflict("Cypher header drift")
        if any(len(row) > len(header) or len(row) <= link for row in table[1:]):
            raise Conflict("Malformed Cypher table")
        padded = [row + [""] * (len(header) - len(row)) for row in table]
        if pin == US and padded != expected:
            raise Conflict("Destination changed during delivery")
        for row in padded[1:]:
            if row[marker] == batch_id:
                raise Conflict("Existing batch marker requires journal reconciliation")
            seen.add(identity(row[link]))
            roles.add(role(row))
    for row in additions:
        key, pair = identity(row[link]), role(row)
        if row[marker] != batch_id or not all(pair) or key in seen or pair in roles:
            raise Conflict("Duplicate, regional copy or invalid batch; reprepare before delivery")
        seen.add(key)
        roles.add(pair)
