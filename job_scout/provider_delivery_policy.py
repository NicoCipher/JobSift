"""Independent release controls for newly staged ATS inventory."""

import os


def source_publish_allowed(source: str, request) -> bool:
    name = source.strip().casefold()
    if name == "breezy":
        return False  # Observation candidate; no configured publish scope.
    if name != "workable":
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
