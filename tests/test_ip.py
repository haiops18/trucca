"""IP hệ thống: trích từ label, hiển thị khi gộp nhóm."""

import pytest

from trucca.alerts_query import group_ip
from trucca.collector import normalize_alert
from trucca.config import LabelsConfig, load_config
from trucca.ipaddr import extract_ip

SOURCES = LabelsConfig().ip


@pytest.mark.parametrize("value,expected", [
    ("10.0.0.5:9100", "10.0.0.5"),
    ("10.0.0.5", "10.0.0.5"),
    ("10.0.0.1:9100_app_test", "10.0.0.1"),
    ("redis://10.0.0.2:6379", "10.0.0.2"),
    ("https://portal.example.vn/", None),
    ("999.1.1.1:80", None),
    ("1.2.3.4.5", None),
    ("", None),
])
def test_extract_from_instance(value, expected):
    assert extract_ip({"instance": value}, SOURCES) == expected


def test_label_priority_and_fallback():
    assert extract_ip({"app_ip": "10.0.0.2", "instance": "10.0.0.1:80"}, SOURCES) == "10.0.0.1"
    assert extract_ip({"app_ip": "10.0.0.2", "instance": "host-a"}, SOURCES) == "10.0.0.2"
    assert extract_ip({"backend_ip": "10.0.0.3"}, SOURCES) == "10.0.0.3"
    # Label ngoài danh sách (vd IP máy chủ NFS) không bị nhận nhầm
    assert extract_ip({"device": "10.0.0.9:/export"}, SOURCES) is None


def test_sources_are_configurable(tmp_path):
    p = tmp_path / "c.yml"
    p.write_text("labels:\n  ip: [host_ip]\n", encoding="utf-8")
    cfg = load_config(p, env={})
    raw = {"fingerprint": "f", "labels": {"alertname": "A", "host_ip": "10.1.1.1", "instance": "10.0.0.1:1"},
           "startsAt": "2026-11-12T01:00:00Z"}
    assert normalize_alert(raw, cfg.labels).ip == "10.1.1.1"
    assert normalize_alert(raw, LabelsConfig()).ip == "10.0.0.1"


def test_group_ip():
    assert group_ip([None, None]) == ""
    assert group_ip(["10.0.0.5", None, "10.0.0.5"]) == "10.0.0.5"
    assert group_ip(["10.0.0.10", "10.0.0.9", "10.0.1.1"]) == "10.0.0.9 (+2)"  # so theo số, không theo chữ
