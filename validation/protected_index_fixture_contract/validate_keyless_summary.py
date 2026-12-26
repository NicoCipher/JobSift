"""Emit only fixed aggregate fields from one authorized child; reject inconsistent stages."""
import json
import sys

FIELDS = {"source", "status", "raw_count_known", "raw_records", "reserved_records",
          "index_requests", "detail_requests", "form_requests", "strong_detail_matches",
          "visible_exact_forms", "accepted_body_bytes", "delivery_authorized"}
STATUSES = {"brief_held", "index_held", "record_overrun", "employer_held", "form_held",
            "execution_held", "complete"}


def validate(source, rc, value):
    if (source not in {"yubhub", "pegel"} or type(value) is not dict or set(value) != FIELDS
            or value["source"] != source or value["status"] not in STATUSES
            or value["delivery_authorized"] is not False or type(value["raw_count_known"]) is not bool):
        raise ValueError("held")
    keys = FIELDS - {"source", "status", "delivery_authorized", "raw_count_known"}
    if any(type(value[k]) is not int or value[k] < 0 for k in keys):
        raise ValueError("held")
    index, detail, form = (value[k] for k in ("index_requests", "detail_requests", "form_requests"))
    strong, visible = (value[k] for k in ("strong_detail_matches", "visible_exact_forms"))
    raw, reserve, known = value["raw_records"], value["reserved_records"], value["raw_count_known"]
    cap = 10 if source == "yubhub" else 12
    status = value["status"]
    if (index > 1 or detail > 4 or form > 2 or strong > detail or visible > min(form, strong)
            or reserve not in {0, cap} or index and reserve != cap or (not known and raw)
            or value["accepted_body_bytes"] > 8_000_000
            or (status == "complete") != (rc == 0) or rc not in {0, 3}):
        raise ValueError("held")
    if (detail or form or strong or visible) and (index != 1 or not known or raw > cap or detail > raw or form > detail):
        raise ValueError("held")
    if status in {"index_held", "brief_held", "record_overrun"} and (detail or form or strong or visible):
        raise ValueError("held")
    if status == "brief_held" and (index or reserve or raw or value["accepted_body_bytes"]):
        raise ValueError("held")
    if status in {"complete", "employer_held", "form_held"} and (index != 1 or not known or raw > cap):
        raise ValueError("held")
    if status == "record_overrun" and (not known or raw <= cap or index != 1):
        raise ValueError("held")
    if status == "employer_held" and (form or visible):
        raise ValueError("held")
    return value


if __name__ == "__main__":
    source, rc = sys.argv[1:]
    raw = sys.stdin.buffer.read(4097)
    if len(raw) > 4096:
        raise ValueError("held")
    print(json.dumps(validate(source, int(rc), json.loads(raw)), sort_keys=True))
