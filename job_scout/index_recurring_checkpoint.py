"""Read the protected journal's next authenticated predecessor for recurring use.

The caller must first independently establish standing owner authorization and
exact writer custody. This validates GitHub's protected lineage and the sealed
counter, not a provider request or a new reservation. The existing journal
coordinator still independently rereads the resulting pin before a CAS write.
"""
from __future__ import annotations

import base64
import hashlib
from datetime import UTC, datetime

from job_scout.headcount_hourly_runtime_scope import FIRST_PIN
from job_scout.headcount_hourly_session import _direct_client
from job_scout.index_journal_genesis import _api, _require, _verify_rules
from job_scout.neon_github_journal_transport import _git_sha, _object
from job_scout.storage.shared_index_checkpoint_encryption import open_counter_checkpoint
from job_scout.storage.shared_index_counter_snapshot import (
    MAX_COUNTER_CHECKPOINT_BYTES,
    encode_counter_checkpoint,
)
from job_scout.storage.shared_index_github_fixture import OWNER_ID, STATE_PATH, _tree_sha
from job_scout.storage.shared_index_journal import (
    INITIAL_README_HEAD,
    JOURNAL_REF,
    REPOSITORY_ID,
    REPOSITORY_NAME,
    IndexCheckpointPin,
    IndexJournalHeld,
    _ready_free_only_floor,
    _ready_or_prior_day_floor,
    _sha,
)

_PATH = '/repos/' + REPOSITORY_NAME
_REF_PATH = _PATH + '/git/ref/' + JOURNAL_REF.removeprefix('refs/')
_META_CAP = 64 * 1024 + 4 * MAX_COUNTER_CHECKPOINT_BYTES
_CIPHER_CAP = MAX_COUNTER_CHECKPOINT_BYTES + 28


def _read_tip(client, token, *, require_uncached=False):
    result = _api(client, token, 'GET', _REF_PATH, require_uncached=require_uncached)
    obj = _object(result.get('object'))
    head = obj.get('sha')
    _require(result.get('ref') == JOURNAL_REF and obj.get('type') == 'commit' and _sha(head, 40)
             and head != INITIAL_README_HEAD)
    return head


def resolve_recurring_predecessor(client, token, key, *, standing_writer_scope_verified: bool,
                                  protected_history_continuity_verified: bool, clock, read_ready_floor=False, read_ready_or_prior_day=False):
    """Derive a pin only after independent protected ancestry and AEAD verification.

    GitHub's exact comparison is an authenticated server-side merge-base
    statement, not a client-side truncated commit list. No result fields from
    provider content are used as egress URLs. The sole writer's protection
    and no-rollback continuity must be established by the trusted caller.
    """
    try:
        _require(standing_writer_scope_verified is True and protected_history_continuity_verified is True
                 and type(key) is bytes and len(key) == 32 and type(read_ready_floor) is bool and type(read_ready_or_prior_day) is bool
                 and not (read_ready_floor and read_ready_or_prior_day)
                 and _direct_client(client, client._transport))
        started = clock()
        _require(type(started) is datetime and started.tzinfo is UTC)
        repo = _api(client, token, 'GET', _PATH)
        _require(repo.get('id') == int(REPOSITORY_ID) and repo.get('full_name') == REPOSITORY_NAME
                 and repo.get('private') is False and _object(repo.get('owner')).get('id') == OWNER_ID)
        _verify_rules(client, token, require_uncached=read_ready_floor or read_ready_or_prior_day)
        head = _read_tip(client, token, require_uncached=read_ready_floor or read_ready_or_prior_day)
        if head != FIRST_PIN.head:
            comparison = _api(client, token, 'GET', f'{_PATH}/compare/{FIRST_PIN.head}...{head}?per_page=1',
                              cap=_META_CAP)
            count = comparison.get('ahead_by')
            _require(comparison.get('status') == 'ahead' and type(count) is int and count > 0
                     and type(comparison.get('behind_by')) is int and comparison['behind_by'] == 0
                     and comparison.get('total_commits') == count
                     and _object(comparison.get('base_commit')).get('sha') == FIRST_PIN.head
                     and _object(comparison.get('merge_base_commit')).get('sha') == FIRST_PIN.head)
        commit = _api(client, token, 'GET', f'{_PATH}/git/commits/{head}')
        parents = commit.get('parents')
        tree = _object(commit.get('tree')).get('sha')
        _require(commit.get('sha') == head and type(parents) is list and len(parents) == 1 and _sha(tree, 40))
        parent = _object(parents[0]).get('sha')
        _require(_sha(parent, 40) and parent != head and (parent == INITIAL_README_HEAD) == (head == FIRST_PIN.head))
        tree_record = _api(client, token, 'GET', f'{_PATH}/git/trees/{tree}')
        entries = tree_record.get('tree')
        _require(tree_record.get('sha') == tree and tree_record.get('truncated') is False
                 and type(entries) is list and len(entries) == 1)
        entry = _object(entries[0])
        blob = entry.get('sha')
        size = entry.get('size')
        _require(entry.get('path') == STATE_PATH and entry.get('mode') == '100644' and entry.get('type') == 'blob'
                 and _sha(blob, 40) and type(size) is int and 28 < size <= _CIPHER_CAP and _tree_sha(blob) == tree)
        result = _api(client, token, 'GET', f'{_PATH}/git/blobs/{blob}', cap=2 * _CIPHER_CAP)
        text = result.get('content')
        _require(result.get('sha') == blob and result.get('encoding') == 'base64'
                 and result.get('size') == size and type(text) is str)
        normalized = text.replace('\n', '').replace('\r', '')
        ciphertext = base64.b64decode(normalized, validate=True)
        _require(len(ciphertext) == size and base64.b64encode(ciphertext).decode() == normalized
                 and _git_sha('blob', ciphertext) == blob)
        digest = hashlib.sha256(ciphertext).hexdigest()
        pin = IndexCheckpointPin(head, parent, digest)
        _require(head != FIRST_PIN.head or pin == FIRST_PIN)
        # AEAD binds the exact repository, protected ref, and actual parent.
        checkpoint=encode_counter_checkpoint(open_counter_checkpoint(ciphertext, key=key, repository_id=REPOSITORY_ID,
                                                           ref=JOURNAL_REF, parent=parent))
        _verify_rules(client, token, require_uncached=read_ready_floor or read_ready_or_prior_day)
        _require(_read_tip(client, token, require_uncached=read_ready_floor or read_ready_or_prior_day) == head)
        finished = clock()
        _require(type(finished) is datetime and finished.tzinfo is UTC and finished >= started
                 and finished.replace(minute=0, second=0, microsecond=0) == started.replace(minute=0, second=0, microsecond=0))
        if read_ready_or_prior_day:
            return pin,_ready_or_prior_day_floor(checkpoint,head=head,now=finished)
        if read_ready_floor:
            return pin,_ready_free_only_floor(checkpoint,head=head,now=finished)
        return pin
    except Exception:  # noqa: BLE001 -- no raw GitHub, counter or credential output
        raise IndexJournalHeld('recurring protected checkpoint held') from None
