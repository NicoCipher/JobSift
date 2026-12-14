"""High-precision attendance evidence for opted-in, remote-only briefs."""

import re

_CLAUSES = re.compile(r"[\n;!?]+|(?<!\w\.\w)\.(?=\s|$)")
_PHYSICAL = re.compile(
    r"\b(?:in[- ]person|on[- ]?site|(?:in|at|to|from) "
    r"(?:(?:(?:the|an?|our) )?|(?:our|the company\x27s) "
    r"(?:(?!(?:home|remote|virtual)\b)[\w-]+ ){1,3})office(?!\s+hours\b))\b"
)
_RECURRENCE = re.compile(
    r"\b(?:daily|weekly|monthly|quarterly|annually|yearly|"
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
    return False
