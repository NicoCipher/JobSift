"""Employer board hints for exact Personio/Breezy proofs; never infer dates."""

import json
from collections import Counter
from dataclasses import dataclass

from job_scout.breezy_identity import exact_breezy_coordinates
from job_scout.headcountlabs import _record_matches_title
from job_scout.personio_identity import exact_personio_coordinates, valid_personio_identity
from job_scout.teamtailor_board_publication import fetch_board_body
from job_scout.workable_private_review import _region_scope
from validation.personio_public_feed_v1.review import MAX_FEED_BYTES, review_personio_feed


@dataclass(frozen=True)
class OptionalPageBoardLead:
    board: str
    provider_posting_id: str
    private_review_url: str
    title: str
    region: str
    source_platform: str


def collect_personio_board(board, *, brief, now, client):
    scope=_region_scope(brief)
    if scope is None or not valid_personio_identity(board,"1"):
        return "scope_held",()
    tenant,zone=board.split(".jobs.personio.")
    url=f"https://{board}/xml?language=en"
    status,body=fetch_board_body(client,url,max_bytes=MAX_FEED_BYTES,accept="application/xml, text/xml")
    if status!="observed":return status,()
    parsed=review_personio_feed(board=tenant,zone=zone,response_url=url,status=200,redirected=False,
                                bounded_complete=True,observed_at=now,now=now,body=body)
    if parsed is None:return "invalid_feed",()
    # XML entries supply coordinate/title, not publication time or remote proof.
    return "observed",tuple(OptionalPageBoardLead(board,lead.position_id,lead.listing_url+"?language=en",lead.title,scope[0],"personio")
        for lead in parsed if _record_matches_title(lead.title,brief)
        and exact_personio_coordinates(lead.listing_url)==(board,lead.position_id))


def _unique(pairs):
    out={}
    for key,value in pairs:
        if key in out:raise ValueError("ambiguous list entry")
        out[key]=value
    return out


def collect_breezy_board(board, *, brief, now, client):
    del now  # Activation date is not an employer publication date.
    scope=_region_scope(brief)
    if scope is None:return "scope_held",()
    origin=f"https://{board}.breezy.hr"
    if exact_breezy_coordinates(origin+"/p/0000000000")!=(board,"0000000000"):
        return "scope_held",()
    status,body=fetch_board_body(client,origin+"/json",max_bytes=1_000_000,accept="application/json")
    if status!="observed":return status,()
    try:rows=json.loads(body,object_pairs_hook=_unique)
    except (ValueError,UnicodeError):return "invalid_feed",()
    if not isinstance(rows,list) or len(rows)>1500:return "invalid_feed",()
    counts=Counter(row.get("id") for row in rows if isinstance(row,dict) and isinstance(row.get("id"),str))
    leads=[]
    for row in rows:
        if not isinstance(row,dict):continue
        post,slug,title=row.get("id"),row.get("friendly_id"),row.get("name")
        if not all(isinstance(value,str) for value in (post,slug,title)):continue
        url=f"{origin}/p/{slug}"
        if counts[post]!=1 or exact_breezy_coordinates(url)!=(board,post) or not _record_matches_title(title,brief):continue
        locations=row.get("locations")
        if isinstance(locations,list) and locations and all(isinstance(loc,dict) and loc.get("is_remote") is False for loc in locations):
            continue
        # The list URL can contain an intermediary or hostile host. Use only
        # the documented same-board friendly-ID path as the native reader does.
        leads.append(OptionalPageBoardLead(board,post,url,title,scope[0],"breezy"))
    return "observed",tuple(leads)
