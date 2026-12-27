"""Internal PostgreSQL projection of precisely the matcher's metadata input.

Batch selection/receipts still read the full original stored job. Do not reuse
this matching-only projection for publication, verification or export proof.
"""

from job_scout.matching.attendance import LEVER_PUBLIC_ATTENDANCE_KEY


def postgres_match_payload(payload: str, *, omit_stale_text: bool = False) -> str:
    """Project known fields from a validated JSONB object, preserving exact marker.

    Callers must keep the original payload when JSONB or omitted-field types
    cannot be validated. Only fixed internal SQL aliases are accepted.
    """
    if payload not in ("payload", "decoded.payload"):
        raise ValueError("unexpected matcher payload SQL alias")
    fields = "'description_html','description_text','raw_metadata'" if omit_stale_text else "'description_html','raw_metadata'"
    base = f"({payload} - ARRAY[{fields}])"
    key = LEVER_PUBLIC_ATTENDANCE_KEY
    # The matcher tests identity against the actual Python bool True, not a
    # truthy string or numerical value. Provider and URL binding are still
    # checked by the authoritative Python matcher after this projection.
    return f"""CASE
        WHEN {payload}->>'source' IN ('lever','smartrecruiters')
          AND {payload}->'raw_metadata'->'scoped_compact_core_v1' IS NOT NULL
        THEN {base} || jsonb_build_object('raw_metadata', jsonb_build_object('scoped_compact_core_v1', true))
        WHEN {payload}->>'source' = 'lever'
          AND {payload}->'raw_metadata'->'{key}' = 'true'::jsonb
        THEN {base} || jsonb_build_object('raw_metadata', jsonb_build_object('{key}', true))
        ELSE {base}
        END"""
