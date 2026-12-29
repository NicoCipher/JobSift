"""Explicit, default-deny preparation/recovery of a Needs Review publication receipt.

No collector or scheduled runner calls this by default.  This explicit
entrypoint requires a distinct verified-purpose parent, a separately registered
preview destination, and an explicitly approved missing-proof policy.  It never
creates inventory, JobMatch, group, export, or destination-observation records.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from uuid import NAMESPACE_URL, uuid5

from job_scout.deferred_review_store import PRIVATE_REVIEW_ERRORS, DeferredReviewStore
from job_scout.delivery_destinations import ClientSheetDestinationStore, logical_destination
from job_scout.delivery_profiles import delivery_profile_control_id
from job_scout.domain.daily_batch import BatchConflict, RetryableDestinationConflict
from job_scout.domain.review_preview import (
    REVIEW_CLIENTS,
    REVIEW_PROVIDERS,
    REVIEW_PURPOSE,
    ReviewPreviewRequest,
    ReviewPreviewResult,
    ReviewPreviewRow,
    receipt_generation,
    review_key,
)
from job_scout.export.batch_sheets import ClientSheetPublisher, SheetsGateway
from job_scout.normalization.core import canonicalize_url
from job_scout.provider_delivery_policy import known_duplicate_or_stale_posting
from job_scout.storage.daily_batches import DailyBatchStore, canonical, digest

_ALLOWED_MISSING_PROOF = frozenset({"original_publication", "application_acceptance"})


@dataclass(frozen=True)
class ReviewPreviewAuthorization:
    client_id: str
    verified_destination_id: str
    verified_config_sha256: str
    preview_destination_id: str
    preview_config_sha256: str
    # Explicit provider + exact missing-proof combination. Empty is a hold.
    allowlist: tuple[tuple[str, tuple[str, ...]], ...] = ()
    # Explicit file-scope proof; legacy managed policy fingerprint is unchanged.
    static_file_sha256: str | None = None

    def __post_init__(self):
        if (
            self.client_id not in REVIEW_CLIENTS
            or self.verified_destination_id == self.preview_destination_id
            or any(provider not in REVIEW_PROVIDERS or not missing
                   or not set(missing) <= _ALLOWED_MISSING_PROOF
                   or tuple(sorted(set(missing))) != missing
                   for provider, missing in self.allowlist)
            or tuple(sorted(set(self.allowlist))) != self.allowlist
            or (self.static_file_sha256 is not None and (
                not isinstance(self.static_file_sha256, str)
                or not re.fullmatch(r"[0-9a-f]{64}", self.static_file_sha256)))
        ):
            raise ValueError("invalid Review preview authorization")

    @property
    def fingerprint(self) -> str:
        if self.static_file_sha256 is not None:
            return digest(["review-preview-policy-v2", self.static_file_sha256, self.allowlist,
                           self.client_id, self.verified_destination_id, self.verified_config_sha256,
                           self.preview_destination_id, self.preview_config_sha256])
        return digest(["review-preview-policy-v1", self.allowlist])

    def permits(self, evidence) -> bool:
        return (
            evidence.provider, tuple(sorted(evidence.missing_proof))
        ) in self.allowlist


def _schema(c):
    columns = {row["name"] for row in c.execute("PRAGMA table_info(daily_batches)")}
    if not {"purpose", "preview_key"} <= columns:
        raise BatchConflict("Review preview receipt schema is not installed")


def _destination(c, client_id, destination_id):
    row = c.execute(
        "SELECT * FROM client_sheet_destinations WHERE client_id=? AND destination_id=?",
        (client_id, destination_id),
    ).fetchone()
    if row is None:
        raise RetryableDestinationConflict("Review destination not registered")
    return ClientSheetDestinationStore._from_row(row)


@dataclass(frozen=True)
class _PreviewGate:
    repository: object
    private: DeferredReviewStore = field(repr=False)
    authorization: ReviewPreviewAuthorization
    reconcile_only: bool = False
    _snapshot_authenticated: bool = field(default=False, init=False, repr=False, compare=False)
    _paused_at_binding: bool = field(default=False, init=False, repr=False, compare=False)

    def __post_init__(self):
        if (
            not self.authorization.allowlist
            or self.authorization.static_file_sha256 != getattr(
                getattr(self.private, "static_binding", None), "digest", None
            )
            or self.private.repository is not self.repository
            or self.private.profile_id != delivery_profile_control_id(
                self.authorization.client_id, self.authorization.verified_destination_id
            )
        ):
            raise RetryableDestinationConflict("Review preview is not explicitly authorized")

    def _bound_destinations(self, c):
        a = self.authorization
        try:
            registered = self.private._registered_config(
                c, a.client_id, allow_paused_recovery=self.reconcile_only,
            )
        except PRIVATE_REVIEW_ERRORS:
            raise RetryableDestinationConflict("Review profile is not active and registered") from None
        if registered.destination_id != a.verified_destination_id:
            raise RetryableDestinationConflict("Review profile destination changed")
        verified = _destination(c, a.client_id, a.verified_destination_id)
        preview = _destination(c, a.client_id, a.preview_destination_id)
        if (
            verified.purpose != "verified"
            or preview.purpose != REVIEW_PURPOSE
            or preview.preview_of_destination_id != verified.destination_id
            or verified.status != "ready" or preview.status != "ready"
            or verified.config_sha256 != a.verified_config_sha256
            or preview.config_sha256 != a.preview_config_sha256
            or verified.spreadsheet_id != preview.spreadsheet_id
            or verified.sheet_id == preview.sheet_id
        ):
            raise RetryableDestinationConflict("Review preview destination binding changed")
        return verified, preview

    def check_binding(self, c, result: ReviewPreviewResult, *, _before_authentication: bool = False):
        a = self.authorization
        r = result.request
        if (
            r.client_id != a.client_id
            or r.destination_id != a.preview_destination_id
            or r.destination != logical_destination(a.preview_destination_id)
            or r.destination_config_sha256 != a.preview_config_sha256
            or r.verified_destination_id != a.verified_destination_id
            or r.verified_config_sha256 != a.verified_config_sha256
            or r.policy_sha256 != a.fingerprint
        ):
            raise RetryableDestinationConflict("Review preview receipt scope changed")
        self._bound_destinations(c)
        if self.reconcile_only:
            # Only an exact immutable prior journal can use the paused-profile
            # registration exception. This route cannot prepare or append.
            journal = c.execute(
                "SELECT b.export_before_sha256,b.export_after_sha256,b.delivered_at,p.status "
                "FROM daily_batches b JOIN client_delivery_profiles p ON p.client_id=b.client_id "
                "AND p.destination_id=? WHERE b.batch_id=? AND b.generation_id=? "
                "AND b.purpose='needs_review' AND b.client_id=? AND b.destination=?",
                (a.verified_destination_id, result.batch_id, result.generation_id,
                 a.client_id, r.destination),
            ).fetchone()
            if (journal is None or (journal["delivered_at"] is not None and result.status != "delivered")
                    or journal["export_before_sha256"] == journal["export_after_sha256"]
                    or not all(isinstance(journal[name], str) and re.fullmatch(r"[0-9a-f]{64}", journal[name])
                               for name in ("export_before_sha256", "export_after_sha256"))):
                raise RetryableDestinationConflict("exact Review append journal not proved")
            paused = journal["status"] == "paused"
            if paused and not _before_authentication and not self._snapshot_authenticated:
                # A profile may pause between entry authentication and either
                # writer lock. A missing snapshot permitted while active never
                # proves authority to inspect a paused owner's worksheet.
                raise RetryableDestinationConflict("paused Review recovery key not authenticated")
            object.__setattr__(self, "_paused_at_binding", paused)
            return journal
        return None

    def authenticate_recovery(self, c, result: ReviewPreviewResult):
        """Authenticate the key at entry, without reading payloads under every lock."""
        if not self.reconcile_only:
            raise RetryableDestinationConflict("Review recovery mode required")
        object.__setattr__(self, "_snapshot_authenticated", False)
        journal = self.check_binding(c, result, _before_authentication=True)
        # Authenticate the protected snapshot before allowing a read of
        # the recorded worksheet. Do not expose or re-use its evidence.
        try:
            snapshot = self.private._read_row(c)
            if snapshot is None:
                if journal["status"] == "paused":
                    raise ValueError("paused recovery key cannot be authenticated")
            else:
                stored_client, _brief, _items, _holds = self.private._open(snapshot["sealed"])
                if stored_client != self.authorization.client_id:
                    raise ValueError("private scope mismatch")
                object.__setattr__(self, "_snapshot_authenticated", True)
        except PRIVATE_REVIEW_ERRORS:
            raise RetryableDestinationConflict("Review recovery scope unavailable") from None

    def _find_evidence(self, c, key):
        a = self.authorization
        try:
            items = self.private._read_locked(c, as_of=datetime.now(UTC))
        except PRIVATE_REVIEW_ERRORS:
            raise RetryableDestinationConflict("Private Review evidence unavailable") from None
        expected_region = "us" if a.client_id == "nicocipher" else "eu"
        matches = [
            e for e in items
            if e.client_id == a.client_id and e.region == expected_region
            and review_key(e.provider, e.board, str(e.provider_posting_id)) == key
            and a.permits(e)
        ]
        if len(matches) != 1:
            raise RetryableDestinationConflict("Review preview evidence not currently eligible")
        return matches[0]

    def _reject_known(self, c, evidence):
        provider, board, posting = evidence.provider, evidence.board, str(evidence.provider_posting_id)
        url = canonicalize_url(evidence.canonical_url)
        # An authoritative record replaces the uncertain lane, even if it is
        # currently closed, stale, or unmatched. Never revive it as a preview.
        hit = c.execute(
            "SELECT 1 FROM jobs WHERE canonical_url=? OR "
            "(source=? AND source_board_id=? AND source_job_id=?) LIMIT 1",
            (url, provider, board, posting),
        ).fetchone()
        if hit or known_duplicate_or_stale_posting(provider, board, posting):
            raise RetryableDestinationConflict("Review posting already known to inventory or held")
        # Review-eligible identities are retained here only for prior
        # authoritative stale deletion or confirmed delivery. Use the exact
        # indexed provider/board/posting tuple; do not scan or infer aliases.
        if c.execute(
            "SELECT 1 FROM job_identity_ledger WHERE source=? AND source_board_id=? "
            "AND source_job_id=? LIMIT 1", (provider, board, posting),
        ).fetchone():
            raise RetryableDestinationConflict("Review posting already known to retained inventory")
        for table in ("historical_job_links", "destination_observed_links"):
            hit = c.execute(
                f"SELECT 1 FROM {table} WHERE client_id IN (?,?) AND "
                "(normalized_url=? OR (source=? AND source_board_id=? AND source_job_id=?)) "
                "LIMIT 1",
                (*sorted(REVIEW_CLIENTS), url, provider, board, posting),
            ).fetchone()
            if hit:
                raise RetryableDestinationConflict("Review posting already surfaced")

    @staticmethod
    def _row(evidence):
        return ReviewPreviewRow(
            canonical_url=evidence.canonical_url, title=evidence.title, employer=evidence.employer,
        )

    def verify(self, c, result: ReviewPreviewResult):
        # Called under the common writer lock, including immediately before
        # append. Reconcile-only after-images do not require still-live evidence.
        if self.reconcile_only:
            raise RetryableDestinationConflict("Review reconciliation cannot append")
        self.check_binding(c, result)
        evidence = self._find_evidence(c, result.request.preview_key)
        self._reject_known(c, evidence)
        if self._row(evidence) != result.request.row:
            raise RetryableDestinationConflict("Review preview public evidence changed")


def prepare_review_preview(
    *, repository, private: DeferredReviewStore, authorization: ReviewPreviewAuthorization,
    provider: str, board: str, posting_id: str,
) -> ReviewPreviewResult:
    """Freeze one current uncertain candidate without creating a Job or JobMatch."""
    gate = _PreviewGate(repository, private, authorization)
    key = review_key(provider, board, posting_id)
    a = authorization
    with repository.connect() as c:
        c.execute("BEGIN IMMEDIATE")
        _schema(c)
        _verified, preview = gate._bound_destinations(c)
        existing = c.execute(
            "SELECT batch_id,client_id,destination FROM daily_batches WHERE preview_key=?", (key,),
        ).fetchone()
        if existing is not None:
            if existing["client_id"] != a.client_id or existing["destination"] != preview.logical_uri:
                raise RetryableDestinationConflict("Review posting already reserved in another region")
            result = DailyBatchStore._load(c, existing["batch_id"], preview=True)
            gate.check_binding(c, result)
            return result

        evidence = gate._find_evidence(c, key)
        gate._reject_known(c, evidence)
        idem = "review-preview-v1:" + digest(key)
        request = ReviewPreviewRequest(
            client_id=a.client_id, destination=preview.logical_uri,
            destination_id=preview.destination_id,
            destination_config_sha256=a.preview_config_sha256,
            verified_destination_id=a.verified_destination_id,
            verified_config_sha256=a.verified_config_sha256, policy_sha256=a.fingerprint,
            preview_key=key, idempotency_key=idem, row=gate._row(evidence),
        )
        batch_id = str(uuid5(NAMESPACE_URL, canonical([REVIEW_PURPOSE, key])))
        c.execute(
            "INSERT INTO daily_batches (batch_id,generation_id,client_id,destination,idempotency_key,"
            "requested_quota,selected_count,shortfall,status,assembled_at,request_json,counts_json,"
            "dedupe_version,purpose,preview_key) VALUES (?,?,?,?,?,1,1,0,'prepared',?,?,?,"
            "'review-preview-v1','needs_review',?)",
            (batch_id, receipt_generation(request), a.client_id, preview.logical_uri, idem,
             datetime.now(UTC).isoformat(), canonical(request.model_dump(mode="json")),
             canonical({"preview_rows": 1}), key),
        )
        return DailyBatchStore._load(c, batch_id, preview=True)


def finalize_review_preview(
    *, repository, private: DeferredReviewStore, authorization: ReviewPreviewAuthorization,
    batch_id: str, expected_generation_id: str, sheets_gateway: SheetsGateway,
    reconcile_only: bool = False,
) -> ReviewPreviewResult:
    """Use the same frozen-row publisher and durable journal as verified delivery."""
    gate = _PreviewGate(repository, private, authorization, reconcile_only=reconcile_only)
    store = DailyBatchStore(repository, initialize=False)
    result = store.get(batch_id, preview=True)
    DailyBatchStore._require_generation(result, expected_generation_id)
    with repository.connect() as c:
        if reconcile_only:
            gate.authenticate_recovery(c, result)
        else:
            gate.check_binding(c, result)
        _verified, preview = gate._bound_destinations(c)
    publisher = ClientSheetPublisher(result, sheets_gateway, preview)

    def inspect():
        try:
            return publisher.inspect()
        except (OSError, ValueError):
            if reconcile_only and gate._paused_at_binding:
                # A read error is not a new append failure. Preserve the
                # exact journal and receipt status on paused reconciliation.
                raise RetryableDestinationConflict("paused Review append not confirmed") from None
            raise

    return store.finalize(
        batch_id, publisher.plan, inspect, publisher.publish,
        expected_generation_id=expected_generation_id, reconcile_only=reconcile_only,
        publish_checked=publisher.publish, preview_gate=gate,
    )
