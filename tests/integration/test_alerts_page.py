"""Trang cảnh báo trên trình duyệt thật: tự làm mới không bị đứng, cảnh báo mới, tra cứu theo khoảng, IP."""

import json
import re
import socket
import threading
import time
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

import pytest
import uvicorn
from sqlalchemy import delete

from trucca.db import alerts, occurrences

from .conftest import NOW, PASSWORD
from .test_ip_and_new import _poll

expect = pytest.importorskip("playwright.sync_api").expect
IS_LIST = re.compile(r"/api/alerts\?")


@pytest.fixture(scope="module")
def server(app_client, users):
    app, _ = app_client
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    # App đã khởi động trong app_client -> không chạy lại lifespan
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, lifespan="off", log_config=None))
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    deadline = time.monotonic() + 10
    while not srv.started and time.monotonic() < deadline:
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    srv.should_exit = True
    t.join(10)


@pytest.fixture(scope="module")
def browser():
    from playwright.sync_api import Error, sync_playwright

    with sync_playwright() as p:
        try:
            b = p.chromium.launch()
        except Error as e:
            pytest.skip(f"không chạy được Chromium: {str(e).splitlines()[0]}")
        yield b
        b.close()


@pytest.fixture(scope="module")
def auth_state(browser, server):
    ctx = browser.new_context()
    r = ctx.request.post(f"{server}/auth/login", data={"username": "it.viewer", "password": PASSWORD})
    assert r.ok
    state = ctx.storage_state()
    ctx.close()
    return state


@pytest.fixture()
def data(engine, app_client):
    def clean():
        with engine.begin() as c:
            for t in (alerts, occurrences):
                c.execute(delete(t).where(t.c.fingerprint.like("ip-%")))
    clean()
    status = app_client[0].state.trucca.collector.status
    before = status.last_success_at
    _poll(engine, {"ip-a": {"instance": "10.0.0.10:9100"}, "ip-b": {}})
    status.last_success_at = NOW
    yield status
    status.last_success_at = before
    clean()


@pytest.fixture()
def page(browser, server, auth_state, data):
    ctx = browser.new_context(storage_state=auth_state, base_url=server, timezone_id="America/New_York")
    pg = ctx.new_page()
    pg.set_default_timeout(10_000)
    pg.errors = []
    pg.on("pageerror", lambda e: pg.errors.append(str(e)))

    def fast_status(route):
        body = {**route.fetch().json(), "refresh_seconds": 1}
        route.fulfill(status=200, content_type="application/json", body=json.dumps(body))

    pg.route("**/api/status", fast_status)
    yield pg
    assert pg.errors == []
    ctx.close()


def test_auto_refresh_shows_new_alert(page, engine, data):
    page.goto("/")
    row = page.locator("#rows tr", has_text="Alert ip-a")
    expect(row.locator("td.ip")).to_have_text("10.0.0.10")
    expect(page.locator("#rows tr", has_text="Alert ip-b").locator("td.ip")).to_have_text("–")
    expect(page.locator("#new-notice")).to_be_hidden()
    later = NOW + timedelta(seconds=30)
    _poll(engine, {"ip-a": {"instance": "10.0.0.10:9100"}, "ip-b": {}, "ip-new": {"instance": "10.0.0.3:1"}}, now=later)
    data.last_success_at = later
    # Không thao tác gì: cảnh báo mới tự xuất hiện, được đánh dấu và báo số lượng
    expect(page.locator("#rows tr.is-new", has_text="Alert ip-new")).to_be_visible()
    expect(page.locator("#new-notice")).to_contain_text("1 cảnh báo mới")
    assert page.title().startswith("(1) ")
    page.locator("#new-notice").click()
    expect(page.locator("#new-notice")).to_be_hidden()


def test_first_request_hanging_does_not_freeze(page):
    seen = []

    def handler(route):
        seen.append(1)
        if len(seen) > 1:  # lần đầu: không bao giờ trả lời
            route.continue_()

    page.route(IS_LIST, handler)
    page.clock.install()
    page.goto("/")
    page.wait_for_function("document.querySelectorAll('#rows .skeleton').length > 0")
    page.clock.fast_forward(31_000)
    expect(page.locator("#load-banner")).to_contain_text("phản hồi quá lâu")
    expect(page.locator("#load-banner")).to_contain_text("Tự thử lại sau")
    page.clock.run_for(6_000)
    expect(page.locator("#rows")).to_contain_text("Alert ip-a")
    expect(page.locator("#load-banner")).to_be_hidden()


def test_slow_server_still_updates(page):
    done = []

    def slow(route):
        time.sleep(1.5)  # chậm hơn chu kỳ làm mới (1 giây)
        route.continue_()

    page.route(IS_LIST, slow)
    page.on("requestfailed", lambda r: done.append("failed") if IS_LIST.search(r.url) else None)
    page.on("requestfinished", lambda r: done.append("ok") if IS_LIST.search(r.url) else None)
    page.goto("/")
    page.wait_for_timeout(9_000)
    assert done.count("ok") >= 3 and "failed" not in done


def test_recovers_after_server_errors_and_reports_stale(page):
    broken = {"on": False}
    page.route(IS_LIST, lambda r: r.fulfill(status=503, body="x") if broken["on"] else r.continue_())
    page.goto("/")
    expect(page.locator("#rows")).to_contain_text("Alert ip-a")
    broken["on"] = True
    expect(page.locator("#load-banner")).to_contain_text("Đang hiển thị dữ liệu lúc")
    expect(page.locator("#rows")).to_contain_text("Alert ip-a")  # giữ dữ liệu cũ
    broken["on"] = False
    expect(page.locator("#load-banner")).to_be_hidden()


def test_range_search_and_back_to_live(page):
    page.goto("/")
    page.get_by_role("radio", name="Trong khoảng thời gian").check()
    expect(page.locator("#history-title")).to_contain_text("Đang xem cảnh báo cũ từ")
    expect(page.locator("#rows tr", has_text="Alert ip-a").locator("td.status")).to_contain_text("Đang diễn ra")
    # Trình duyệt ở múi giờ khác: khoảng thời gian vẫn theo giờ hệ thống (24 giờ gần nhất)
    q = parse_qs(urlparse(page.url).query)
    local = NOW.astimezone(__import__("zoneinfo").ZoneInfo("Asia/Ho_Chi_Minh"))
    assert q["to"][0][:10] in {f"{local:%Y-%m-%d}", f"{local + timedelta(minutes=30):%Y-%m-%d}"}
    expect(page.locator("#refresh-sel")).to_be_disabled()
    page.get_by_label("Chỉ cảnh báo phát sinh trong khoảng").check()
    expect(page.locator("#count-label")).to_contain_text("phát sinh trong khoảng")
    assert "from=" in page.locator("#export-btn").get_attribute("href")
    # Khoảng sai: báo lỗi tại chỗ
    page.locator("#f-from").fill("2026-01-02T00:00")
    page.locator("#f-to").fill("2026-01-01T00:00")
    page.get_by_role("button", name="Tìm", exact=True).click()
    expect(page.locator("#range-error")).to_contain_text("phải trước")
    page.get_by_role("button", name="Về hiện tại").click()
    expect(page.locator("#history-banner")).to_be_hidden()
    expect(page.locator("#refresh-sel")).to_be_enabled()
    assert "from=" not in page.url
