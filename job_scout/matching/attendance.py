"""High-precision attendance evidence for opted-in, remote-only briefs."""

import re
from uuid import UUID

from job_scout.domain.models import Job
from job_scout.normalization.core import html_to_text

_CLAUSES = re.compile(r"[\n;!?]+|(?<!\w\.\w)\.(?=\s|$)")
_PHYSICAL = re.compile(
    r"\b(?:in[- ]person|on[- ]?site|(?:in|at|to|from) "
    r"(?:(?:(?:the|an?|our) )?|(?:our|the company\x27s) "
    r"(?:(?!(?:home|remote|virtual)\b)[\w-]+ ){1,3})office(?!\s+hours\b))\b"
)
_RECURRENCE = re.compile(
    r"\b(?:daily|(?:bi[- ]?)?weekly|fortnightly|monthly|quarterly|annually|yearly|"
    r"every (?:other )?(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)|"
    r"annual (?=in[- ]person (?:meetings?|retreats?|gatherings?|off[- ]?sites?)\b)|"
    r"(?:each|every|once (?:a|per)|twice (?:a|per))\s+(?:week|month|quarter|year)|"
    r"(?:[1-9][0-9]*|one|two|three|four|five)\s+(?:days?|times?)\s+"
    r"(?:a|per|each|every)\s+(?:week|month|quarter|year)|"
    r"every\s+(?:other|[1-9][0-9]*|two|three|four|six|twelve)\s+"
    r"(?:weeks?|months?|quarters?|years?))\b"
)
_ATTENDANCE = re.compile(
    r"\b(?:attend(?:s|ing|ance)?|join(?:s|ing)?|travel(?:s|ing)?|meet(?:s|ings?|ups?)?|"
    r"sessions?|off[- ]?sites?|retreats?|gatherings?|gather|(?:get|come) together|"
    r"work(?:ing)?\s+(?:from|at|in)|(?:be|report)\s+(?:at|in|to)|"
    r"(?:office|on[- ]?site)\s+(?:days?|visits?))\b"
)
_OBLIGATION = re.compile(
    r"\b(?:must|(?:required|expected)\s+to|expect(?:s)?"
    r"(?:\s+(?:you|staff|employees|team members))?\s+to|"
    r"requires?\s+(?:you|staff|employees|team members)\s+to)\s+"
    r"(?:attend|join|travel|meet|gather|report|participate|(?:get|come) together|"
    r"work\s+(?:at|in|from)|be\s+(?:at|in))\b"
    r"|\b(?:mandatory|compulsory|required|expected)\s+"
    r"(?:[\w-]+\s+){0,4}(?:attendance|meetings?|sessions?|off[- ]?sites?|retreats?|"
    r"gatherings?|(?:office|on[- ]?site)\s+(?:days?|visits?))\b"
    r"|\b(?:attendance|meetings?|sessions?|off[- ]?sites?|retreats?|gatherings?|"
    r"(?:office|on[- ]?site)\s+(?:days?|visits?))\b"
    r"\s+(?:is|are|will be)\s+(?:mandatory|compulsory|required|expected)\b"
)
_NOT_OBLIGATORY = re.compile(
    r"\b(?:optional|voluntar(?:y|ily)|not\s+(?:mandatory|compulsory|required|expected)|"
    r"(?:only\s+)?if\s+you\s+(?:choose\s+to|opt\s+in|volunteer)|"
    r"(?:for\s+volunteers\s+only|for\s+only\s+volunteers)|"
    r"(?:isn't|aren't|is not|are not)\s+(?:mandatory|compulsory|required|expected)|"
    r"\bno\s+(?:mandatory|compulsory|required|expected)\s+"
    r"(?:[\w-]+\s+){0,4}(?:attendance|meetings?|sessions?|retreats?|"
    r"off[- ]?sites?|gatherings?|(?:office|on[- ]?site)\s+(?:days?|visits?))\b|"
    r"no\s+(?:(?:mandatory|required|expected)\s+)?(?:travel|attendance|obligation|"
    r"in[- ]person\s+(?:attendance|meetings?|sessions?)|(?:office|on[- ]?site)\s+visits?)|"
    r"(?:do not|don't|does not|doesn't|need not|not obliged to)\s+"
    r"(?:have to|need to|expect|require|attend|travel|join))\b"
)
_INTERVIEW = re.compile(r"\b(?:interviews?|interviewing|interview loops?|hiring process)\b")
_ONE_OFF_ONBOARDING = re.compile(
    r"\b(?:once|one[- ]time)\s+(?:as part of|during|at|for)\s+"
    r"(?:(?:the|your|initial)\s+)?onboarding\b"
)
_NON_VISIT = re.compile(r"\bmust not\s+(?:attend|travel|join|meet|work|be)\b")


# Accept only an explicit, unconditional choice for the same occurrence.
# Full-clause matching avoids waiving another obligation or conditional access.
_DIRECT_REMOTE_ALTERNATIVE = re.compile(
    r"(?:you )?must (?:attend|join) (?:the )?" + _RECURRENCE.pattern
    + r" (?:in[- ]person|on[- ]?site) (?:team )?"
    r"(?:meetings?|sessions?|gatherings?|retreats?|off[- ]?sites?)"
    r",? or (?:(?:alternatively|you (?:may|can)) )?"
    r"(?:(?:attend|join|participate) )?"
    r"(?:remotely|online|virtually|(?:by|via) video)"
)


_REFERENCED_EVENT = re.compile(
    r"\b(?:attendance at (?:these|those) (?P<noun>sessions|meetings|gatherings|retreats|offsites)"
    r"\s+(?:is|will be)\s+(?:required|mandatory|expected)"
    r"|(?:must|(?:are|will be) (?:required|expected) to)\s+attend (?:these|those) "
    r"(?P<attend>sessions|meetings|gatherings|retreats|offsites))\b"
)
_OPTIONAL_ANCILLARY = re.compile(
    r"\s+and\s+(?=(?:evening|social|after-hours)\s+(?:activities|events|dinners)\s+"
    r"(?:are|will be)\s+(?:optional|voluntary)\b)"
    r"|(?:,\s*|\s+)(?:with|including)\s+(?=optional\s+"
    r"(?:evening|social|after-hours)\s+(?:activities|events|dinners)\b)"
)


# The following two patterns require evidence in one bounded description line.
# The travel qualification is intentionally stricter than a generic travel rule.
_REQUIREMENT_HEADING = re.compile(
    r"(?:minimum\s+|essential\s+|role\s+|job\s+)?(?:requirements|qualifications)"
    r"|what (?:we(?: are|'re) looking for(?: in you)?|you(?: will|'ll) bring)"
)
_OTHER_HEADING = re.compile(
    r"benefits(?: and perks)?|perks|compensation(?: and benefits)?|what we offer|"
    r"responsibilities|what (?:you will|you'll) do|about (?:us|the company|the role)|"
    r"nice to have|preferred qualifications|bonus(?: points)?|hiring process"
)
_TRAVEL_QUALIFICATION = re.compile(
    r"\bability to travel (?:abroad|internationally|overseas)\b[^;]*?"
    r"\b(?:for|to attend|to participate in)\b"
)
_EMPLOYER_EVENTS = re.compile(
    r"\b(?:our\s+)?(?:internal(?:\s+company)?|company[- ]wide|company|internal\s+team)"
    r"\s+(?:events?|gatherings?|retreats?|off[- ]?sites?|meetings?)\b"
)
_COLLECTIVE_REQUIRED = re.compile(
    r"\brequire(?:s)?\s+all\s+(?:our\s+)?(?:colleagues|employees|staff|team members)"
    r"\s+to\s+(?:meet\s+in[- ]person|(?:attend|join|participate in)\b)"
)
_COUNTED_CADENCE = re.compile(
    r"\b[1-9][0-9]?(?:\s*-\s*[1-9][0-9]?)?\s+"
    r"(?:(?:in[- ]person\s+)?(?:internal\s+|company(?:[- ]wide)?\s+)?)?"
    r"(?:times?|events?)\s*(?:a\s+|per\s+|each\s+|every\s+|/\s*)year\b"
)
_EXTERNAL_OR_CAVEAT = re.compile(
    r"\b(?:clients?|customers?|vendors?|partners?|prospects?|sales calls?|"
    r"not (?:a condition|an obligation)|never required|free to (?:choose|decide)|"
    r"(?:can|may) (?:decline|skip)|one[- ]off|"
    r"(?:or|alternatively)\s+(?:remotely|online|virtually|(?:by|via) video))\b"
)


def _scoped_employer_events(normal: str) -> bool:
    section = ""
    for raw in normal.splitlines():
        line = raw.strip(" \t*•-")
        if not line:
            continue
        heading, colon, body = line.partition(":")
        if _REQUIREMENT_HEADING.fullmatch(heading):
            section = "requirements"
            if not colon:
                continue
            line = body
        elif _OTHER_HEADING.fullmatch(heading):
            section = "other"
            if not colon:
                continue
            line = body
        elif colon and not body.strip():
            section = ""

        for clause in _CLAUSES.split(_OPTIONAL_ANCILLARY.sub("; ", line)):
            if (
                _NOT_OBLIGATORY.search(clause) or _INTERVIEW.search(clause)
                or _ONE_OFF_ONBOARDING.search(clause) or _NON_VISIT.search(clause)
                or _EXTERNAL_OR_CAVEAT.search(clause)
                or not (_RECURRENCE.search(clause) or _COUNTED_CADENCE.search(clause))
            ):
                continue
            collective = _COLLECTIVE_REQUIRED.search(clause)
            if section != "other" and collective and (
                (
                    collective[0].endswith(("meet in person", "meet in-person"))
                    and (_RECURRENCE.match(clause[collective.end():].lstrip())
                         or _COUNTED_CADENCE.match(clause[collective.end():].lstrip()))
                )
                or (_PHYSICAL.search(clause) and _EMPLOYER_EVENTS.search(clause[collective.end():]))
            ):
                return True
            travel = _TRAVEL_QUALIFICATION.search(clause)
            if section == "requirements" and travel:
                destination = clause[travel.end():].lstrip()
                event = _EMPLOYER_EVENTS.search(destination)
                if event and (
                    _RECURRENCE.search(travel[0])
                    or _COUNTED_CADENCE.match(destination)
                    or _RECURRENCE.match(destination[event.end():].lstrip())
                ):
                    return True
    return False


def has_recurring_physical_attendance(description: str) -> bool:
    """Require explicit recurring physical attendance and a scoped obligation.

    This deliberately does not infer attendance from job location, company
    policy labels, isolated interview logistics, or collaborative work.
    """
    normal = description.casefold().translate(
        str.maketrans({"‐": "-", "‑": "-", "–": "-", "’": "'"})
    )
    # Splitting contrasting clauses prevents a voluntary activity from
    # softening a distinct, expressly obligatory attendance clause.
    divided = re.sub(
        r"\s+(?:but|whereas)\s+|,\s+(?:while|and)\s+",
        "; ",
        normal,
    )
    previous = ""
    for clause in _CLAUSES.split(_OPTIONAL_ANCILLARY.sub("; ", divided)):
        clean = re.sub(
            r"\b(?:is not|are not|isn't|aren't)\s+optional\b", "are required", clause
        )
        excluded = (
            _NOT_OBLIGATORY.search(clean)
            or _INTERVIEW.search(clean)
            or _ONE_OFF_ONBOARDING.search(clean)
            or _NON_VISIT.search(clean)
            or _DIRECT_REMOTE_ALTERNATIVE.fullmatch(clean.strip(" \t•-:"))
        )
        if not excluded:
            if (
                _PHYSICAL.search(clean)
                and _RECURRENCE.search(clean)
                and _ATTENDANCE.search(clean)
                and _OBLIGATION.search(clean)
            ):
                return True
            reference = _REFERENCED_EVENT.search(clean)
            if (
                reference
                and previous
                and _PHYSICAL.search(previous)
                and _RECURRENCE.search(previous)
                and re.search(r"\b" + (reference["noun"] or reference["attend"]) + r"\b", previous)
            ):
                return True
        previous = clean if not excluded else ""
    return _scoped_employer_events(normal)


LEVER_PUBLIC_ATTENDANCE_KEY = "lever_public_requirements_recurring_attendance_v1"
_LEVER_PUBLIC_HOSTS = {"global": "jobs.lever.co", "eu": "jobs.eu.lever.co"}
_REQUIREMENT_HEADINGS = frozenset({
    "requirements", "job requirements", "qualifications", "required qualifications",
    "minimum qualifications",
})
_NON_REQUIREMENT_CONTEXT = re.compile(
    r"\b(?:answer|respond|question|prompt|select yes|select no|clients?|customers?|interviews?)\b",
    re.IGNORECASE,
)
_PUBLIC_LIST_ITEM = re.compile(r"<li>(.*?)</li>", re.DOTALL | re.IGNORECASE)
_PUBLIC_LIST_TAGS = re.compile(r"</?(?:ul|ol|li|strong|em|b|i)>|<br\s*/?>", re.IGNORECASE)


def exact_lever_public_posting(board: str, posting: str, hosted: str, apply: str) -> bool:
    """Use only a concrete official tenant/instance/UUID job-and-apply pair."""
    instance, _, site = board.partition(":")
    host = _LEVER_PUBLIC_HOSTS.get(instance)
    if host is None or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", site):
        return False
    try:
        provider_id = UUID(posting)
    except ValueError:
        return False
    if not provider_id.int or str(provider_id) != posting.casefold():
        return False
    path = f"https://{host}/{site}/{posting}"
    return hosted == path and apply == f"{path}/apply"


def lever_public_requirements_show_attendance(sections: object) -> bool:
    """Read only bounded, documented public requirement list items, not forms."""
    if type(sections) is not list or len(sections) > 16:
        return False
    for section in sections:
        if type(section) is not dict:
            continue
        heading, content = section.get("text"), section.get("content")
        if (
            type(heading) is not str or len(heading) > 80
            or heading.strip().casefold().rstrip(":") not in _REQUIREMENT_HEADINGS
            or type(content) is not str or len(content) > 8_192
            or "<" in _PUBLIC_LIST_TAGS.sub("", content)
        ):
            continue
        for item in _PUBLIC_LIST_ITEM.findall(content):
            text = html_to_text(item)
            if (
                text and "?" not in text
                and not _NON_REQUIREMENT_CONTEXT.search(text)
                and has_recurring_physical_attendance(text)
            ):
                return True
    return False


def has_bound_lever_public_attendance(job: Job) -> bool:
    """A negative-only marker from the public Lever list collection path."""
    return (
        job.source == "lever"
        and job.raw_metadata.get(LEVER_PUBLIC_ATTENDANCE_KEY) is True
        and exact_lever_public_posting(
            job.source_board_id, job.source_job_id, str(job.canonical_url), str(job.apply_url),
        )
    )
