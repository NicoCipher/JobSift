"""Allow only fixed aggregate schema fields into the temporary public CI summary."""
import json
import sys
from pathlib import Path

from validation.protected_index_fixture_contract.branch_schema_reader import (
    _FIELDS,
    _PEGEL_FIELDS,
    _SAFE_REASONS,
    _unique,
    schema_plan,
)

_REQUIRED = frozenset({
    "source","mode","status","index_requests","record_cap","raw_records",
    "raw_count_confirmed","employer_requests","partial_shape_counts",
    "delivery_authorized","shared_production_quota_proven",
})
_STATUSES = frozenset({
    "partial_schema_observed","empty_schema_observation","record_overrun","rate_limited",
    "index_response_held","response_identity_held","index_contract_held","attempt_identity_held",
    "transport_cleanup_held","authority_held","transport_setup_held",
})


def validate_summary(operation, raw, child_rc):
    plan=schema_plan(operation)
    if type(raw) is not bytes or not 1<=len(raw)<=32768 or type(child_rc) is not int:
        raise ValueError("schema summary held")
    report=json.loads(raw,object_pairs_hook=_unique)
    if (type(report) is not dict or not _REQUIRED <= set(report) <= _REQUIRED|{"held_reason","http_status"}
            or report["source"]!=operation.removesuffix("_schema")
            or type(report["mode"]) is not str or report["mode"] not in {"direct_shape_only","held"}
            or type(report["status"]) is not str or report["status"] not in _STATUSES
            or type(report["index_requests"]) is not int or not 0<=report["index_requests"]<=1
            or type(report["record_cap"]) is not int or report["record_cap"]!=plan.records
            or type(report["raw_records"]) is not int or not 0<=report["raw_records"]<=2_000_000
            or type(report["raw_count_confirmed"]) is not bool
            or type(report["employer_requests"]) is not int or report["employer_requests"]!=0
            or report["delivery_authorized"] is not False
            or report["shared_production_quota_proven"] is not False):
        raise ValueError("schema summary held")
    if "held_reason" in report and (type(report["held_reason"]) is not str or report["held_reason"] not in _SAFE_REASONS):
        raise ValueError("schema summary held")
    if "http_status" in report and (type(report["http_status"]) is not int or not 100<=report["http_status"]<=599):
        raise ValueError("schema summary held")
    fields=_FIELDS if operation=="yubhub_schema" else _PEGEL_FIELDS
    kinds=("missing","null","string","integer","other")
    allowed={"object","non_object"} | {f"{f}_{kind}" for f in fields for kind in kinds}
    shape=report["partial_shape_counts"]
    if type(shape) is not dict or any(k not in allowed or type(v) is not int or not 0<=v<=plan.records
                                      for k,v in shape.items()):
        raise ValueError("schema summary held")
    status,attempts,rows,known=(
        report["status"],report["index_requests"],report["raw_records"],report["raw_count_confirmed"],
    )
    # No positive observation can be emitted from an unsuccessful child,
    # a zero-attempt status, an unknown count, or contradictory shape totals.
    success=status in {"partial_schema_observed","empty_schema_observation"}
    if success:
        if (child_rc!=0 or report["mode"]!="direct_shape_only" or attempts!=1 or known is not True
                or not 0<=rows<=plan.records or (status=="partial_schema_observed")!=(rows>0)
                or "held_reason" in report or "http_status" in report):
            raise ValueError("schema summary held")
    elif child_rc!=(2 if status=="authority_held" else 3):
        raise ValueError("schema summary held")
    if status=="authority_held":
        if report["mode"]!="held" or attempts or rows or known is not True or shape:
            raise ValueError("schema summary held")
    elif report["mode"]!="direct_shape_only":
        raise ValueError("schema summary held")
    if not attempts and (rows or not known or shape):
        raise ValueError("schema summary held")
    if not known and (rows or shape):
        raise ValueError("schema summary held")
    if status=="record_overrun":
        if attempts!=1 or known is not True or rows<=plan.records or shape:
            raise ValueError("schema summary held")
    elif rows>plan.records:
        raise ValueError("schema summary held")
    if status=="transport_setup_held" and attempts!=0:
        raise ValueError("schema summary held")
    if status in {"rate_limited","response_identity_held"} and (attempts!=1 or known or rows or shape):
        raise ValueError("schema summary held")
    # A cleanup failure may retain an already-observed bounded aggregate,
    # but it remains a failed result. No other held path contains shape.
    if ((success or shape) and (not success and status!="transport_cleanup_held" or attempts!=1 or not known
            or shape.get("object",0)+shape.get("non_object",0)!=rows
            or any(sum(shape.get(f"{f}_{kind}",0) for kind in kinds)!=shape.get("object",0)
                   for f in fields))):
        raise ValueError("schema summary held")
    return report


def main():
    try:
        if len(sys.argv)!=4:
            return 3
        path=Path(sys.argv[2])
        with path.open("rb") as handle:
            report=validate_summary(sys.argv[1],handle.read(32769),int(sys.argv[3]))
        print("### Isolated keyless schema observation")
        # The exact field names/types/enums above have been checked. No raw
        # provider result, arbitrary record key, URL, title or private ID.
        print("```json")
        print(json.dumps(report,sort_keys=True))
        print("```")
        return 0
    except Exception:  # noqa: BLE001 - no raw report/exception output.
        print("Schema summary unavailable; attempt outcome unknown. No retry.")
        return 3


if __name__=="__main__":
    raise SystemExit(main())
