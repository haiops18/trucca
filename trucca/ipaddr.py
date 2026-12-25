"""IP hệ thống của cảnh báo: lấy địa chỉ IPv4 đầu tiên tìm thấy trong các label cấu hình ở `labels.ip`.

Ví dụ instance "10.0.0.5:9100" -> "10.0.0.5". Các label được thử lần lượt; không label nào có IP -> None.
Quy tắc có 2 bản dùng CHUNG một regex: Python (khi thu thập) và SQL (`refresh_ips`, điền lại dữ liệu đã lưu).
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence

from sqlalchemy import func, null, update
from sqlalchemy.engine import Engine

from .db import alerts, occurrences

_OCTET = "(?:25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])"
# Cú pháp hợp lệ trên cả Python và PostgreSQL. Không nhận một phần của chuỗi số dài hơn (vd 1.2.3.4.5).
IPV4_PATTERN = rf"(?<![0-9.]){_OCTET}(?:\.{_OCTET}){{3}}(?![0-9.])"
_IPV4 = re.compile(IPV4_PATTERN)


def extract_ip(labels: Mapping[str, str], sources: Sequence[str]) -> str | None:
    for name in sources:
        m = _IPV4.search(labels.get(name) or "")
        if m:
            return m.group(0)
    return None


def ip_sort_key(ip: str) -> tuple[int, ...]:
    return tuple(int(p) for p in ip.split("."))


def refresh_ips(engine: Engine, sources: Sequence[str]) -> int:
    """Tính lại cột `ip` của dữ liệu đã lưu theo `labels.ip` hiện hành. Idempotent, chỉ ghi các dòng thay đổi."""
    changed = 0
    with engine.begin() as conn:
        for table in (alerts, occurrences):
            found = [func.substring(table.c.labels[name].astext, IPV4_PATTERN) for name in sources]
            expr = func.coalesce(*found, null())
            stmt = update(table).values(ip=expr).where(table.c.ip.is_distinct_from(expr))
            changed += conn.execute(stmt).rowcount or 0
    return changed
