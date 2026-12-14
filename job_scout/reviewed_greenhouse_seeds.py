"""Fixed public provenance for the explicitly reviewed Greenhouse seed batch."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

REVIEWED_GREENHOUSE_CHECKED_AT = datetime(2026, 12, 14, 17, tzinfo=UTC)
REVIEWED_GREENHOUSE_MAX_AGE = timedelta(hours=48)
REVIEWED_GREENHOUSE_DISCOVERY_SOURCE = "reviewed-greenhouse-v1"
REVIEWED_GREENHOUSE_BATCH = "reviewed-greenhouse-2026-12-14-52119d874df1"


def review_is_current(now: datetime) -> bool:
    return (
        now.utcoffset() is not None
        and REVIEWED_GREENHOUSE_CHECKED_AT <= now
        < REVIEWED_GREENHOUSE_CHECKED_AT + REVIEWED_GREENHOUSE_MAX_AGE
    )


@dataclass(frozen=True)
class ReviewedGreenhouseSeed:
    board: str
    employer_careers_url: str
    witness_posting_id: int

    @property
    def identity(self) -> str:
        return f"greenhouse:{self.board}"

    @property
    def posting_url(self) -> str:
        host = "https://job-boards.greenhouse.io"
        return f"{host}/{self.board}/jobs/{self.witness_posting_id}"


REVIEWED_GREENHOUSE_SEEDS = (
    ReviewedGreenhouseSeed("turnkeycareers", "https://www.turnkey.com/careers", 4465190009),
    ReviewedGreenhouseSeed("keebo", "https://keebo.ai/careers/", 5470466008),
    ReviewedGreenhouseSeed("caylent", "https://caylent.com/careers", 5973732004),
    ReviewedGreenhouseSeed("coalition", "https://www.coalitioninc.com/careers", 4762239005),
    ReviewedGreenhouseSeed("datagrail", "https://www.datagrail.io/careers/", 8220120003),
)
