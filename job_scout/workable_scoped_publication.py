"""Exact Workable indexed and board leads share one bounded employer widget."""
import json
from collections import Counter
from dataclasses import dataclass
from datetime import timedelta

import httpx

from job_scout.collectors.workable import (
    WorkableCollectedObservation,
    _original_day,
    _unique_object,
)
from job_scout.domain.models import SourceTarget
from job_scout.headcountlabs import _record_matches_title
from job_scout.production_registry import WORKABLE_ALLOWED_BOARDS
from job_scout.teamtailor_board_publication import fetch_board_body
from job_scout.workable_identity import exact_workable_coordinates
from job_scout.workable_private_review import _region_scope
from job_scout.workable_publication import verify_workable_publication


@dataclass(frozen=True)
class WorkableBoardLead:
    board:str
    provider_posting_id:str
    private_review_url:str
    title:str
    region:str
    source_platform:str="workable"


def _board_url(board):
    return f"https://apply.workable.com/api/v1/widget/accounts/{board}"


def _widget(board,*,brief,now,client,cache):
    if board in cache:
        at,rows=cache[board]
        return ("observed",rows,at,0) if timedelta(0)<=now-at<=timedelta(hours=6) else ("observation_expired",(),at,0)
    url=_board_url(board)
    status,body=fetch_board_body(client,url,max_bytes=2*1024*1024,accept="application/json",required_content_type="application/json")
    if status!="observed":return status,(),now,1
    try:
        payload=json.loads(body,object_pairs_hook=_unique_object)
    except (ValueError,UnicodeError):return "invalid_feed",(),now,1
    rows=payload.get("jobs") if isinstance(payload,dict) else None
    if not isinstance(rows,list) or len(rows)>1500:return "invalid_feed",(),now,1
    counts=Counter(row.get("shortcode") for row in rows if isinstance(row,dict) and isinstance(row.get("shortcode"),str))
    unique={}
    for row in rows:
        if not isinstance(row,dict) or not isinstance(row.get("shortcode"),str):continue
        code=row["shortcode"];title=row.get("title")
        if counts[code]!=1 or exact_workable_coordinates(f"https://apply.workable.com/{board}/j/{code}")!=(board,code):continue
        day=_original_day(row)
        if day is None or not (now-timedelta(hours=72)).date()<=day<=now.date():continue
        if not isinstance(title,str) or not _record_matches_title(title,brief):continue
        unique[code]=row
    cache[board]=(now,unique)
    return "observed",unique,now,1


def collect_workable_board(board,*,brief,now,client,cache):
    scope=_region_scope(brief)
    if scope is None or board not in WORKABLE_ALLOWED_BOARDS:return "scope_held",()
    status,rows,_,_=_widget(board,brief=brief,now=now,client=client,cache=cache)
    if status!="observed":return status,()
    return status,tuple(WorkableBoardLead(board,code,f"https://apply.workable.com/{board}/j/{code}",row["title"],scope[0]) for code,row in rows.items())


def verify_workable_scoped(lead,brief,*,now,client,repository,authorized_boards,remaining_requests,cache,observation_clock,capture_review=None):
    """One exact detail plus form, reusing a bounded trusted widget capture."""
    del capture_review  # The separate uncertain Review route remains unchanged.
    url=lead.private_review_url
    coordinates=exact_workable_coordinates(url)
    scope=_region_scope(brief)
    if (coordinates is None or coordinates[0] not in authorized_boards or coordinates[0] not in WORKABLE_ALLOWED_BOARDS
            or scope is None or scope[0]!=lead.region or lead.source_platform!="workable" or lead.provider_posting_id!=coordinates[1]):
        return "identity_unproven",0,None,None
    board,code=coordinates
    if type(lead) is WorkableBoardLead:
        if lead.board!=board:return "identity_unproven",0,None,None
    else:
        index=lead.source_posting_evidence
        check=index.get("latest_application_check")
        outcome=check.get("result") if isinstance(check,dict) else None
        if (lead.rejection_reason is not None or not lead.ats_candidate or lead.ats_candidate.get("source")!="workable"
                or lead.ats_candidate.get("coordinates")!={"board":board} or index.get("source_platform")!="workable"
                or index.get("source_posting_id")!=code or index.get("posting_status")!="listed"
                or index.get("known_index_contradiction") is True or outcome not in (None,"available","unknown","unchecked")
                or index.get("observed_work_arrangement")!="remote"):
            return "identity_unproven",0,None,None
    if remaining_requests < (3 if board in cache else 4):return "budget_held",0,None,None
    status,rows,at,used=_widget(board,brief=brief,now=now,client=client,cache=cache)
    if status!="observed":return ("retry" if status=="rate_limited" else status),used,None,None
    row=rows.get(code)
    if row is None:return "publication_unproven",used,None,None
    endpoint=f"https://apply.workable.com/api/v2/accounts/{board}/jobs/{code}"
    status,body=fetch_board_body(client,endpoint,max_bytes=2*1024*1024,accept="application/json",required_content_type="application/json")
    used+=1
    if status!="observed":return ("retry" if status=="rate_limited" else status),used,None,None
    observed=observation_clock()
    if observed.utcoffset() is None or observed<at:return "observation_expired",used,None,None
    # The actual exact response body was already bounded and observed as JSON.
    detail=httpx.Response(200,headers={"content-type":"application/json"},content=body,request=httpx.Request("GET",endpoint))
    from job_scout.workable_canary_runner import _COMPANIES
    captured=WorkableCollectedObservation(SourceTarget(board_id=board,company=_COMPANIES[board]),_board_url(board),row,detail,at,observed)
    status,requests,job,proof=verify_workable_publication(captured,posting_url=url,brief=brief,now=observed,
        client=client,repository=repository,authorized_boards=authorized_boards,remaining_requests=remaining_requests-used)
    return status,used+requests,job,proof
