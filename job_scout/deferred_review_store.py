"""Bounded private discovery evidence in the existing cursor table; never a batch."""

from __future__ import annotations

import base64
import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import PurePosixPath
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from job_scout.breezy_identity import valid_breezy_identity
from job_scout.collectors.workable import _CODE as _WORKABLE_CODE
from job_scout.delivery_destinations import ClientSheetDestinationStore
from job_scout.delivery_profiles import delivery_profile_control_id
from job_scout.gem_identity import _GEM_BOARD, _GEM_POST
from job_scout.operator_clients import OperatorClientStore, provisioning_payload_sha256
from job_scout.operator_transport import seal_evidence
from job_scout.personio_identity import valid_personio_identity
from job_scout.pinpoint_identity import exact_pinpoint_coordinates, pinpoint_url
from job_scout.review_evidence import (
    BreezyReviewEvidence,
    GemReviewEvidence,
    PersonioReviewEvidence,
    PinpointReviewEvidence,
    ReviewEvidence,
    TeamtailorReviewEvidence,
    WorkableReviewEvidence,
    _stable_brief_fingerprint,
)
from job_scout.storage.source_discovery import _begin_write
from job_scout.teamtailor_identity import valid_teamtailor_identity

_NS = "private-deferred-review-v1"
_MAX_CHARS = 65536
_MAX_ITEMS = 40
_MAX_TOMBSTONES = 120
_PROFILE = re.compile(r"[0-9a-f]{16}")
_EVIDENCE_TYPES = {
    "ashby": ReviewEvidence, "workable": WorkableReviewEvidence, "gem": GemReviewEvidence,
    "pinpoint": PinpointReviewEvidence, "teamtailor": TeamtailorReviewEvidence,
    "breezy": BreezyReviewEvidence, "personio": PersonioReviewEvidence,
}


# PostgreSQL statements can fail before its repository wrapper translates
# exceptions. Keep psycopg optional for local SQLite installations.
_PRIVATE_ERRORS = (InvalidTag, sqlite3.Error, ValueError, TypeError, KeyError, OSError)
try:
    from psycopg import Error as PostgresError
except ImportError:
    PRIVATE_REVIEW_ERRORS = _PRIVATE_ERRORS
else:
    PRIVATE_REVIEW_ERRORS = (*_PRIVATE_ERRORS, PostgresError)


class PrivateReviewUnavailable(ValueError):
    """A safe, content-free diagnostic from explicitly scoped preflight."""

    def __init__(self):
        super().__init__("Private Review registration or discovery brief could not be verified.")


def _decode(s: str) -> bytes:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", s):
        raise ValueError("invalid private snapshot")
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


@dataclass(frozen=True)
class StaticReviewRegistration:
    destination_id: str
    sourcing_plan_id: str
    brief_revision: str
    brief_sha256: str
    brief: object


class DeferredReviewStore:
    """Explicit caller only. No env discovery, default handler, or schema installation."""

    def __init__(self, repository, *, profile_id: str, key: bytes, static_binding=None):
        if not _PROFILE.fullmatch(profile_id) or len(key) != 32:
            raise ValueError("invalid private discovery Review configuration")
        if static_binding is not None:
            from job_scout.strict_generation_scope import Binding
            from job_scout.strict_release_guard import (
                active_binding,
                static_automatic_target_matches,
            )

            if (type(static_binding) is not Binding or not static_automatic_target_matches(static_binding)
                    or active_binding() != static_binding
                    or profile_id != delivery_profile_control_id(static_binding.client_id,
                                                                 static_binding.destination_id)):
                raise ValueError("invalid static Review scope")
        self.repository = repository
        self.profile_id = profile_id
        self._key = key
        self.static_binding = static_binding

    def _context(self) -> str:
        context = f"{_NS}:{self.profile_id}"
        if self.static_binding is not None:
            # An existing managed snapshot is not implicitly re-authorized
            # for a file profile. Preserve its original bytes on mismatch.
            return f"{context}:file:{self.static_binding.digest}"
        return context

    def _read_row(self, c):
        return c.execute(
            "SELECT CASE WHEN length(crawl_id)<=? THEN crawl_id ELSE NULL END AS sealed,updated_at "
            "FROM source_discovery_cursors WHERE discovery_source=? AND query_id=?",
            (_MAX_CHARS, _NS, self.profile_id),
        ).fetchone()

    def _open(self, raw: str | None):
        if not raw:
            raise ValueError("private snapshot missing or oversized")
        version, nonce, ciphertext, tag = raw.split(".")
        if version != "v1":
            raise ValueError("invalid private snapshot version")
        # Use the same format and library as the existing owner Review transport.
        encoded = AESGCM(self._key).decrypt(
            _decode(nonce), _decode(ciphertext) + _decode(tag), self._context().encode("ascii"),
        )
        payload = json.loads(encoded)
        if (
            not isinstance(payload, dict) or set(payload) != {"client_id", "brief", "rows", "withdrawn"}
            or not isinstance(payload["rows"], list) or len(payload["rows"]) > _MAX_ITEMS
            or not all(isinstance(item, dict) for item in payload["rows"])
            or not isinstance(payload["withdrawn"], list) or len(payload["withdrawn"]) > _MAX_TOMBSTONES
            or not all(isinstance(hold, list) and len(hold) == 3 and all(isinstance(value, str) for value in hold)
                       for hold in payload["withdrawn"])
        ):
            raise ValueError("invalid private snapshot shape")
        return (
            payload["client_id"], payload["brief"],
            [
                _EVIDENCE_TYPES[item.get("provider", "ashby")].model_validate(item)
                for item in payload["rows"]
            ],
            {
                (board, self._valid_hold_token(board, token)): datetime.fromisoformat(when)
                for board, token, when in payload["withdrawn"]
            },
        )

    def _registered_config(self, c, client_id: str, *, allow_paused_recovery: bool = False):
        """Exact, bounded read: default briefs and ambiguous profiles cannot grant access."""
        if not isinstance(client_id, str) or not 1 <= len(client_id) <= 128:
            raise ValueError("invalid Review client")
        managed = c.execute(
            "SELECT * FROM operator_clients WHERE client_id=?", (client_id,),
        ).fetchone()
        if self.static_binding is not None:
            from job_scout.domain.models import SearchBrief
            from job_scout.sourcing_plan import SourcingPlan
            from job_scout.strict_generation_scope import _validate_policy
            from job_scout.strict_release_guard import (
                active_binding,
                binding_files,
                static_automatic_target_matches,
            )

            binding = self.static_binding
            if managed is not None or client_id != binding.client_id or active_binding() != binding:
                raise ValueError("static Review profile changed")
            if c.execute("SELECT 1 FROM operator_clients WHERE sourcing_plan_id=?",
                         (binding.plan_id,)).fetchone() is not None:
                raise ValueError("static Review plan is managed")
            files = binding_files(binding)
            if files is None or sha256(files.brief_json).hexdigest() != binding.digest:
                raise ValueError("static Review brief changed")
            plan = SourcingPlan.model_validate_json(files.plan_json)
            brief = SearchBrief.model_validate_json(files.brief_json)
            profile = c.execute(
                "SELECT sourcing_plan_id,status,delivery_mode FROM client_delivery_profiles "
                "WHERE client_id=? AND destination_id=?",
                (client_id, binding.destination_id),
            ).fetchone()
            destination = c.execute(
                "SELECT * FROM client_sheet_destinations WHERE client_id=? AND destination_id=? AND status='ready'",
                (client_id, binding.destination_id),
            ).fetchone()
            if (
                plan.plan_id != binding.plan_id or plan.search_brief != files.brief_path_as_declared
                or PurePosixPath(plan.search_brief).stem != binding.revision
                or not _validate_policy(brief, client_id) or profile is None or destination is None
                or profile["sourcing_plan_id"] != binding.plan_id or profile["delivery_mode"] != "auto"
                or profile["status"] not in ({"active", "paused"} if allow_paused_recovery else {"active"})
                or ClientSheetDestinationStore._from_row(destination).purpose != "verified"
                or not static_automatic_target_matches(binding, ClientSheetDestinationStore._from_row(destination))
                or self.profile_id != delivery_profile_control_id(client_id, binding.destination_id)
            ):
                raise ValueError("static Review profile is not authorized")
            return StaticReviewRegistration(binding.destination_id, binding.plan_id,
                                            binding.revision, binding.digest, brief)
        if managed is None:
            raise ValueError("unregistered Review client")
        config = OperatorClientStore._from_row(managed)
        profile = c.execute(
            "SELECT sourcing_plan_id,status FROM client_delivery_profiles "
            "WHERE client_id=? AND destination_id=?",
            (client_id, config.destination_id),
        ).fetchone()
        dest = c.execute(
            "SELECT * FROM client_sheet_destinations WHERE client_id=? AND destination_id=? AND status='ready'",
            (client_id, config.destination_id),
        ).fetchone()
        if (
            dest is None or profile is None
            or profile["status"] not in ({"active", "paused"} if allow_paused_recovery else {"active"})
            or profile["sourcing_plan_id"] != config.sourcing_plan_id or config.brief.client_id != client_id
            or config.brief_revision < 1 or self.profile_id != delivery_profile_control_id(client_id, config.destination_id)
            or provisioning_payload_sha256(json.loads(managed["search_brief_json"])) != config.brief_sha256
        ):
            raise ValueError("Review profile does not authorize this brief")
        if ClientSheetDestinationStore._from_row(dest).purpose != "verified":
            raise ValueError("Review scope requires a verified parent destination")
        return config

    def _registered_brief(self, c, client_id: str) -> str:
        return _stable_brief_fingerprint(self._registered_config(c, client_id).brief)

    def load_registered_brief(self, client_id: str):
        """Authenticate any existing private snapshot before an employer request."""
        with self.repository.connect() as c:
            brief = self._registered_config(c, client_id).brief
            row = self._read_row(c)
            if row is not None:
                stored_client, _stored_brief, _rows, _holds = self._open(row["sealed"])
                if stored_client != client_id:
                    raise ValueError("private scope mismatch")
                # A brief revision is allowed to collect new evidence, but
                # never returns the prior rows. read() and stash() separately
                # enforce the current brief fingerprint before reuse.
            return brief

    def validate_registration(self, client_id: str) -> str:
        """Fail before fetching any source when explicit scope is unregistered."""
        with self.repository.connect() as c:
            return self._registered_brief(c, client_id)

    @staticmethod
    def _valid_hold_token(board: str, token: str) -> str:
        if board.startswith("workable:"):
            if not _WORKABLE_CODE.fullmatch(token):
                raise ValueError("invalid Workable review identity")
            return token
        if board.startswith("gem:"):
            if not _GEM_BOARD.fullmatch(board.removeprefix("gem:")) or not _GEM_POST.fullmatch(token):
                raise ValueError("invalid Gem review identity")
            return token
        if board.startswith("pinpoint:"):
            name = board.removeprefix("pinpoint:")
            if exact_pinpoint_coordinates(pinpoint_url(name, token)) != (name, token):
                raise ValueError("invalid Pinpoint review identity")
            return token
        if board.startswith("teamtailor:"):
            if not valid_teamtailor_identity(board.removeprefix("teamtailor:"), token):
                raise ValueError("invalid Teamtailor review identity")
            return token
        if board.startswith("personio:"):
            if not valid_personio_identity(board.removeprefix("personio:"), token):
                raise ValueError("invalid Personio review identity")
            return token
        if board.startswith("breezy:"):
            if not valid_breezy_identity(board.removeprefix("breezy:"), token):
                raise ValueError("invalid Breezy review identity")
            return token
        return str(UUID(token))

    @staticmethod
    def _id(item: ReviewEvidence) -> tuple[str, str]:
        # Legacy Ashby identities remain exactly the same on disk.
        board = item.board if item.provider == "ashby" else f"{item.provider}:{item.board}"
        return board, str(item.provider_posting_id)

    @staticmethod
    def _closed(c, ids):
        if not ids:
            return set()
        clauses = " OR ".join("(source=? AND source_board_id=? AND source_job_id=?)" for _ in ids)
        parameters = []
        for board, token in sorted(ids):
            if board.startswith("workable:"):
                parameters.extend(("workable", board.removeprefix("workable:"), token))
            elif board.startswith("gem:"):
                parameters.extend(("gem", board.removeprefix("gem:"), token))
            elif board.startswith("pinpoint:"):
                parameters.extend(("pinpoint", board.removeprefix("pinpoint:"), token))
            elif board.startswith("teamtailor:"):
                parameters.extend(("teamtailor", board.removeprefix("teamtailor:"), token))
            elif board.startswith("personio:"):
                parameters.extend(("personio", board.removeprefix("personio:"), token))
            elif board.startswith("breezy:"):
                parameters.extend(("breezy", board.removeprefix("breezy:"), token))
            else:
                parameters.extend(("ashby", board, token))
        return {
            (row["source_board_id"] if row["source"] == "ashby"
             else f"{row['source']}:{row['source_board_id']}", row["source_job_id"])
            for row in c.execute(
                "SELECT source,source_board_id,source_job_id FROM jobs "
                "WHERE lifecycle IN ('closed','possibly_closed') AND (" + clauses + ")",
                parameters,
            ).fetchall()
        }

    @staticmethod
    def _personio_history_held(c, items, client_id):
        """Exact aliases only: three bounded queries, no descriptions or broad history."""
        coordinates = sorted({
            (item.board, item.provider_posting_id) for item in items if item.provider == "personio"
        })
        if not coordinates:
            return set()
        if len(coordinates) > _MAX_ITEMS + 60:
            raise ValueError("Personio Review history exceeds observation cap")
        clauses = " OR ".join("(source_board_id=? AND source_job_id=?)" for _ in coordinates)
        identity_args = [value for pair in coordinates for value in pair]
        held = {
            (f"personio:{row['source_board_id']}", row["source_job_id"])
            for row in c.execute(
                "SELECT DISTINCT source_board_id, source_job_id FROM job_identity_ledger "
                "WHERE source='personio' AND was_delivered=1 AND ("+clauses+")", identity_args,
            )
        }
        aliases = {
            f"https://{board}/job/{token}"+route+query: (f"personio:{board}", token)
            for board, token in coordinates
            for route in ("", "/apply") for query in ("", "?language=en", "?language=de")
            if not route or query
        }
        placeholders = ",".join("?" for _ in aliases)
        wanted = {(f"personio:{board}", token) for board, token in coordinates}
        for table in ("historical_job_links", "destination_observed_links"):
            # Distinct exact IDs and exact known aliases only: matching old
            # tracking variants cannot expand the result beyond these inputs.
            for row in c.execute(
                f"SELECT DISTINCT source_board_id,source_job_id,NULL AS normalized_url FROM {table} "
                "WHERE client_id=? AND source='personio' AND ("+clauses+") "
                f"UNION SELECT NULL,NULL,normalized_url FROM {table} "
                "WHERE client_id=? AND normalized_url IN ("+placeholders+")",
                (client_id, *identity_args, client_id, *aliases),
            ):
                identity = (f"personio:{row['source_board_id']}", row["source_job_id"])
                if identity in wanted:
                    held.add(identity)
                if row["normalized_url"] in aliases:
                    held.add(aliases[row["normalized_url"]])
        return held

    @staticmethod
    def _personio_conflicts(previous, items):
        """Do not replace a known changed advert or surface known exact-content copies."""
        held = set()
        observations = [item for item in (*previous, *items) if item.provider == "personio"]
        for index, a in enumerate(observations):
            for b in observations[index+1:]:
                if a.board != b.board:
                    continue
                same_id = a.provider_posting_id == b.provider_posting_id
                # EN/DE are equivalent link identities, but different-language
                # descriptions and titles are not proof of an ordinary edit.
                same_locale = a.canonical_url.partition("?")[2] == b.canonical_url.partition("?")[2]
                if same_id and (
                    (a.employer_company_id, a.created_at, a.advertised_at) !=
                    (b.employer_company_id, b.created_at, b.advertised_at)
                    or same_locale and (a.content_identity, a.title) != (b.content_identity, b.title)
                ) or (not same_id and a.employer_company_id == b.employer_company_id
                      and a.content_identity == b.content_identity):
                    held.update({(f"personio:{x.board}", x.provider_posting_id) for x in (a, b)})
        return held

    def _upsert(self, c, sealed: str, *, watermark: datetime) -> None:
        c.execute(
            "INSERT INTO source_discovery_cursors "
            "(discovery_source,query_id,crawl_id,page,pages,updated_at) VALUES(?,?,?,0,1,?) "
            "ON CONFLICT(discovery_source,query_id) DO UPDATE SET crawl_id=excluded.crawl_id,"
            "updated_at=excluded.updated_at",
            (_NS, self.profile_id, sealed, watermark.isoformat()),
        )

    def _hold_scope(self, c, client: str, fingerprint: str, *, now: datetime) -> None:
        """Atomically replace all uncertain rows with a bounded safe hold, even cold."""
        sealed = seal_evidence(self._key, json.dumps({
            "client_id": client, "brief": fingerprint, "rows": [], "withdrawn": [],
        }).encode(), context=self._context())
        self._upsert(c, sealed, watermark=now + timedelta(hours=72))

    def stash(self, *, brief, items, withdrawn, observed_at: datetime) -> int:
        """Atomically merge one bounded, explicitly scoped observation."""
        if observed_at.utcoffset() is None or len(items) > 60 or len(withdrawn) > 120:
            raise ValueError("invalid private observation")
        observed_at = observed_at.astimezone(UTC)
        fingerprint = _stable_brief_fingerprint(brief)
        client_id = brief.client_id
        with self.repository.connect() as c:
            _begin_write(c)
            if fingerprint != self._registered_brief(c, client_id):
                raise ValueError("private observation brief is not authorized")
            row = self._read_row(c)
            previous, holds = [], {}
            if row is not None:
                if datetime.fromisoformat(row["updated_at"]) > observed_at:
                    return 0
                stored_client, stored_fingerprint, previous, holds = self._open(row["sealed"])
                if stored_client != client_id:
                    raise ValueError("private scope mismatch")
                if stored_fingerprint != fingerprint:
                    previous, holds = [], {}
            now = observed_at
            holds = {k: expiry for k, expiry in holds.items() if expiry > now}
            for item in previous:
                if item.expires_at <= now < item.advertised_at + timedelta(hours=72):
                    holds.setdefault(self._id(item), item.advertised_at + timedelta(hours=72))
            by_id = {self._id(item): item for item in previous if item.expires_at > now}
            withdrawal_ids = (
                set(withdrawn) | self._closed(c, set(by_id) | {self._id(item) for item in items})
                | self._personio_history_held(c, (*by_id.values(), *items), client_id)
                | self._personio_conflicts(previous, items)
            )
            if len(withdrawal_ids | set(holds)) > _MAX_TOMBSTONES:
                self._hold_scope(c, client_id, fingerprint, now=now)
                return 0
            for identity in withdrawal_ids:
                holds[identity] = max(holds.get(identity, now), now + timedelta(hours=72))
                by_id.pop(identity, None)
            added: set[tuple[str, str]] = set()
            for item in items:
                identity = self._id(item)
                if (
                    item.client_id != client_id or item.brief_sha256 != fingerprint
                    or item.observed_at != now or item.expires_at <= now
                ):
                    raise ValueError("private candidate scope or timestamp mismatch")
                if identity not in by_id and identity not in holds:
                    by_id[identity] = item
                    added.add(identity)
                elif identity in by_id and identity not in holds and (
                    by_id[identity].provider == item.provider == "ashby"
                    and by_id[identity].advertised_source == "headcountlabs_source_posted_at_unverified"
                    and item.advertised_source == "ashby_public_board_latest_publication"
                ):
                    # Stronger employer observation replaces index-only evidence
                    # but cannot reset the existing uncertainty's expiry or count.
                    expiry = min(by_id[identity].expires_at, item.expires_at)
                    by_id[identity] = item.model_copy(update={"expires_at": expiry})
            ranked = sorted(by_id.values(), key=lambda i: (i.observed_at, self._id(i)), reverse=True)
            kept, evicted = ranked[:_MAX_ITEMS], ranked[_MAX_ITEMS:]
            # A capacity eviction must not reset six-hour eligibility when
            # Headcount repeats that same older employer-advertised lead.
            for item in evicted:
                identity = self._id(item)
                cutoff = item.advertised_at + timedelta(hours=72)
                holds[identity] = max(holds.get(identity, now), cutoff)
            if len(holds) > _MAX_TOMBSTONES:
                self._hold_scope(c, client_id, fingerprint, now=now)
                return 0
            payload = json.dumps({
                "client_id": client_id, "brief": fingerprint,
                "rows": [item.model_dump(mode="json") for item in kept],
                "withdrawn": [[*k, v.isoformat()] for k, v in sorted(holds.items())],
            }, separators=(",", ":")).encode()
            sealed = seal_evidence(self._key, payload, context=self._context())
            if len(sealed) > _MAX_CHARS:
                self._hold_scope(c, client_id, fingerprint, now=now)
                return 0
            self._upsert(c, sealed, watermark=now)
            return len(added & {self._id(item) for item in kept})

    def prune(self, *, as_of: datetime) -> None:
        """Retire expired encrypted detail, only when an explicit writer is active."""
        if as_of.utcoffset() is None:
            raise ValueError("an aware Review timestamp is required")
        as_of = as_of.astimezone(UTC)
        with self.repository.connect() as c:
            _begin_write(c)
            row = self._read_row(c)
            if row is None or datetime.fromisoformat(row["updated_at"]) > as_of:
                return
            client, fingerprint, records, holds = self._open(row["sealed"])
            kept = [item for item in records if item.expires_at > as_of]
            dropped = [item for item in records if item.expires_at <= as_of < item.advertised_at + timedelta(hours=72)]
            live_holds = {k: expiry for k, expiry in holds.items() if expiry > as_of}
            for item in dropped:
                live_holds.setdefault(self._id(item), item.advertised_at + timedelta(hours=72))
            if len(live_holds) > _MAX_TOMBSTONES:
                self._hold_scope(c, client, fingerprint, now=as_of)
            elif not kept and not live_holds:
                c.execute("DELETE FROM source_discovery_cursors WHERE discovery_source=? AND query_id=?",
                          (_NS, self.profile_id))
            elif kept != records or live_holds != holds:
                sealed = seal_evidence(self._key, json.dumps({
                    "client_id": client, "brief": fingerprint,
                    "rows": [item.model_dump(mode="json") for item in kept],
                    "withdrawn": [[*k, v.isoformat()] for k, v in sorted(live_holds.items())],
                }, separators=(",", ":")).encode(), context=self._context())
                if len(sealed) > _MAX_CHARS:
                    self._hold_scope(c, client, fingerprint, now=as_of)
                    return
                c.execute("UPDATE source_discovery_cursors SET crawl_id=? WHERE discovery_source=? AND query_id=?",
                          (sealed, _NS, self.profile_id))

    def read(self, *, as_of: datetime) -> list[ReviewEvidence]:
        if as_of.utcoffset() is None:
            raise ValueError("an aware Review timestamp is required")
        with self.repository.connect() as c:
            if getattr(c, "is_postgres", False):
                c.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            else:
                c.execute("BEGIN")
            return self._read_locked(c, as_of=as_of)

    def _read_locked(self, c, *, as_of: datetime) -> list[ReviewEvidence]:
        """Read current permitted private evidence under an existing writer lock."""
        row = self._read_row(c)
        if row is None or datetime.fromisoformat(row["updated_at"]) > as_of:
            return []
        client_id, fingerprint, records, holds = self._open(row["sealed"])
        if fingerprint != self._registered_brief(c, client_id):
            return []
        permitted = [
            item for item in records if item.client_id == client_id and item.brief_sha256 == fingerprint
            and item.observed_at <= as_of < item.expires_at and self._id(item) not in holds
        ]
        closed = (
            self._closed(c, {self._id(item) for item in permitted})
            | self._personio_history_held(c, permitted, client_id)
            | self._personio_conflicts((), permitted)
        )
        return [item for item in permitted if self._id(item) not in closed]


class StaticRegistrationOnly:
    """Verified-only source registration; no key, uncertain read, or writer.

    Existing private observations are never ignored or replaced; a current
    encrypted snapshot requires the ordinary authenticated path instead.
    """

    def __init__(self, repository, *, profile_id, static_binding):
        from job_scout.strict_release_guard import active_binding, static_automatic_target_matches

        if (not static_automatic_target_matches(static_binding) or active_binding() != static_binding
                or profile_id != delivery_profile_control_id(static_binding.client_id, static_binding.destination_id)):
            raise ValueError("invalid static registration scope")
        self.repository = repository
        self.profile_id = profile_id
        self.static_binding = static_binding

    _registered_config = DeferredReviewStore._registered_config

    def load_registered_brief(self, client_id):
        with self.repository.connect() as connection:
            registered = self._registered_config(connection, client_id)
            if connection.execute(
                "SELECT 1 FROM source_discovery_cursors WHERE discovery_source=? AND query_id=?",
                (_NS, self.profile_id),
            ).fetchone() is not None:
                raise ValueError("existing private evidence requires authenticated scope")
            return registered.brief
