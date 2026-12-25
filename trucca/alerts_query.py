"""Truy vấn cảnh báo đang diễn ra (dùng chung cho giao diện và xuất Excel)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, tzinfo
from typing import Any, Literal, get_args
from zoneinfo import ZoneInfo

from sqlalchemy import ColumnElement, Select, Table, and_, case, cast, func, literal, or_, select
from sqlalchemy.dialects.postgresql import INET
from sqlalchemy.engine import Engine

from .db import alerts, occurrences
from .ipaddr import ip_sort_key
from .severity import LABELS as SEVERITY_LABELS
from .severity import LEVELS as SEVERITY_LEVELS
from .severity import RANK as SEVERITY_RANK
from .severity import clean, parse_level
from .timeutil import duration_seconds, format_duration

SortKey = Literal["starts_at", "duration", "alertname", "summary", "owner", "application", "ip", "severity"]
SORT_KEYS: tuple[str, ...] = get_args(SortKey)
# Mặc định: cảnh báo bắt đầu MỚI NHẤT ở trên cùng
DEFAULT_SORT, DEFAULT_ORDER = "starts_at", "desc"
DISPLAY_TIME_FORMAT = "%d/%m/%Y %H:%M:%S"
_DEFAULT_TZ = ZoneInfo("Asia/Ho_Chi_Minh")


@dataclass
class AlertFilter:
    q: str = ""
    application: str = ""
    owner: str = ""
    alertname: str = ""
    severity: str = ""
    sort: str = DEFAULT_SORT
    order: str = DEFAULT_ORDER

    def normalized(self) -> AlertFilter:
        sort = self.sort if self.sort in SORT_KEYS else DEFAULT_SORT
        order = "asc" if self.order == "asc" else "desc"
        return AlertFilter(
            self.q.strip()[:200], self.application.strip(), self.owner.strip(),
            self.alertname.strip(), self.severity.strip(), sort, order,
        )


@dataclass(frozen=True)
class Lookup:
    """Phạm vi tra cứu lịch sử: khoảng [start, end], hoặc một thời điểm (start == end)."""

    start: datetime
    end: datetime
    is_range: bool = False
    started_only: bool = False  # chỉ cảnh báo PHÁT SINH trong khoảng (bỏ cảnh báo bắt đầu từ trước)

    @classmethod
    def at(cls, moment: datetime) -> Lookup:
        return cls(moment, moment)


def _escape_like(s: str) -> str:
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


# Giá trị đặc biệt trong dropdown để lọc các dòng thiếu label
MISSING = "__missing__"


def _apply_filters(stmt: Select, t: Table, f: AlertFilter, held_until_clear: bool = False) -> Select:
    """Bộ lọc + sắp xếp dùng chung cho bảng `alerts` (đang diễn ra) và `alert_occurrences` (lịch sử).

    `held_until_clear`: thời gian tồn tính tới lúc clear (tra cứu theo khoảng) thay vì tới một mốc chung."""
    for col, val in (
        (t.c.application, f.application),
        (t.c.owner, f.owner),
        (t.c.alertname, f.alertname),
    ):
        if val == MISSING:
            stmt = stmt.where(col.is_(None))
        elif val:
            stmt = stmt.where(col == val)
    if f.severity:
        level = parse_level(f.severity)
        if level:
            # severity=warning khớp Warning / WARNING / warning ... (đã chuẩn hoá khi thu thập)
            stmt = stmt.where(t.c.severity_normalized == level)
        elif f.severity == MISSING:
            stmt = stmt.where(t.c.severity.is_(None))
        else:
            # Tương thích ngược: lọc theo giá trị gốc, không phân biệt hoa thường
            stmt = stmt.where(func.lower(func.btrim(t.c.severity)) == clean(f.severity))
    if f.q:
        pat = f"%{_escape_like(f.q)}%"
        stmt = stmt.where(
            or_(
                t.c.alertname.ilike(pat, escape="\\"),
                t.c.summary.ilike(pat, escape="\\"),
                t.c.owner.ilike(pat, escape="\\"),
                t.c.application.ilike(pat, escape="\\"),
                t.c.instance.ilike(pat, escape="\\"),
                t.c.ip.ilike(pat, escape="\\"),
            )
        )
    # Sắp xếp phụ cố định để thứ tự ổn định giữa các lần refresh
    if f.sort == "duration" and held_until_clear:
        held = func.coalesce(t.c.resolved_at, func.now()) - t.c.starts_at
        primary = held.desc() if f.order == "desc" else held.asc()
    elif f.sort == "duration":
        # thời gian tồn giảm dần <=> starts_at tăng dần
        primary = t.c.starts_at.asc() if f.order == "desc" else t.c.starts_at.desc()
    elif f.sort == "starts_at":
        primary = t.c.starts_at.desc() if f.order == "desc" else t.c.starts_at.asc()
    elif f.sort == "severity":
        rank = case(*[(t.c.severity_normalized == lv, literal(r)) for lv, r in SEVERITY_RANK.items()],
                    else_=literal(0))
        primary = rank.desc() if f.order == "desc" else rank.asc()
    else:
        col = cast(t.c.ip, INET) if f.sort == "ip" else t.c[f.sort]  # IP: 10.0.0.9 đứng trước 10.0.0.10
        primary = (col.asc() if f.order == "asc" else col.desc()).nulls_last()
    return stmt.order_by(primary, t.c.starts_at.asc(), t.c.fingerprint)


def fetch_active(engine: Engine, f: AlertFilter) -> list[dict[str, Any]]:
    """Cảnh báo đang diễn ra (bảng alerts)."""
    f = f.normalized()
    stmt = select(
        alerts.c.fingerprint, alerts.c.alertname, alerts.c.summary, alerts.c.severity,
        alerts.c.severity_normalized, alerts.c.owner, alerts.c.application, alerts.c.instance,
        alerts.c.ip, alerts.c.first_seen_at, alerts.c.starts_at, alerts.c.am_state,
    ).where(alerts.c.status == "active")
    with engine.connect() as conn:
        return [dict(r._mapping) for r in conn.execute(_apply_filters(stmt, alerts, f))]


def lookup_condition(lk: Lookup) -> ColumnElement[bool]:
    """Occurrence có diễn ra trong phạm vi tra cứu: bắt đầu <= end và (chưa clear hoặc clear SAU start).

    Với một thời điểm (start == end) đây chính là "đang diễn ra tại lúc đó".
    Bỏ các occurrence bị đóng vì không còn khớp filter cấu hình (giống báo cáo ca)."""
    o = occurrences.c
    return and_(
        o.starts_at <= lk.end,
        o.starts_at >= lk.start if lk.started_only else or_(o.resolved_at.is_(None), o.resolved_at > lk.start),
        or_(o.resolve_source.is_(None), o.resolve_source != "filtered_out"),
    )


def fetch_history(engine: Engine, f: AlertFilter, lk: Lookup) -> list[dict[str, Any]]:
    """Cảnh báo trong phạm vi tra cứu (bảng alert_occurrences) kèm thời điểm clear.

    Tra theo khoảng: thêm `held_until` = thời điểm clear, để thời gian tồn là thời gian tồn thực tế của cảnh báo."""
    f = f.normalized()
    o = occurrences.c
    stmt = select(
        o.fingerprint, o.alertname, o.summary, o.severity, o.severity_normalized, o.owner, o.application,
        o.instance, o.ip, o.starts_at, o.resolved_at, literal(None).label("am_state"),
    ).where(lookup_condition(lk))
    if lk.is_range:
        stmt = stmt.add_columns(o.resolved_at.label("held_until"))
    with engine.connect() as conn:
        return [dict(r._mapping) for r in conn.execute(_apply_filters(stmt, occurrences, f, lk.is_range))]


def held_seconds(r: dict[str, Any], now: datetime) -> float:
    """Thời gian tồn: tới `held_until` nếu có (cảnh báo đã clear khi tra theo khoảng), ngược lại tới `now`."""
    return duration_seconds(r["starts_at"], r.get("held_until"), now)


def format_start(ts: datetime, tz: tzinfo | None) -> str:
    """Thời gian bắt đầu hiển thị: dd/MM/yyyy HH:mm:ss theo timezone cấu hình."""
    return ts.astimezone(tz or _DEFAULT_TZ).strftime(DISPLAY_TIME_FORMAT)


STATUS_LABELS = {"active": "Đang diễn ra", "resolved": "Đã clear"}


def _status_fields(starts_at: datetime, resolved_at: datetime | None, tz: tzinfo | None) -> dict[str, Any]:
    """Trạng thái HIỆN TẠI của một cảnh báo xem ở chế độ lịch sử."""
    if resolved_at is None:
        return {"status": "active", "status_label": STATUS_LABELS["active"], "resolved_at": None,
                "resolved_at_display": "", "resolved_at_dt": None, "total_duration": ""}
    return {"status": "resolved", "status_label": STATUS_LABELS["resolved"], "resolved_at": resolved_at.isoformat(),
            "resolved_at_display": format_start(resolved_at, tz), "resolved_at_dt": resolved_at,
            "total_duration": format_duration(duration_seconds(starts_at, resolved_at, resolved_at))}


def _severity_fields(level: str, raw: str) -> dict[str, str]:
    level = level if level in SEVERITY_LEVELS else "other"
    return {"severity": raw, "severity_level": level, "severity_label": SEVERITY_LABELS[level]}


def _is_new(r: dict[str, Any], new_since: datetime | None) -> bool:
    return new_since is not None and r.get("first_seen_at") is not None and r["first_seen_at"] > new_since


def count_new(rows: list[dict[str, Any]], new_since: datetime | None) -> int:
    """Số cảnh báo TrucCa ghi nhận sau `new_since` (trên dòng thô, trước khi gộp)."""
    return sum(_is_new(r, new_since) for r in rows)


def present_rows(rows: list[dict[str, Any]], now: datetime, missing_text: str,
                 tz: tzinfo | None = None, new_since: datetime | None = None) -> list[dict[str, Any]]:
    """STT đánh theo đúng thứ tự hiển thị (sau lọc + sắp xếp)."""
    out = []
    for i, r in enumerate(rows, 1):
        secs = held_seconds(r, now)
        out.append(
            {
                "stt": i,
                "fingerprint": r["fingerprint"],
                "alertname": r["alertname"],
                "summary": r["summary"] or "",
                "starts_at_display": format_start(r["starts_at"], tz),
                "duration": format_duration(secs),
                "duration_hours": round(secs / 3600, 2),
                "owner": r["owner"] or missing_text,
                "application": r["application"] or missing_text,
                **_severity_fields(r.get("severity_normalized") or "other", r["severity"] or ""),
                "instance": r["instance"] or "",
                "ip": r.get("ip") or "",
                "is_new": _is_new(r, new_since),
                "starts_at": r["starts_at"].isoformat(),
                "starts_at_dt": r["starts_at"],
                **(_status_fields(r["starts_at"], r["resolved_at"], tz) if "resolved_at" in r else {}),
                "silenced": r["am_state"] == "suppressed",
                "count": 1,
            }
        )
    return out


def group_summary(summaries: list[str], instances: list[str], count: int) -> str:
    """Summary hiển thị cho nhóm gộp: '(3) 10.0.0.1:9100 – 10.0.0.3:9100' như mẫu."""
    inst = sorted({i for i in instances if i})
    if count > 1 and inst:
        return f"({count}) {inst[0]} – {inst[-1]}" if len(inst) > 1 else f"({count}) {inst[0]}"
    uniq = sorted({s for s in summaries if s})
    if len(uniq) == 1:
        return uniq[0] if count == 1 else f"({count}) {uniq[0]}"
    return f"({count}) {uniq[0]} …" if uniq else ""


def group_ip(ips: list[str | None]) -> str:
    """IP hiển thị cho nhóm gộp: '10.0.0.1 (+2)' = 10.0.0.1 và 2 IP khác."""
    uniq = sorted({ip for ip in ips if ip}, key=ip_sort_key)
    if not uniq:
        return ""
    return uniq[0] if len(uniq) == 1 else f"{uniq[0]} (+{len(uniq) - 1})"


def group_rows(rows: list[dict[str, Any]], now: datetime, missing_text: str, tz: tzinfo | None = None,
               sort: str = DEFAULT_SORT, order: str = DEFAULT_ORDER,
               new_since: datetime | None = None) -> list[dict[str, Any]]:
    """Gộp các cảnh báo cùng alertname + application.

    Thời gian bắt đầu của nhóm = cảnh báo bắt đầu sớm nhất; "Thời gian tồn" = cảnh báo tồn lâu nhất. Khi sắp xếp theo
    thời gian bắt đầu / thời gian tồn, các nhóm được sắp lại theo giá trị này; các cách sắp xếp khác giữ thứ tự
    dòng đầu tiên của mỗi nhóm. STT đánh lại theo thứ tự hiển thị cuối cùng.
    """
    groups: dict[tuple[str, str | None], list[dict[str, Any]]] = {}
    for r in rows:
        groups.setdefault((r["alertname"], r["application"]), []).append(r)
    out = []
    history = bool(rows) and "resolved_at" in rows[0]
    for (alertname, app), members in groups.items():
        oldest = min(m["starts_at"] for m in members)
        status: dict[str, Any] = {}
        if history:
            # Nhóm còn ít nhất 1 cảnh báo chưa clear -> Đang diễn ra; ngược lại lấy thời điểm clear muộn nhất
            pending = any(m["resolved_at"] is None for m in members)
            status = _status_fields(oldest, None if pending else max(m["resolved_at"] for m in members), tz)
        secs = max(held_seconds(m, now) for m in members)
        owners = sorted({m["owner"] for m in members if m["owner"]})
        sev = sorted({m["severity"] for m in members if m["severity"]})
        level = max((m.get("severity_normalized") or "other" for m in members),
                    key=lambda lv: SEVERITY_RANK.get(lv, 0))
        out.append(
            {
                "stt": 0,
                "fingerprint": members[0]["fingerprint"],
                "alertname": alertname,
                "summary": group_summary([m["summary"] for m in members], [m["instance"] or "" for m in members],
                                         len(members)),
                "starts_at_display": format_start(oldest, tz),
                "duration": format_duration(secs),
                "duration_hours": round(secs / 3600, 2),
                "owner": ", ".join(owners) if owners else missing_text,
                "application": app or missing_text,
                **_severity_fields(level, ", ".join(sev)),
                "instance": "",
                "ip": group_ip([m.get("ip") for m in members]),
                "is_new": any(_is_new(m, new_since) for m in members),
                "held_secs": secs,
                "starts_at": oldest.isoformat(),
                "starts_at_dt": oldest,
                **status,
                "silenced": all(m["am_state"] == "suppressed" for m in members),
                "count": len(members),
            }
        )
    if sort in ("starts_at", "duration"):
        key = "starts_at_dt" if sort == "starts_at" else "held_secs"
        out.sort(key=lambda g: g[key], reverse=order == "desc")
    for i, g in enumerate(out, 1):
        g["stt"] = i
    return out


def severity_counts(rows: list[dict[str, Any]]) -> dict[str, int]:
    """Số cảnh báo theo nhóm mức độ (trên dòng thô, trước khi gộp)."""
    counts = dict.fromkeys(SEVERITY_LEVELS, 0)
    for r in rows:
        lv = r.get("severity_normalized") or "other"
        counts[lv if lv in counts else "other"] += 1
    return counts


_INTERNAL_KEYS = ("starts_at_dt", "resolved_at_dt", "held_secs")


def strip_internal(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Bỏ các trường nội bộ (datetime, số giây thô) trước khi trả JSON."""
    return [{k: v for k, v in r.items() if k not in _INTERNAL_KEYS} for r in rows]


def age_edges(handover_hours: float) -> list[float]:
    """Mốc phân nhóm tuổi cảnh báo (giờ). Ngưỡng bàn giao luôn là một mốc."""
    return sorted({1.0, float(handover_hours), 24.0, 168.0} - {0.0})


def _fmt_hours(h: float) -> str:
    if h >= 24 and h % 24 == 0:
        return f"{int(h // 24)} ngày"
    return f"{h:g}h"


def age_buckets(rows: list[dict[str, Any]], now: datetime, handover_hours: float) -> list[dict[str, Any]]:
    """Đếm cảnh báo theo nhóm tuổi; 'level' dùng để tô màu (0 = mới ... 4 = rất lâu)."""
    edges = age_edges(handover_hours)
    bounds = [0.0, *edges, None]
    buckets = []
    for i in range(len(bounds) - 1):
        lo, hi = bounds[i], bounds[i + 1]
        if lo == 0:
            label = f"Dưới {_fmt_hours(hi)}"
        elif hi is None:
            label = f"Trên {_fmt_hours(lo)}"
        else:
            label = f"{_fmt_hours(lo)} – {_fmt_hours(hi)}"
        buckets.append({"min_hours": lo, "max_hours": hi, "label": label, "count": 0,
                        "level": min(4, round(i * 4 / max(1, len(bounds) - 2))),
                        "over_handover": lo >= handover_hours})
    for r in rows:
        h = held_seconds(r, now) / 3600
        for b in buckets:
            if h >= b["min_hours"] and (b["max_hours"] is None or h < b["max_hours"]):
                b["count"] += 1
                break
    return buckets


def filter_age(rows: list[dict[str, Any]], now: datetime, min_hours: float | None,
               max_hours: float | None) -> list[dict[str, Any]]:
    if min_hours is None and max_hours is None:
        return rows
    out = []
    for r in rows:
        h = held_seconds(r, now) / 3600
        if (min_hours is None or h >= min_hours) and (max_hours is None or h < max_hours):
            out.append(r)
    return out


def filter_options(engine: Engine, lookup: Lookup | None = None) -> dict[str, list[str]]:
    """Giá trị cho các dropdown lọc: từ cảnh báo đang diễn ra, hoặc từ phạm vi tra cứu lịch sử."""
    t, cond = (occurrences, lookup_condition(lookup)) if lookup else (alerts, alerts.c.status == "active")
    out: dict[str, list[str]] = {}
    with engine.connect() as conn:
        present = {r[0] for r in conn.execute(select(t.c.severity_normalized).where(cond).distinct())}
        # Mức độ: luôn là các nhóm chuẩn (critical, warning, other) theo thứ tự cố định
        out["severity"] = [lv for lv in SEVERITY_LEVELS if lv in present]
        for name in ("application", "owner", "alertname"):
            col = t.c[name]
            stmt = select(col, func.count()).where(cond).group_by(col).order_by(col.asc().nulls_last())
            out[name] = [r[0] if r[0] is not None else MISSING for r in conn.execute(stmt)]
    return out
