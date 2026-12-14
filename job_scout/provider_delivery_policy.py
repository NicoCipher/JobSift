"""Independent release controls for newly staged ATS inventory."""

import os

# Two investigated replacement routes only. The public Ashby feed supplies
# last-published time, not proof of original publication for either route.
# This does not admit, retire, or change the collector for any board.
_ORIGINAL_DATE_REVIEW_BOARDS = frozenset({
    ("ashby", "apollo"),
    ("ashby", "hightouch-inc"),
})


def board_publish_allowed(source: str, board_id: str | None) -> bool:
    key = (source.strip().casefold(), (board_id or "").strip().casefold())
    return key not in _ORIGINAL_DATE_REVIEW_BOARDS


def source_publish_allowed(source: str, request) -> bool:
    if source.strip().casefold() != "workable":
        return True
    # Only an explicitly selected registered profile can publish this canary.
    # Disabling collection also stops publication of older retained results.
    return bool(
        os.getenv("JOBSIFT_WORKABLE_CANARY_ENABLED") == "true"
        and os.getenv("JOBSIFT_WORKABLE_PUBLISH_ENABLED") == "true"
        and request.client_id == os.getenv("JOBSIFT_WORKABLE_PUBLISH_CLIENT_ID")
        and request.destination_id
        and request.destination_id == os.getenv("JOBSIFT_WORKABLE_PUBLISH_DESTINATION_ID")
        and request.destination == f"client-sheet://{request.destination_id}"
        and request.destination_config_sha256
    )
