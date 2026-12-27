"""Offline combined-result selection and cursor compatibility."""
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import httpx

from job_scout.headcountlabs import (
    _ADMITTED_SIBLING_SELECTION,
    HeadcountLabsDiscovery,
    _lead_resume_key,
    _prefer_admitted_sibling,
    build_title_advanced,
    extract_headcountlabs_lead,
)
from job_scout.search_brief import load_search_brief
from job_scout.source_discovery import candidate_from_url
from job_scout.storage.source_discovery import SourceDiscoveryStore
from job_scout.storage.sqlite import SQLiteRepository

NOW = datetime(2026, 12, 27, 8, tzinfo=UTC)
BRIEF = load_search_brief("config/search_briefs/taiwo_software_remote_us_v3.json")
LEVER = "12345678-1234-4123-8123-123456789abc"
ADMITTED = {"lever:global:fictional"}


def _record():
    def posting(source, url, ident):
        return {"source": source, "posting_status": "listed", "source_posting_id": ident,
                "application_url": url, "posting_url": url, "latest_application_check": None}
    return {"job_id":"synthetic", "title":"Senior Software Engineer", "employer_name":"Fixture",
            "work_arrangement":"remote", "locations":[{"country":"US"}],
            "currentness":"current", "stale":False,
            "postings":[posting("greenhouse","https://job-boards.greenhouse.io/other/jobs/123","123"),
                        posting("lever",f"https://jobs.lever.co/fictional/{LEVER}",LEVER)]}


def _legacy(record):
    return extract_headcountlabs_lead(record,region="us",allowed_countries={"US"},brief=BRIEF)


def _select(record):
    return _prefer_admitted_sibling(record,_legacy(record),region="us",allowed_countries={"US"},
                                   brief=BRIEF,candidate_extractor=candidate_from_url,admitted=ADMITTED)


class AdmittedSiblingTests(TestCase):
    def test_select_unique_exact_admitted_sibling(self):
        record = _record()
        self.assertEqual(_legacy(record).source_platform,"greenhouse")
        picked = _select(record)
        self.assertEqual(picked.source_platform,"lever")
        self.assertEqual(picked.provider_posting_id,LEVER)
        self.assertFalse(picked.source_posting_evidence["authoritative_publication_proof"])
        self.assertEqual(len(record["postings"]),2)

    def test_holds_negative_ambiguous_invalid_and_stale_evidence(self):
        record = _record()
        changes = [
            {"posting_status":"closed"},
            {"posting_status":None},
            {"latest_application_check":{"result":"broken"}},
            {"latest_application_check":{"result":"nonsense"}},
            {"source_posting_id":"another"},
            {"source_posting_id":123},
        ]
        for change in changes:
            changed=deepcopy(record)
            changed["postings"][1].update(change)
            with self.subTest(change=change):
                self.assertEqual(_select(changed),_legacy(changed))
        changed=deepcopy(record)
        changed["postings"].append({"source":"lever","source_posting_id":LEVER,"posting_status":"closed"})
        self.assertEqual(_select(changed),_legacy(changed))
        changed=deepcopy(record)
        changed["postings"].append({**changed["postings"][1],"source":"unknown","posting_status":"closed"})
        self.assertEqual(_select(changed),_legacy(changed))
        changed=deepcopy(record)
        changed["stale"]=True
        self.assertEqual(_select(changed),_legacy(changed))

    def test_multiple_admitted_and_stable_first(self):
        record = _record()
        self.assertEqual(_select({**record,"postings":list(reversed(record["postings"]))}).source_platform,"lever")
        record["postings"].append({**record["postings"][1]})
        self.assertEqual(_select(record),_legacy(record))

    def test_old_pending_uses_old_key_then_new_scope_picks_admitted(self):
        with TemporaryDirectory() as d:
            store=SourceDiscoveryStore(SQLiteRepository(Path(d)/"quota.db"))
            record=_record()
            inputs=[]
            def handler(leads,brief,now,pending=None):
                inputs.append((leads[0],pending))
                # First pass intentionally pins old pending key.
                if len(inputs)==1:
                    return {"retry_required":1,"_retry_lead_keys":[_lead_resume_key(leads[0])]}
                return {"retry_required":0}
            with httpx.Client(transport=httpx.MockTransport(lambda _: self.fail("unexpected network")),trust_env=False) as client:
                runner=HeadcountLabsDiscovery(client,store,api_key="fixture-key",enabled=True,
                    delay_seconds=0,lead_handler=handler,resume_context="synthetic-context",
                    prefer_admitted_sibling=True)
                old_scope={"countries":["US"],"title":build_title_advanced(BRIEF),"url_filter":"exact_url_local_v1"}
                runner._set_json_cursor("region:us",{"mode":"filtered-list-v1","scope":old_scope,
                    "started_at":NOW.isoformat(),"previous_started_at":None,"chunk":0,
                    "cursor":None,"page_limit":None,"complete":False},updated_at=NOW)
                def request(path,**kwargs):
                    if path=="/v1/jobs/count":
                        return {"count":1},0
                    return {"data":[record],"next_cursor":None},0
                with patch.object(runner,"_request_json",side_effect=request):
                    def run(at):
                        return runner._discover_region(region="us",countries=("US",),brief=BRIEF,
                            base_target_identities=ADMITTED,now=at,month_used=0,remaining_run_records=1)
                    run(NOW)
                    self.assertEqual(runner._get_json_cursor("region:us")["scope"],old_scope)
                    run(NOW+timedelta(minutes=1))
                    self.assertEqual(inputs[1][1],frozenset({_lead_resume_key(inputs[0][0])}))
                    self.assertEqual(inputs[0][0].source_platform,"greenhouse")
                    self.assertEqual(inputs[1][0],inputs[0][0])
                    self.assertTrue(runner._get_json_cursor("region:us")["complete"])
                    run(NOW+timedelta(minutes=2))
                    self.assertEqual(inputs[2][0].source_platform,"lever")
                    scope=runner._get_json_cursor("region:us")["scope"]
                    self.assertEqual(scope["posting_selection"],_ADMITTED_SIBLING_SELECTION)

    def test_expired_pending_restarts_old_selection_without_losing_scope(self):
        with TemporaryDirectory() as d:
            store=SourceDiscoveryStore(SQLiteRepository(Path(d)/"quota.db"))
            record=_record()
            calls=[]
            def handler(leads,brief,at,pending=None):
                calls.append((leads[0].source_platform,pending))
                return {"retry_required":0}
            with httpx.Client(transport=httpx.MockTransport(lambda _: self.fail("unexpected network")),trust_env=False) as client:
                runner=HeadcountLabsDiscovery(client,store,api_key="fixture-key",enabled=True,
                    delay_seconds=0,lead_handler=handler,resume_context="synthetic-context",
                    prefer_admitted_sibling=True)
                old_scope={"countries":["US"],"title":build_title_advanced(BRIEF),"url_filter":"exact_url_local_v1"}
                state={"mode":"filtered-list-v1","scope":old_scope,"started_at":NOW.isoformat(),
                       "previous_started_at":None,"chunk":0,"cursor":None,"page_limit":1,
                       "complete":False,"page_progress":{"context":["synthetic-context","wrong"],
                       "page_hash":"a"*64,"pending":["b"*64],"saved_at":NOW.isoformat()}}
                runner._set_json_cursor("region:us",state,updated_at=NOW)
                def request(path,**kwargs):
                    if path=="/v1/jobs/count":
                        return {"count":1},0
                    return {"data":[record],"next_cursor":None},0
                with patch.object(runner,"_request_json",side_effect=request):
                    result,_,_=runner._discover_region(region="us",countries=("US",),brief=BRIEF,
                        base_target_identities=ADMITTED,now=NOW+timedelta(hours=11),
                        month_used=0,remaining_run_records=1)
                    self.assertEqual(result["records_consumed"],1)
                    self.assertEqual(calls,[("greenhouse",None)])
                    self.assertEqual(runner._get_json_cursor("region:us")["scope"],old_scope)
