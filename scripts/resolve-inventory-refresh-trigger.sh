#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C
slot=${BACKUP_SLOT:-}
if [[ "$EVENT_NAME" == schedule ]]; then
  [[ "$REF" == "refs/heads/$DEFAULT_BRANCH" ]] || exit 3
  mode=scheduled
elif [[ "$EVENT_NAME" == workflow_dispatch && "${BACKUP_REQUESTED:-false}" == true ]]; then
  [[ "${BACKUP_ENABLED:-false}" == true &&
     "$REF" == "refs/heads/$DEFAULT_BRANCH" &&
     "${BACKUP_ACTOR_ID:-}" =~ ^[1-9][0-9]*$ &&
     "${ACTOR_ID:-}" == "$BACKUP_ACTOR_ID" &&
     -n "${ORIGINAL_ACTOR:-}" &&
     "${TRIGGERING_ACTOR:-}" == "$ORIGINAL_ACTOR" &&
     "${RUN_ATTEMPT:-}" == 1 &&
     "${BACKUP_REQUEST_ID:-}" =~ ^[0-9a-f]{32}$ ]] || exit 3
  # A branch dispatch can land after main advanced. The reservation's
  # build and the event build must agree before any scheduling or storage.
  if [[ ! "${BACKUP_EXPECTED_HEAD_SHA:-}" =~ ^[0-9a-f]{40}$ ||
        "${EVENT_HEAD_SHA:-}" != "$BACKUP_EXPECTED_HEAD_SHA" ]]; then
    printf '%s\n' 'Backup reservation does not match the workflow commit.' >&2
    exit 3
  fi
  # Only the proposed timer slots are accepted; stale queued runs fail closed.
  [[ "$slot" =~ ^timer-([0-9]{4})([0-9]{2})([0-9]{2})T([0-9]{2})(25|55)Z$ ]] || exit 3
  iso="${BASH_REMATCH[1]}-${BASH_REMATCH[2]}-${BASH_REMATCH[3]} ${BASH_REMATCH[4]}:${BASH_REMATCH[5]}:00 UTC"
  stamp=$(date -u -d "$iso" +%s 2>/dev/null) || exit 3
  [[ "$(date -u -d "@$stamp" +timer-%Y%m%dT%H%MZ)" == "$slot" ]] || exit 3
  now=$(date -u +%s) || exit 3
  (( now >= stamp && now < stamp + 20 * 60 )) || exit 3
  mode=scheduled
elif [[ "$EVENT_NAME" == workflow_dispatch && "${BACKUP_REQUESTED:-false}" == false && -z "$slot" && -z "${BACKUP_REQUEST_ID:-}" && -z "${BACKUP_EXPECTED_HEAD_SHA:-}" ]]; then
  mode=manual
else
  exit 3
fi
printf 'mode=%s\n' "$mode"
