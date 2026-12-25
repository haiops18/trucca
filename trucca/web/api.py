"""Endpoint JSON nội bộ cho giao diện (yêu cầu đăng nhập; không dành cho hệ thống ngoài)."""

from __future__ import annotations

import logging
import math
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from .. import __version__
from ..alerts_query import (
    DEFAULT_ORDER,
    DEFAULT_SORT,
    AlertFilter,
    Lookup,
    age_buckets,
    count_new,
    fetch_active,
    fetch_history,
    filter_age,
    filter_options,
    format_start,
    group_rows,
    present_rows,
    severity_counts,
    strip_internal,
)
from ..auth import service as auth
from ..auth.service import AuthError, CurrentUser
from ..config import ConfigError
from ..export_xlsx import build_alerts_xlsx
from ..reports import service as reports
from ..reports.service import ReportError
from ..timeutil import current_shift, finished_shifts_between, utcnow
from .deps import (
    PASSWORD_PAGE,
    SESSION_COOKIE,
    api_admin,
    api_user,
    api_user_ready,
    client_ip,
    set_session_cookie,
    state,
)

log = logging.getLogger(__name__)
router = APIRouter()


def _auth_error(e: AuthError) -> HTTPException:
    return HTTPException(e.status, detail={"code": e.code, "message": e.message})


def _user_json(u: CurrentUser) -> dict[str, Any]:
    return {"id": u.id, "username": u.username, "full_name": u.full_name, "role": u.role,
            "must_change_password": u.must_change_password}


# --------------------------------------------------------------------------- auth


class LoginBody(BaseModel):
    username: str = Field(max_length=64)
    password: str = Field(max_length=256)
    remember: bool = False


@router.post("/auth/login")
def login(body: LoginBody, request: Request) -> JSONResponse:
    st = state(request)
    try:
        token, user = auth.login(st.engine, st.config.auth, body.username, body.password, client_ip(request),
                                 request.headers.get("user-agent"), remember=body.remember)
    except AuthError as e:
        raise _auth_error(e) from e
    resp = JSONResponse({"user": _user_json(user),
                         "redirect": f"{st.base}{PASSWORD_PAGE}" if user.must_change_password else f"{st.base}/"})
    set_session_cookie(resp, token, st.config.auth, st.base or "/", body.remember)
    return resp


@router.post("/auth/logout")
def logout(request: Request, user: CurrentUser = Depends(api_user)) -> JSONResponse:
    st = state(request)
    auth.logout(st.engine, user, client_ip(request))
    resp = JSONResponse({"ok": True, "redirect": f"{st.base}/login"})
    resp.delete_cookie(SESSION_COOKIE, path=st.base or "/")
    return resp


@router.get("/api/me")
def me(user: CurrentUser = Depends(api_user)) -> dict[str, Any]:
    return _user_json(user)


class PasswordBody(BaseModel):
    current_password: str = Field(max_length=256)
    new_password: str = Field(max_length=256)


@router.post("/api/admin/password")
def change_password(body: PasswordBody, request: Request, user: CurrentUser = Depends(api_user)) -> dict[str, Any]:
    """Module Quản trị > Đổi mật khẩu: MỌI người dùng đã đăng nhập đổi mật khẩu của CHÍNH MÌNH
    (yêu cầu mật khẩu hiện tại, kiểm tra độ mạnh; không nhận user_id nên không đổi được của người khác)."""
    return _change_own_password(body, request, user)


@router.post("/api/account/password", deprecated=True)
def change_password_legacy(body: PasswordBody, request: Request, response: Response,
                           user: CurrentUser = Depends(api_user)) -> dict[str, Any]:
    """[Deprecated] Giữ cho client cũ; dùng POST /api/admin/password. Hành vi giống hệt."""
    response.headers["Deprecation"] = "true"
    response.headers["Link"] = f'<{state(request).base}/api/admin/password>; rel="successor-version"'
    return _change_own_password(body, request, user)


def _change_own_password(body: PasswordBody, request: Request, user: CurrentUser) -> dict[str, Any]:
    st = state(request)
    try:
        auth.change_own_password(st.engine, st.config.auth, user, body.current_password, body.new_password,
                                 client_ip(request))
    except AuthError as e:
        raise _auth_error(e) from e
    return {"ok": True, "redirect": f"{st.base}/"}


# --------------------------------------------------------------------------- alerts


def _alert_filter(q: str, application: str, owner: str, alertname: str, severity: str, sort: str,
                  order: str) -> AlertFilter:
    return AlertFilter(q, application, owner, alertname, severity, sort, order)


AT_PARAM = Query("", max_length=40, description="Thời điểm tra cứu (ISO, giờ theo timezone cấu hình). "
                                                "Bỏ trống = cảnh báo đang diễn ra.")


FROM_PARAM = Query("", alias="from", max_length=40, description="Tra theo khoảng: thời điểm bắt đầu.")
TO_PARAM = Query("", alias="to", max_length=40, description="Tra theo khoảng: thời điểm kết thúc (trống = hiện tại).")
STARTED_PARAM = Query(False, description="Tra theo khoảng: chỉ lấy cảnh báo phát sinh trong khoảng.")
MAX_RANGE = timedelta(days=31)


def parse_at(raw: str, tz: Any, now: datetime) -> datetime | None:
    """Tham số `at` -> datetime UTC. Chuỗi không có múi giờ hiểu theo timezone trong config.

    Bỏ trống -> None (xem cảnh báo đang diễn ra). Thời điểm ở tương lai -> lỗi 400."""
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        at = datetime.fromisoformat(raw.replace("Z", "+00:00").replace(" ", "T", 1))
    except ValueError:
        raise HTTPException(400, detail={"code": "invalid_at",
                                         "message": "Thời điểm không hợp lệ (dạng 2026-11-12T08:30)"}) from None
    if at.tzinfo is None:
        at = at.replace(tzinfo=tz)
    at = at.astimezone(UTC)
    if at > now + timedelta(minutes=1):
        raise HTTPException(400, detail={"code": "future_at", "message": "Không thể chọn thời điểm ở tương lai"})
    return at


def _bad_range(message: str, code: str = "invalid_range") -> HTTPException:
    return HTTPException(400, detail={"code": code, "message": message})


def parse_lookup(at: str, start: str, end: str, started_only: bool, tz: Any, now: datetime) -> Lookup | None:
    """Tham số `at` hoặc `from`/`to` -> phạm vi tra cứu; không có tham số nào -> None (đang diễn ra)."""
    moment = parse_at(at, tz, now)
    start_dt, end_dt = parse_at(start, tz, now), parse_at(end, tz, now)
    if start_dt is None and end_dt is None:
        return Lookup.at(moment) if moment else None
    if moment:
        raise _bad_range("Chỉ chọn một trong hai: xem tại một thời điểm hoặc tìm theo khoảng thời gian")
    if start_dt is None:
        raise _bad_range("Chọn thời gian bắt đầu của khoảng cần tìm")
    end_dt = end_dt or now
    if start_dt >= end_dt:
        raise _bad_range("Thời gian bắt đầu phải trước thời gian kết thúc")
    if end_dt - start_dt > MAX_RANGE:
        raise _bad_range(f"Chỉ tìm được tối đa {MAX_RANGE.days} ngày mỗi lần, hãy thu hẹp khoảng thời gian",
                         "range_too_long")
    return Lookup(start_dt, end_dt, is_range=True, started_only=started_only)


def lookup_param(request: Request, at: str = AT_PARAM, start: str = FROM_PARAM, end: str = TO_PARAM,
                 started_only: bool = STARTED_PARAM) -> Lookup | None:
    return parse_lookup(at, start, end, started_only, state(request).config.tz, utcnow())


def _ref_time(lookup: Lookup | None) -> datetime:
    """Mốc tính thời gian tồn: thời điểm đang xem, hoặc hiện tại (đang diễn ra / tra theo khoảng)."""
    return lookup.end if lookup and not lookup.is_range else utcnow()


def _fetch(request: Request, f: AlertFilter, lookup: Lookup | None) -> list[dict[str, Any]]:
    engine = state(request).engine
    return fetch_history(engine, f, lookup) if lookup else fetch_active(engine, f)


def _rows(request: Request, f: AlertFilter, group: bool, min_hours: float | None, max_hours: float | None,
          lookup: Lookup | None = None, with_buckets: bool = False, new_since: datetime | None = None,
          ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """Trả về (dòng hiển thị, nhóm tuổi, số cảnh báo mới kể từ `new_since`).

    Nhóm tuổi tính trên tập đã lọc, TRƯỚC khi lọc theo tuổi.

    `lookup` = None: cảnh báo đang diễn ra; ngược lại là tra cứu lịch sử, kèm trạng thái hiện tại (xem Lookup).
    Dùng chung cho bảng web và Excel, nên Excel xuất đúng thứ tự đang hiển thị.
    """
    st = state(request)
    ref = _ref_time(lookup)
    f = f.normalized()
    raw = _fetch(request, f, lookup)
    buckets = age_buckets(raw, ref, st.config.report.handover_threshold_hours) if with_buckets else []
    raw = filter_age(raw, ref, min_hours, max_hours)
    missing = st.config.display.missing_label_text
    tz = st.config.tz
    rows = (group_rows(raw, ref, missing, tz, f.sort, f.order, new_since) if group
            else present_rows(raw, ref, missing, tz, new_since))
    return rows, buckets, count_new(raw, new_since)


def _severity_counts(request: Request, f: AlertFilter, min_hours: float | None,
                     max_hours: float | None, lookup: Lookup | None = None) -> dict[str, int]:
    """Đếm theo mức độ với các bộ lọc khác đang áp dụng (bỏ qua chính bộ lọc mức độ)."""
    raw = _fetch(request, replace(f.normalized(), severity=""), lookup)
    return severity_counts(filter_age(raw, _ref_time(lookup), min_hours, max_hours))


def _lookup_json(request: Request, lookup: Lookup) -> dict[str, Any]:
    """Thông tin phạm vi đang tra cứu, để giao diện nói rõ người dùng đang xem gì."""
    st = state(request)
    tz = st.config.tz
    since = reports.first_collection_time(st.engine)
    out: dict[str, Any] = {
        # Dữ liệu lịch sử chỉ có từ khi TrucCa bắt đầu thu thập và trong retention_days
        "data_since": since.isoformat() if since else None,
        "data_since_display": format_start(since, tz) if since else "",
        "before_data": since is None or lookup.start < since,
        "retention_days": st.config.retention_days,
    }
    if lookup.is_range:
        out.update({"from": lookup.start.isoformat(), "from_display": format_start(lookup.start, tz),
                    "to": lookup.end.isoformat(), "to_display": format_start(lookup.end, tz),
                    "started_only": lookup.started_only})
    else:
        out.update({"at": lookup.start.isoformat(), "at_display": format_start(lookup.start, tz)})
    return out


@router.get("/api/alerts")
def list_alerts(
    request: Request,
    q: str = Query("", max_length=200),
    application: str = Query("", max_length=500),
    owner: str = Query("", max_length=500),
    alertname: str = Query("", max_length=500),
    severity: str = Query("", max_length=100),
    sort: str = DEFAULT_SORT,
    order: str = DEFAULT_ORDER,
    group: bool = False,
    min_hours: float | None = Query(None, ge=0),
    max_hours: float | None = Query(None, gt=0),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=10, le=1000),
    new_since: datetime | None = Query(None, description="Đếm/đánh dấu cảnh báo ghi nhận sau mốc này "
                                                         "(dùng `data_version` của lần tải trước)."),
    _: CurrentUser = Depends(api_user_ready),
    lookup: Lookup | None = Depends(lookup_param),
) -> dict[str, Any]:
    st = state(request)
    now = utcnow()
    # Đọc TRƯỚC khi truy vấn: cảnh báo ghi vào DB sau mốc này sẽ được báo mới ở lần tải sau, không bị sót
    collector = st.collector.status.as_dict()
    if new_since and new_since.tzinfo is None:
        new_since = new_since.replace(tzinfo=UTC)
    f = _alert_filter(q, application, owner, alertname, severity, sort, order)
    rows, buckets, new_count = _rows(request, f, group, min_hours, max_hours, lookup, with_buckets=True,
                                     new_since=None if lookup else new_since)
    total = len(rows)
    pages = max(1, math.ceil(total / page_size))
    page = min(page, pages)
    items = strip_internal(rows[(page - 1) * page_size: page * page_size])
    out: dict[str, Any] = {
        "mode": "live" if lookup is None else "range" if lookup.is_range else "history",
        "items": items,
        "sort": f.normalized().sort,
        "order": f.normalized().order,
        "severity_counts": _severity_counts(request, f, min_hours, max_hours, lookup),
        "total": total,
        "total_alerts": sum(r["count"] for r in rows),
        "page": page,
        "pages": pages,
        "page_size": page_size,
        "age_buckets": buckets,
        "handover_threshold_hours": st.config.report.handover_threshold_hours,
        "generated_at": now.isoformat(),
        "collector": collector,
        "data_version": collector["last_success_at"],
        "new_count": new_count,
    }
    if lookup:
        out.update(_lookup_json(request, lookup))
    return out


@router.get("/api/alerts/filters")
def alert_filters(request: Request, _: CurrentUser = Depends(api_user_ready),
                  lookup: Lookup | None = Depends(lookup_param)) -> dict[str, list[str]]:
    return filter_options(state(request).engine, lookup)


@router.get("/api/alerts/export.xlsx")
def export_alerts(
    request: Request,
    q: str = Query("", max_length=200),
    application: str = Query("", max_length=500),
    owner: str = Query("", max_length=500),
    alertname: str = Query("", max_length=500),
    severity: str = Query("", max_length=100),
    sort: str = DEFAULT_SORT,
    order: str = DEFAULT_ORDER,
    group: bool = False,
    min_hours: float | None = Query(None, ge=0),
    max_hours: float | None = Query(None, gt=0),
    user: CurrentUser = Depends(api_user_ready),
    lookup: Lookup | None = Depends(lookup_param),
) -> Response:
    st = state(request)
    now = utcnow()
    tz = st.config.tz
    f = _alert_filter(q, application, owner, alertname, severity, sort, order)
    rows, _, _ = _rows(request, f, group, min_hours, max_hours, lookup)
    content = build_alerts_xlsx(rows, now, tz=tz, lookup=lookup)
    if lookup is None:
        filename = f"canh-bao-dang-dien-ra_{now.astimezone(tz):%Y%m%d_%H%M}.xlsx"
    elif lookup.is_range:
        start, end = (t.astimezone(tz).strftime("%Y%m%d_%H%M") for t in (lookup.start, lookup.end))
        filename = f"canh-bao_{start}_den_{end}.xlsx"
    else:
        filename = f"canh-bao-tai-thoi-diem_{lookup.start.astimezone(tz):%Y%m%d_%H%M}.xlsx"
    log.info("alerts_exported", extra={"user": user.username, "rows": len(rows),
                                       "from": lookup.start.isoformat() if lookup else None,
                                       "to": lookup.end.isoformat() if lookup else None})
    return Response(
        content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store"},
    )


@router.get("/api/status")
def status(request: Request, _: CurrentUser = Depends(api_user_ready)) -> dict[str, Any]:
    st = state(request)
    cfg = st.config
    now = utcnow()
    cur = current_shift(cfg.shifts, now, cfg.tz)
    finished = finished_shifts_between(cfg.shifts, now - timedelta(days=2), now, cfg.tz)
    prev = finished[-1] if finished else None
    return {
        "version": __version__,
        "server_time": now.isoformat(),
        "timezone": cfg.timezone,
        "refresh_seconds": cfg.display.refresh_seconds,
        "group_default": cfg.display.group_same_alert,
        "page_size": cfg.display.page_size,
        "collector": st.collector.status.as_dict(),
        "poll_interval_seconds": cfg.alertmanager.poll_interval_seconds,
        "shifts": [{"name": s.name, "label": s.label} for s in cfg.shifts],
        "current_shift": {"name": cur.name, "date": cur.report_date.isoformat()} if cur else None,
        "previous_shift": {"name": prev.name, "start": prev.start.isoformat(), "end": prev.end.isoformat()}
        if prev else None,
    }


# --------------------------------------------------------------------------- reports


def _check_date(d: date) -> None:
    today = utcnow().date()
    if d > today + timedelta(days=1) or d < today - timedelta(days=3650):
        raise HTTPException(400, detail={"code": "bad_date", "message": "Ngày báo cáo không hợp lệ"})


def _safe_pdf_path(output_dir: str, stored: str | None) -> Path | None:
    """Chỉ phục vụ file PDF nằm trong output_dir."""
    if not stored:
        return None
    path = Path(stored).resolve()
    if Path(output_dir).resolve() not in path.parents or not path.is_file():
        return None
    return path


def _pdf_response(content: bytes | None, path: Path | None, filename: str, inline: bool) -> Response:
    disp = "inline" if inline else "attachment"
    headers = {"Content-Disposition": f'{disp}; filename="{filename}"', "Cache-Control": "no-store"}
    if path is not None:
        return FileResponse(path, media_type="application/pdf", headers=headers)
    return Response(content, media_type="application/pdf", headers=headers)


@router.get("/api/reports/shift")
def shift_report(
    request: Request,
    date_: date = Query(alias="date"),
    shift: str = Query(max_length=32),
    format: Literal["html", "pdf", "json"] = "html",
    download: bool = False,
    user: CurrentUser = Depends(api_user_ready),
) -> Response:
    st = state(request)
    _check_date(date_)
    try:
        payload = reports.get_report(st.engine, st.config, date_, shift)
        window = reports.resolve_window(st.config, date_, shift)
    except ReportError as e:
        raise HTTPException(404, detail={"code": "no_shift", "message": str(e)}) from e
    if format == "json":
        return JSONResponse(payload)
    if format == "html":
        return HTMLResponse(st.renderer.render_html(payload, font_base=f"{st.base}/static/fonts"), headers={
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; img-src data:; "
                                       "font-src 'self'; frame-ancestors 'self'",
            "Cache-Control": "no-store",
        })
    filename = reports.pdf_filename(window)
    snap = reports.get_snapshot(st.engine, date_, shift)
    stored = _safe_pdf_path(st.config.report.output_dir, snap["pdf_path"] if snap else None)
    if stored is not None:
        return _pdf_response(None, stored, filename, not download)
    try:
        content = st.renderer.render_pdf(payload)
    except Exception as e:
        log.exception("report_pdf_failed", extra={"shift": shift, "date": str(date_)})
        raise HTTPException(500, detail={"code": "pdf_failed",
                                         "message": "Không sinh được file PDF. Xem log để biết chi tiết."}) from e
    log.info("report_pdf_rendered", extra={"user": user.username, "shift": shift, "date": str(date_)})
    return _pdf_response(content, None, filename, not download)


@router.get("/api/reports")
def list_reports(request: Request, _: CurrentUser = Depends(api_user_ready)) -> list[dict[str, Any]]:
    st = state(request)
    out = []
    for r in reports.list_snapshots(st.engine):
        out.append({
            "id": r["id"],
            "date": r["report_date"].isoformat(),
            "shift": r["shift_name"],
            "totals": r["totals"],
            "has_pdf": _safe_pdf_path(st.config.report.output_dir, r["pdf_path"]) is not None,
            "generated_at": r["generated_at"].isoformat(),
        })
    return out


class GenerateBody(BaseModel):
    date: date
    shift: str = Field(max_length=32)


@router.post("/api/reports/shift/generate")
def generate_report(body: GenerateBody, request: Request, user: CurrentUser = Depends(api_admin)) -> dict[str, Any]:
    st = state(request)
    _check_date(body.date)
    try:
        window = reports.resolve_window(st.config, body.date, body.shift)
    except ReportError as e:
        raise HTTPException(404, detail={"code": "no_shift", "message": str(e)}) from e
    if not window.is_finished(utcnow()):
        raise HTTPException(409, detail={"code": "shift_running",
                                         "message": "Ca chưa kết thúc, chưa thể chốt báo cáo"})
    payload = reports.finalize_shift(st.engine, st.config, window, generate_pdf=True, renderer=st.renderer,
                                     force=True)
    auth.record(st.engine, user, "report.generate", target=f"{body.shift} {body.date}", ip=client_ip(request))
    snap = reports.get_snapshot(st.engine, body.date, body.shift)
    return {"ok": True, "has_pdf": bool(snap and snap["pdf_path"]), "totals": payload["totals"] if payload else None}


# --------------------------------------------------------------------------- admin


def _user_row(r: dict[str, Any]) -> dict[str, Any]:
    now = utcnow()
    return {
        "id": r["id"], "username": r["username"], "full_name": r["full_name"], "role": r["role"],
        "is_active": r["is_active"], "must_change_password": r["must_change_password"],
        "locked": bool(r["locked_until"] and r["locked_until"] > now),
        "created_at": r["created_at"].isoformat() if r["created_at"] else None,
        "last_login_at": r["last_login_at"].isoformat() if r["last_login_at"] else None,
    }


@router.get("/api/admin/users")
def admin_list_users(request: Request, _: CurrentUser = Depends(api_admin)) -> list[dict[str, Any]]:
    return [_user_row(r) for r in auth.list_users(state(request).engine)]


class CreateUserBody(BaseModel):
    username: str = Field(max_length=64)
    full_name: str = Field("", max_length=200)
    role: Literal["viewer", "admin"] = "viewer"
    password: str = Field(max_length=256)


@router.post("/api/admin/users", status_code=201)
def admin_create_user(body: CreateUserBody, request: Request, user: CurrentUser = Depends(api_admin)) -> dict[str, Any]:
    st = state(request)
    try:
        row = auth.create_user(st.engine, st.config.auth, user, body.username, body.full_name, body.role,
                               body.password, client_ip(request))
    except AuthError as e:
        raise _auth_error(e) from e
    return _user_row(row)


class UpdateUserBody(BaseModel):
    full_name: str | None = Field(None, max_length=200)
    role: Literal["viewer", "admin"] | None = None
    is_active: bool | None = None
    unlock: bool = False


@router.patch("/api/admin/users/{user_id}")
def admin_update_user(user_id: int, body: UpdateUserBody, request: Request,
                      user: CurrentUser = Depends(api_admin)) -> dict[str, Any]:
    st = state(request)
    try:
        row = auth.update_user(st.engine, user, user_id, full_name=body.full_name, role=body.role,
                               is_active=body.is_active, unlock=body.unlock, ip=client_ip(request))
    except AuthError as e:
        raise _auth_error(e) from e
    return _user_row(row)


class ResetPasswordBody(BaseModel):
    new_password: str = Field(max_length=256)


@router.post("/api/admin/users/{user_id}/reset-password")
def admin_reset_password(user_id: int, body: ResetPasswordBody, request: Request,
                         user: CurrentUser = Depends(api_admin)) -> dict[str, Any]:
    st = state(request)
    try:
        auth.reset_password(st.engine, st.config.auth, user, user_id, body.new_password, client_ip(request))
    except AuthError as e:
        raise _auth_error(e) from e
    return {"ok": True}


@router.delete("/api/admin/users/{user_id}")
def admin_delete_user(user_id: int, request: Request, user: CurrentUser = Depends(api_admin)) -> dict[str, Any]:
    st = state(request)
    try:
        auth.delete_user(st.engine, user, user_id, client_ip(request))
    except AuthError as e:
        raise _auth_error(e) from e
    return {"ok": True}


@router.get("/api/admin/system")
def admin_system(request: Request, _: CurrentUser = Depends(api_admin)) -> dict[str, Any]:
    st = state(request)
    jobs = []
    for j in st.scheduler.get_jobs():
        nrt: datetime | None = getattr(j, "next_run_time", None)
        jobs.append({"id": j.id, "next_run_time": nrt.isoformat() if nrt else None})
    return {
        "version": __version__,
        "config_path": str(st.cfgm.path),
        "config": st.config.redacted(),
        "last_reload_error": st.cfgm.last_reload_error,
        "collector": st.collector.status.as_dict(),
        "jobs": jobs,
    }


@router.post("/api/admin/config/reload")
def admin_reload(request: Request, user: CurrentUser = Depends(api_admin)) -> dict[str, Any]:
    st = state(request)
    try:
        st.cfgm.reload()
    except ConfigError as e:
        auth.record(st.engine, user, "config.reload_failed", ip=client_ip(request))
        raise HTTPException(400, detail={"code": "config_invalid", "message": str(e)}) from e
    auth.record(st.engine, user, "config.reload", ip=client_ip(request))
    return {"ok": True, "message": "Đã nạp lại cấu hình"}


@router.get("/api/admin/audit")
def admin_audit(request: Request, _: CurrentUser = Depends(api_admin)) -> list[dict[str, Any]]:
    rows = auth.list_audit(state(request).engine)
    return [
        {"id": r["id"], "username": r["username"], "action": r["action"], "target": r["target"],
         "detail": r["detail"], "ip": r["ip"], "created_at": r["created_at"].isoformat()}
        for r in rows
    ]
