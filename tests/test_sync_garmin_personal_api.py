from datetime import datetime, timezone

import sync_garmin_personal_api as sync_mod
from sync_garmin_personal_api import ensure_open_conn, is_existing_activity, parse_gmt_second


def test_ensure_open_conn_reconnects_when_closed(monkeypatch):
    class FakeConn:
        def __init__(self, closed=False, broken=False):
            self.closed = closed
            self.broken = broken
            self.close_called = False

        def close(self):
            self.close_called = True

    healthy = FakeConn(closed=False, broken=False)
    assert ensure_open_conn(healthy, "ado") is healthy

    dead = FakeConn(closed=True, broken=True)
    replacement = FakeConn()
    monkeypatch.setattr(sync_mod, "get_conn", lambda schema=None: replacement)
    assert ensure_open_conn(dead, "ado") is replacement
    assert dead.close_called is True


def test_parse_gmt_second_normalizes_garmin_timestamps():
    assert parse_gmt_second("2026-12-29 14:15:26") == datetime(2026, 12, 29, 14, 15, 26, tzinfo=timezone.utc)
    assert parse_gmt_second("2026-12-29T14:15:26.000Z") == datetime(
        2026, 12, 29, 14, 15, 26, tzinfo=timezone.utc
    )
    assert parse_gmt_second(None) is None


def test_is_existing_activity_matches_id_or_watch_start_time():
    existing_ids = {21000000001}
    existing_starts = {datetime(2026, 12, 1, 12, 30, 0, tzinfo=timezone.utc)}

    assert is_existing_activity({"activityId": 21000000001}, existing_ids, existing_starts) is True
    assert (
        is_existing_activity(
            {"activityId": 21999999999, "startTimeGMT": "2026-12-01 12:30:00"},
            existing_ids,
            existing_starts,
        )
        is True
    )
    assert (
        is_existing_activity(
            {"activityId": 21999999999, "startTimeGMT": "2026-12-30 12:30:00"},
            existing_ids,
            existing_starts,
        )
        is False
    )
