"""Private draft. The normal batch journal and publisher own every delivery."""
import hashlib
import json
from datetime import UTC, datetime, timedelta
from uuid import NAMESPACE_URL, uuid5

from job_scout.cypher_guard import US, fingerprint, identity
from job_scout.delivery_destinations import ClientSheetDestinationStore
from job_scout.delivery_profiles import ClientDeliveryProfileStore
from job_scout.domain.daily_batch import BatchConflict, DailyBatchRequest
from job_scout.domain.models import Job, JobMatch
from job_scout.export.batch_sheets import GoogleSheetsGateway
from job_scout.manual_yield import confirmed_count, sheet_links
from job_scout.orchestration.daily_batch import finalize_daily_batch, prepare_daily_batch
from job_scout.posting_freshness import OriginalPublicationProof
from job_scout.search_brief import load_search_brief
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.sqlite import SQLiteRepository
from job_scout.targeted import ROOT, SIX, US_BRIEF

SCOPE = "targeted-us-six-v1"


EXCLUDED_URL = f"{ROOT}/reddit/jobs/8486463"


def _approval_scope(approved):
    urls = frozenset(approved)
    if EXCLUDED_URL in urls or not 1 <= len(urls) <= 5:
        raise BatchConflict("outside five-link US scope")
    return urls


def transfer_room(free_bytes, used_bytes, worst_case_bytes):
    """A missing end-to-end bound cannot be replaced with row sizes."""
    return (all(type(i) is int and i >= 0 for i in (free_bytes, used_bytes, worst_case_bytes))
            and worst_case_bytes > 0
            and free_bytes - used_bytes - worst_case_bytes >= 1_000_000_000)


def selected(raw, digest, approved, now):
    approved = _approval_scope(approved)
    if hashlib.sha256(raw).hexdigest() != digest:
        raise BatchConflict("changed evidence")
    chosen = {}
    for item in json.loads(raw)["evidence"]:
        key = item["board"], item["posting"]
        if key not in SIX or item["url"] not in approved:
            continue
        checked = datetime.fromisoformat(item["checked"])
        posted = datetime.fromisoformat(item["posted"])
        if (item["region"] != "US" or "United States" not in item["countries"]
                or item["company"] != SIX[key] or item["decision"] != "strong_match"
                or item["url"] != f"{ROOT}/{key[0]}/jobs/{key[1]}"
                or not item["duties"] or not item["open_evidence"]
                or item["attendance"] != "no recurring attendance detected"
                or "remote" not in (item["remote"] + item["location"]).casefold()
                or not posted <= checked <= now or now - checked > timedelta(minutes=15)
                or now - posted > timedelta(hours=72) or key in chosen):
            raise BatchConflict("recheck required")
        chosen[key] = item
    if not chosen or {x["url"] for x in chosen.values()} != set(approved):
        raise BatchConflict("review scope mismatch")
    return chosen


def _register_copy(repo, client, chosen, digest):
    proofs = []
    for (board, pid), item in chosen.items():
        url = item["url"]
        checked = datetime.fromisoformat(item["checked"])
        job = Job(
            id=str(uuid5(NAMESPACE_URL, f"greenhouse:{board}:{pid}")), source="greenhouse",
            source_board_id=board, source_job_id=pid, title=item["title"], company=SIX[board, pid],
            job_url=url, canonical_url=url, location_text=item["location"], remote_status="remote",
            eligible_countries=set(item["countries"]), content_fingerprint=item["fingerprint"],
            discovered_at=checked, last_seen_at=checked, posted_at=item["posted"],
        )
        with repo.connect() as c:
            if c.execute("SELECT 1 FROM jobs WHERE id=?", (job.id,)).fetchone():
                raise BatchConflict("preserve existing inventory evidence")
        repo.upsert_job(job)
        repo.save_scoped_match(JobMatch(job_id=job.id, client_id=client,
                                        decision=item["decision"], matcher_version=item["matcher"],
                                        evaluated_at=checked), digest)
        proofs.append(OriginalPublicationProof(
            job_id=job.id, source=job.source, board=board, provider_posting_id=pid,
            canonical_url=url, content_fingerprint=job.content_fingerprint,
            authority="greenhouse_direct_first_published", evidence_ref=f"{digest}/{pid}",
            original_at=job.posted_at, verified_at=checked,
        ))
    return tuple(proofs)


def rehearse(repo, gateway, client, destination_id, raw, digest, approved, *, allowance):
    """Only a new local journal copy and in-memory Sheet model. No live switch."""
    if (type(repo) is not SQLiteRepository or repo.remote_url
            or isinstance(gateway, GoogleSheetsGateway)):
        raise BatchConflict("isolated copy required")
    approved = _approval_scope(approved)
    if not transfer_room(*allowance()):
        raise BatchConflict("missing transfer bound or insufficient free transfer")
    now = datetime.now(UTC)
    profiles = ClientDeliveryProfileStore(repo)
    profile = profiles.get(client, destination_id)
    dest = ClientSheetDestinationStore(repo).get(client, destination_id)
    if (fingerprint(dest.spreadsheet_id, dest.sheet_id) != US
            or profile.status != "active" or profile.delivery_mode != "auto"):
        raise BatchConflict("US profile unavailable")
    store = DailyBatchStore(repo)
    with repo.connect() as c:
        previous = c.execute(
            "SELECT batch_id FROM daily_batches WHERE client_id=? AND destination=? "
            "AND idempotency_key=?", (client, dest.logical_uri, SCOPE)
        ).fetchone()
        if c.execute("SELECT 1 FROM daily_batches WHERE destination=? AND status!='delivered' "
                     "AND idempotency_key!=? AND (status='prepared' OR export_after_sha256 IS NOT NULL)",
                     (dest.logical_uri, SCOPE)).fetchone():
            raise BatchConflict("pending journal")
    if previous:
        batch = store.get(previous[0])
        if batch.request.match_scope_id != digest:
            raise BatchConflict("different evidence for this delivery")
        return finalize_daily_batch(
            repository=repo, batch_id=batch.batch_id, expected_generation_id=batch.generation_id,
            sheets_gateway=gateway, reconcile_only=True, confirmed_existing_only=True,
        )
    chosen = selected(raw, digest, approved, now)
    profiles.reconcile_destination_sheet(profile, gateway=gateway)
    remaining = profiles.remaining_today(profile)
    if remaining < 1:
        raise BatchConflict("quota exhausted")
    proofs = _register_copy(repo, client, chosen, digest)
    ids = tuple(p.job_id for p in proofs)
    policy = load_search_brief(US_BRIEF).delivery_policy
    request = DailyBatchRequest(
        client_id=client, destination=dest.logical_uri, destination_id=dest.destination_id,
        destination_config_sha256=dest.config_sha256, idempotency_key=SCOPE,
        requested_quota=min(5, remaining, len(ids)), max_posting_age_hours=72,
        max_jobs_per_employer_per_batch=policy.max_jobs_per_employer_per_batch,
        employer_cooldown_days=policy.employer_cooldown_days, freshness_evaluated_at=now,
        match_scope_id=digest, evidence_scope_id=digest, evaluation_id=digest,
        candidate_job_ids=ids, original_publication_proofs=proofs,
        evidence_sha256=store.evidence_digest(client, ids, match_scope_id=digest),
    )
    batch = prepare_daily_batch(repository=repo, request=request)
    if not batch.selected_count:
        raise BatchConflict("no eligible rows")
    profiles.guard_batch_release(profile, batch.batch_id, gateway=gateway)
    if not transfer_room(*allowance()):
        raise BatchConflict("delivery and recovery reserve unavailable")
    return finalize_daily_batch(repository=repo, batch_id=batch.batch_id,
                                expected_generation_id=batch.generation_id, sheets_gateway=gateway)


def confirmed_links(result, gateway, dest, before, repo):
    if result.status != "delivered":
        return set()
    after = sheet_links(gateway, dest)
    if confirmed_count(repo, dest, {"batch_status": result.status, "batch_id": result.batch_id,
                                  "selected_count": result.selected_count}, before, after) != result.selected_count:
        raise BatchConflict("journal and readback disagree")
    rows = gateway.read_table_rows(dest.spreadsheet_id, dest.tab_name)
    marker = dest.header.index(dest.column_mapping["Batch ID"])
    link = dest.header.index(dest.column_mapping["Job Link"])
    urls = [r[link] for r in rows[1:] if len(r) > marker and r[marker] == result.batch_id]
    keys = {identity(url) for url in urls}
    if len(urls) != result.selected_count or len(keys) != len(urls) or keys.intersection(identity(v) for v in before):
        raise BatchConflict("unconfirmed sheet result")
    return set(urls)
