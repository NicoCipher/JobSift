"""Actual query result volume, preserving selection except for the bounded saturation share."""
import json
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

from job_scout import source_discovery
from job_scout.storage import source_discovery as storage
from job_scout.storage.source_discovery import SourceDiscoveryStore
from job_scout.storage.sqlite import SQLiteRepository

NOW = datetime(2026, 12, 25, 12, tzinfo=UTC)
_QUERY = "SELECT target_identity,source,coordinates_json,company_hint"


class _RecordedCursor:
    def __init__(self, cursor, captured):
        self.cursor = cursor
        self.captured = captured

    def fetchall(self):
        rows = self.cursor.fetchall()
        self.captured.extend(rows)
        return rows


class _RecordedConnection:
    def __init__(self, inner, captured, limits):
        self.inner = inner
        self.captured = captured
        self.limits = limits

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def execute(self, query, parameters=()):
        cursor = self.inner.execute(query, parameters)
        if query.startswith(_QUERY):
            self.limits.append(parameters[-1])
            return _RecordedCursor(cursor, self.captured)
        return cursor


def _capture(store, monkeypatch, *, now, limit, full_lookahead=False):
    rows, limits = [], []
    actual_connect = store.repository.connect

    @contextmanager
    def connect():
        with actual_connect() as connection:
            yield _RecordedConnection(connection, rows, limits)

    with monkeypatch.context() as patch:
        patch.setattr(store.repository, "connect", connect)
        if full_lookahead:
            # The existing verified-proof branch intentionally keeps all three
            # original full-limit queries. Suppress ONLY its later proof-lane
            # reorder for a test oracle of the prior ordinary queue assembly.
            patch.setattr(storage, "validated_evidence", lambda *args, **kwargs: object())
            patch.setattr(storage, "verified_first_probe_lane", lambda selected, *args, **kwargs: selected)
        selected = store.health_candidates(
            now=now, limit=limit, rotate_saturated_ordinary=not full_lookahead,
        )
    byte_count = sum(len(json.dumps(dict(row), sort_keys=True, default=str).encode()) for row in rows)
    return selected, len(rows), byte_count, limits


def exercise_health_read_limits(store, monkeypatch, *, size=300):
    values, health = [], []
    observed = NOW-timedelta(hours=50)
    for family, checked in (("urgent", NOW-timedelta(hours=43)),
                            ("routine", NOW-timedelta(hours=25)), ("unchecked", None)):
        for index in range(size):
            url=f"https://job-boards.greenhouse.io/fixture-{family}-{index:03}/jobs/12345"
            candidate=source_discovery.candidate_from_url(url)
            values.append({**candidate,"discovery_source":"fixture","crawl_id":"synthetic",
                "query_id":"fixture","captured_at":"20261223000000","discovered_url":url,
                "observed_at":observed})
            if checked is not None:
                health.append((candidate["target_identity"],checked,{"classification":"active",
                    "http_status":200,"request_count":1,"current_postings":1,"inventory_exact":True,"error":None}))
    assert store.observe_candidates(values)==(3*size,3*size)
    assert len(store.record_health_batch(health))==2*size

    measurements = {}

    def compare(name, now, limit, old_rows, new_rows, reasons, expected_limits, rotation=0):
        old = _capture(store, monkeypatch, now=now, limit=limit, full_lookahead=True)
        new = _capture(store, monkeypatch, now=now, limit=limit)
        if rotation:
            assert len(old[0]) == len(new[0]) == limit
            assert new[0][:-rotation] == old[0][:-rotation]
            assert all(row["health_selection_reason"] == "new_candidate" for row in new[0][-rotation:])
            assert len({row["target_identity"] for row in new[0]}) == limit
        else:
            assert new[0] == old[0]
        assert old[1] == old_rows and new[1] == new_rows
        assert new[2] < old[2]
        assert old[3] == [limit,limit,limit] and new[3] == expected_limits
        assert {reason:sum(row["health_selection_reason"]==reason for row in new[0])
                for reason in reasons} == reasons
        measurements[name]=(old[1],new[1],old[2],new[2])

    rotation = max(1, size // 20)
    compare("urgent_full", NOW, size, 3*size, size+rotation,
            {"expiry_guard": size-rotation, "new_candidate": rotation}, [size, rotation],
            rotation=rotation)
    compare("no_urgent",NOW-timedelta(hours=3),size,2*size,size+size//2,
            {"new_candidate":size//2,"routine":size-size//2},[size,size,size-size//2])
    compare("all_active_urgent", NOW+timedelta(hours=20), size, 2*size, size+rotation,
            {"expiry_guard": size-rotation, "new_candidate": rotation}, [size, rotation],
            rotation=rotation)

    urgent_left=size//3
    with store.repository.connect() as connection:
        connection.execute("UPDATE source_discovery_targets SET next_health_check_at=? "
            "WHERE target_identity LIKE ? AND target_identity>=?",
            ((NOW+timedelta(hours=1)).isoformat(),"greenhouse:fixture-urgent-%",f"greenhouse:fixture-urgent-{urgent_left:03}"))
    compare("mixed",NOW,size,urgent_left+2*size,size+size//2-urgent_left,
            {"expiry_guard":urgent_left,"new_candidate":size//2,"routine":size-urgent_left-size//2},
            [size,size-urgent_left,size-urgent_left-size//2])

    routine_left=size//15
    with store.repository.connect() as connection:
        connection.execute("UPDATE source_discovery_targets SET next_health_check_at=? "
            "WHERE target_identity LIKE ? AND target_identity>=?",
            ((NOW+timedelta(hours=1)).isoformat(),"greenhouse:fixture-routine-%",f"greenhouse:fixture-routine-{routine_left:03}"))
    compare("routine_sparse",NOW,size,urgent_left+size+routine_left,size+routine_left,
            {"expiry_guard":urgent_left,"new_candidate":size-urgent_left-routine_left,"routine":routine_left},
            [size,size-urgent_left,size-urgent_left-size//2])
    compare("cap1",NOW,1,3,1,{"expiry_guard":1},[1])
    cap=2*size//3+1
    odd_routine=min(routine_left,cap-urgent_left-cap//2)
    compare("odd_cap",NOW,cap,urgent_left+cap+routine_left,cap+odd_routine,
            {"expiry_guard":urgent_left,"new_candidate":cap-urgent_left-odd_routine,"routine":odd_routine},
            [cap,cap-urgent_left,cap-urgent_left-cap//2])
    return measurements


def test_ordinary_health_lookahead_is_bounded_with_saturation_rotation(tmp_path, monkeypatch):
    store=SourceDiscoveryStore(SQLiteRepository(tmp_path/"fixture.sqlite"))
    measurements=exercise_health_read_limits(store,monkeypatch)
    assert measurements["urgent_full"][0:2]==(900,315)
    print("Logical queue result bytes (old/new):",measurements)
