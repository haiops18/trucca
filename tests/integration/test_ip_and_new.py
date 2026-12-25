"""Cột ip (thu thập, điền lại dữ liệu cũ, tìm/sắp xếp) và đánh dấu cảnh báo mới."""

from datetime import timedelta

import pytest
from sqlalchemy import delete, select, update

from trucca.collector import apply_plan, load_known, normalize_alert, plan_reconcile
from trucca.config import LabelsConfig
from trucca.db import alerts, occurrences
from trucca.ipaddr import extract_ip, refresh_ips

from .conftest import NOW

SOURCES = LabelsConfig().ip
LABELS = {
    "ip-a": {"instance": "10.0.0.10:9100"},
    "ip-b": {"instance": "10.0.0.9:9100_app"},
    "ip-c": {"app_ip": "10.0.0.77"},
    "ip-d": {"instance": "https://example.vn/"},
    "ip-e": {"instance": "1.2.3.4.5"},
}


def _poll(engine, labels, now=NOW):
    """Một lần thu thập thật: chuẩn hoá -> reconcile -> ghi DB."""
    fetched = [normalize_alert({"fingerprint": fp, "labels": {"alertname": f"Alert {fp}", **lb},
                                "startsAt": (NOW - timedelta(hours=1)).isoformat()}, LabelsConfig())
               for fp, lb in labels.items()]
    known = {fp: k for fp, k in load_known(engine).items() if fp.startswith("ip-")}
    apply_plan(engine, plan_reconcile(fetched, set(), known, now, 2), now)


def _ips(engine, table=alerts):
    with engine.connect() as c:
        return dict(c.execute(select(table.c.fingerprint, table.c.ip).where(table.c.fingerprint.like("ip-%"))).all())


@pytest.fixture()
def collected(engine):
    def clean():
        with engine.begin() as c:
            for t in (alerts, occurrences):
                c.execute(delete(t).where(t.c.fingerprint.like("ip-%")))
    clean()
    _poll(engine, LABELS)
    yield
    clean()


EXPECTED = {"ip-a": "10.0.0.10", "ip-b": "10.0.0.9", "ip-c": "10.0.0.77", "ip-d": None, "ip-e": None}


def test_collector_stores_ip_and_updates_on_change(engine, collected):
    assert _ips(engine) == _ips(engine, occurrences) == EXPECTED
    _poll(engine, {**LABELS, "ip-d": {"instance": "10.9.9.9:80"}})
    assert _ips(engine)["ip-d"] == _ips(engine, occurrences)["ip-d"] == "10.9.9.9"


def test_refresh_fills_old_rows_same_as_python(engine, collected):
    with engine.begin() as c:
        for t in (alerts, occurrences):
            c.execute(update(t).where(t.c.fingerprint.like("ip-%")).values(ip=None))
    assert refresh_ips(engine, SOURCES) == 6
    assert _ips(engine) == {fp: extract_ip(lb, SOURCES) for fp, lb in LABELS.items()} == EXPECTED
    assert refresh_ips(engine, SOURCES) == 0  # chạy lại không ghi thêm
    refresh_ips(engine, [])
    assert set(_ips(engine).values()) == {None}


def _items(sess, **params):
    r = sess.get("/api/alerts", params={"page_size": 1000, **params})
    assert r.status_code == 200, r.text
    return r.json()


def test_api_search_and_numeric_sort(viewer, collected):
    assert [i["fingerprint"] for i in _items(viewer, q="10.0.0.77")["items"]] == ["ip-c"]
    ips = [i["ip"] for i in _items(viewer, q="Alert ip-", sort="ip", order="asc")["items"]]
    assert ips == ["10.0.0.9", "10.0.0.10", "10.0.0.77", "", ""]  # theo số; không có IP nằm cuối


def test_new_since_marks_only_later_alerts(engine, viewer, collected):
    later = NOW + timedelta(seconds=30)
    _poll(engine, {**LABELS, "ip-new": {"instance": "10.0.0.1:1"}}, now=later)
    data = _items(viewer, q="Alert ip-", new_since=NOW.isoformat())
    assert data["new_count"] == 1 and [i["fingerprint"] for i in data["items"] if i["is_new"]] == ["ip-new"]
    assert _items(viewer, q="Alert ip-", new_since=later.isoformat())["new_count"] == 0
    assert _items(viewer, q="Alert ip-")["new_count"] == 0


def test_status_has_previous_shift(viewer):
    prev = viewer.get("/api/status").json()["previous_shift"]
    assert prev["name"] in ("CA_1", "CA_2") and prev["start"] < prev["end"]
