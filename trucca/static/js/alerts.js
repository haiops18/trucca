// Trang cảnh báo: đang diễn ra (tự làm mới) và tra cứu cảnh báo cũ; lọc, sắp xếp, phân trang, xuất Excel.
(function () {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const FILTER_KEYS = ["q", "application", "owner", "alertname", "severity"];
  const LABELS = { q: "Tìm", application: "Hệ thống", owner: "Người xử lý", alertname: "Tên cảnh báo", severity: "Mức độ" };
  const MISSING = "__missing__";
  const MISSING_TEXT = "(chưa gán)";
  // Mức độ đã chuẩn hoá phía server (không phân biệt hoa thường): critical | warning | other
  const SEV_LABELS = { critical: "Critical", warning: "Warning", other: "Khác" };
  const SEV_ORDER = ["critical", "warning", "other"];
  // Mặc định: cảnh báo bắt đầu mới nhất ở trên cùng
  const DEFAULT_SORT = "starts_at", DEFAULT_ORDER = "desc";
  const DESC_FIRST = new Set(["starts_at", "duration", "severity"]);
  const REQUEST_TIMEOUT = 30000; // ms
  const NEW_HIGHLIGHT = 120000; // ms: cảnh báo mới được tô nổi trong 2 phút
  // Date -> giá trị cho <input type="datetime-local" step="1">, theo timezone của hệ thống (server hiểu giá trị này
  // theo timezone cấu hình), không phụ thuộc múi giờ của máy đang mở trang.
  let timeZone = "Asia/Ho_Chi_Minh";
  const toInputValue = (d) => new Intl.DateTimeFormat("sv-SE", {
    timeZone, year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit",
  }).format(d).replace(" ", "T");
  const hoursAgo = (h) => toInputValue(new Date(Date.now() - h * 3600 * 1000));
  const withSeconds = (v) => (v && v.length === 16 ? v + ":00" : v);

  const state = {
    q: "", application: "", owner: "", alertname: "", severity: "",
    min_hours: null, max_hours: null, group: false,
    // Tra cứu lịch sử: `at` = tại một thời điểm; `from`/`to` = trong khoảng. Cả hai trống = đang diễn ra.
    at: "", from: "", to: "", started_only: false,
    sort: DEFAULT_SORT, order: DEFAULT_ORDER, page: 1, page_size: 50,
  };
  let refreshSeconds = 30;
  let timer = null;
  let inflight = null;
  let buckets = [];
  let firstLoad = true;
  let pollSeconds = 30;
  let previousShift = null;
  let failures = 0; // số lần tải lỗi liên tiếp
  let lastSuccess = Date.now(); // lần gần nhất có dữ liệu mới trên màn hình
  let dataVersion = null; // mốc dữ liệu đã thấy, để server biết cảnh báo nào là mới
  const newSeen = new Map(); // khoá cảnh báo -> thời điểm bắt đầu tô nổi
  let unseen = 0;
  const pageTitle = document.title;

  // ---------- URL <-> state (giữ bộ lọc khi tải lại / chia sẻ link) ----------
  function readUrl() {
    const p = new URLSearchParams(location.search);
    FILTER_KEYS.forEach((k) => { if (p.has(k)) state[k] = p.get(k); });
    ["min_hours", "max_hours"].forEach((k) => { if (p.has(k) && p.get(k) !== "") state[k] = Number(p.get(k)); });
    if (p.has("group")) state.group = p.get("group") === "1";
    if (p.has("from")) {
      state.from = p.get("from"); state.to = p.get("to") || "";
      state.started_only = p.get("started_only") === "true";
    } else if (p.has("at")) state.at = p.get("at");
    if (p.has("sort")) state.sort = p.get("sort");
    if (p.has("order")) state.order = p.get("order") === "asc" ? "asc" : "desc";
    if (p.has("page")) state.page = Math.max(1, parseInt(p.get("page"), 10) || 1);
    if (p.has("page_size")) state.page_size = parseInt(p.get("page_size"), 10) || 50;
  }

  const mode = () => (state.from ? "range" : state.at ? "at" : "live");
  const isHistory = () => mode() !== "live";

  function timeParams() {
    if (mode() === "at") return [["at", state.at]];
    if (mode() !== "range") return [];
    const out = [["from", state.from]];
    if (state.to) out.push(["to", state.to]);
    if (state.started_only) out.push(["started_only", "true"]);
    return out;
  }

  function queryString(forExport) {
    const p = new URLSearchParams();
    FILTER_KEYS.forEach((k) => { if (state[k]) p.set(k, state[k]); });
    if (state.min_hours != null) p.set("min_hours", state.min_hours);
    if (state.max_hours != null) p.set("max_hours", state.max_hours);
    if (state.group) p.set("group", forExport ? "true" : "1");
    timeParams().forEach(([k, v]) => p.set(k, v));
    p.set("sort", state.sort); p.set("order", state.order);
    if (!forExport) { p.set("page", state.page); p.set("page_size", state.page_size); }
    return p.toString();
  }

  function writeUrl() {
    history.replaceState(null, "", location.pathname + "?" + queryString(false));
    $("export-btn").href = TC.base + "/api/alerts/export.xlsx?" + queryString(true);
  }

  // ---------- Hiển thị ----------
  function levelFor(hours) {
    for (const b of buckets) {
      if (hours >= b.min_hours && (b.max_hours == null || hours < b.max_hours)) return b.level;
    }
    return 0;
  }

  function cell(value, cls, label) {
    const missing = value === MISSING_TEXT;
    return '<td class="' + (cls || "") + (missing ? " missing" : "") + '"' + (label ? ' data-label="' + label + '"' : "") + ">" + TC.esc(value) + "</td>";
  }

  function renderRows(items) {
    const tbody = $("rows");
    if (!items.length) { tbody.innerHTML = ""; return; }
    tbody.innerHTML = items.map((r) => {
      const lvl = levelFor(r.duration_hours);
      const multi = r.count > 1 ? '<span class="multi" title="' + r.count + ' cảnh báo được gộp">×' + r.count + "</span>" : "";
      const silenced = r.silenced ? '<span class="tag" title="Đang bị silence/inhibit trong Alertmanager">silenced</span>' : "";
      const sev = sevBadge(r);
      const fresh = newSeen.has(alertKey(r));
      const freshTag = fresh ? '<span class="tag tag-new">Mới</span>' : "";
      return '<tr class="lvl-' + lvl + (fresh ? " is-new" : "") + '">' +
        "<td>" + r.stt + "</td>" +
        '<td class="name">' + TC.esc(r.alertname) + multi + silenced + freshTag + sev + "</td>" +
        '<td class="sum">' + TC.esc(r.summary) + "</td>" +
        '<td class="start" data-label="Bắt đầu"><time datetime="' + TC.esc(r.starts_at) + '">' + TC.esc(r.starts_at_display) + "</time></td>" +
        '<td class="dur" data-label="Thời gian tồn">' + TC.esc(r.duration) + "</td>" +
        cell(r.owner, "", "Người xử lý") + cell(r.application, "", "Hệ thống") + ipCell(r) + statusCell(r) + "</tr>";
    }).join("");
  }

  const cols = () => (isHistory() ? 9 : 8);

  const alertKey = (r) => r.fingerprint + "|" + r.starts_at;

  function ipCell(r) {
    const title = r.instance ? ' title="instance: ' + TC.esc(r.instance) + '"' : "";
    return '<td class="ip' + (r.ip ? "" : " missing") + '" data-label="IP hệ thống"' + title + ">" + TC.esc(r.ip || "–") + "</td>";
  }

  function statusCell(r) {
    if (!isHistory()) return "";
    if (r.status === "resolved") {
      return '<td class="status" data-label="Trạng thái"><span class="st st-resolved">Đã clear</span><small>lúc ' +
        TC.esc(r.resolved_at_display) + (mode() === "at" ? ", tồn " + TC.esc(r.total_duration) : "") + "</small></td>";
    }
    return '<td class="status" data-label="Trạng thái"><span class="st st-active">Đang diễn ra</span><small>chưa clear tới nay</small></td>';
  }

  function renderMode(data) {
    const hist = data.mode !== "live";
    const range = data.mode === "range";
    $("th-status").hidden = !hist;
    $("history-banner").hidden = !hist;
    // Dữ liệu lịch sử không cần tự làm mới; nói rõ trên màn hình để không nhầm với danh sách đang diễn ra
    $("refresh-sel").disabled = hist;
    $("refresh-sel").title = hist ? "Không tự làm mới khi xem cảnh báo cũ" : "";
    if (!hist) { $("count-label").textContent = "cảnh báo đang diễn ra"; return; }
    $("count-label").textContent = range
      ? (data.started_only ? "cảnh báo phát sinh trong khoảng đã chọn" : "cảnh báo có diễn ra trong khoảng đã chọn")
      : "cảnh báo đang diễn ra tại " + data.at_display;
    $("history-title").textContent = range
      ? "Đang xem cảnh báo cũ từ " + data.from_display + " đến " + data.to_display
      : "Đang xem cảnh báo cũ tại thời điểm " + data.at_display;
    let note = range
      ? "Thời gian tồn tính tới lúc clear, hoặc tới bây giờ nếu chưa clear."
      : "Thời gian tồn tính tới thời điểm đã chọn; cột Trạng thái là tình trạng hiện giờ.";
    if (data.before_data) {
      note = data.data_since_display
        ? "TrucCa chỉ có dữ liệu từ " + data.data_since_display + " (giữ " + data.retention_days + " ngày), kết quả có thể thiếu."
        : "TrucCa chưa có dữ liệu lịch sử.";
    }
    $("history-text").textContent = " Màn hình này không tự làm mới. " + note;
  }

  // Đồng bộ ô chọn thời gian với state
  function renderTimebar() {
    const m = mode();
    document.querySelector('#timebar input[value="' + m + '"]').checked = true;
    $("timebar").classList.toggle("on", m !== "live");
    $("pane-at").hidden = m !== "at";
    $("pane-range").hidden = m !== "range";
    const now = toInputValue(new Date());
    ["at", "from", "to"].forEach((k) => { $("f-" + k).value = state[k]; $("f-" + k).max = now; });
    $("f-started").checked = state.started_only;
    rangeError("");
  }

  function rangeError(msg) {
    $("range-error").textContent = msg;
    ["f-from", "f-to"].forEach((id) => { if (msg) $(id).setAttribute("aria-invalid", "true"); else $(id).removeAttribute("aria-invalid"); });
  }

  // ---------- Cảnh báo mới & dữ liệu cũ ----------
  function trackNew(data) {
    const now = Date.now();
    newSeen.forEach((t, k) => { if (now - t > NEW_HIGHLIGHT) newSeen.delete(k); });
    if (data.mode !== "live") { newSeen.clear(); setUnseen(0); return; }
    data.items.forEach((r) => { if (r.is_new && !newSeen.has(alertKey(r))) newSeen.set(alertKey(r), now); });
    if (data.new_count) setUnseen(unseen + data.new_count);
    if (data.data_version) dataVersion = data.data_version;
  }

  function setUnseen(n) {
    unseen = n;
    const btn = $("new-notice");
    btn.hidden = !n;
    btn.textContent = n ? "Có " + TC.fmtNum(n) + " cảnh báo mới. Bấm để xem mới nhất trước" : "";
    document.title = n ? "(" + n + ") " + pageTitle : pageTitle;
  }

  function showNewest() {
    setUnseen(0);
    state.sort = DEFAULT_SORT; state.order = DEFAULT_ORDER; state.page = 1;
    $("table-wrap").scrollTop = 0;
    load();
  }

  // Chạy độc lập với việc tải dữ liệu: dù việc tải hỏng kiểu gì, người trực vẫn biết màn hình đã cũ
  function checkStale() {
    const age = Math.round((Date.now() - lastSuccess) / 1000);
    const stale = !isHistory() && refreshSeconds > 0 && age > Math.max(refreshSeconds * 2, refreshSeconds + 30);
    $("stale-banner").hidden = !stale || !$("load-banner").hidden;
    if (stale) {
      $("stale-text").textContent = " Lần cập nhật gần nhất cách đây " +
        (age < 120 ? age + " giây" : Math.floor(age / 60) + " phút") + ". TrucCa vẫn đang thử tải lại.";
    }
  }

  function sevLabel(v) { return SEV_LABELS[v] || v; }

  function sevBadge(r) {
    const lvl = r.severity_level || "other";
    const raw = r.severity ? "Giá trị gốc: " + r.severity : "Không có label mức độ";
    return '<div><span class="sev sev-' + lvl + '" title="' + TC.esc(raw) + '">' + TC.esc(r.severity_label || sevLabel(lvl)) + "</span></div>";
  }

  function renderSevCounts(counts) {
    const box = $("sev-counts");
    if (!counts) { box.innerHTML = ""; return; }
    const cur = SEV_ORDER.includes(String(state.severity).toLowerCase()) ? String(state.severity).toLowerCase() : "";
    box.innerHTML = SEV_ORDER.map((lv) => {
      const n = counts[lv] || 0;
      const pressed = cur === lv;
      return '<button type="button" class="sevcount sev-' + lv + '" data-sev="' + lv + '" aria-pressed="' + pressed + '"' +
        ' aria-label="' + sevLabel(lv) + ": " + n + ' cảnh báo' + (pressed ? ", đang lọc – bấm để bỏ" : ", bấm để lọc") + '">' +
        "<b>" + TC.fmtNum(n) + "</b> " + sevLabel(lv) + "</button>";
    }).join("");
  }

  function renderSkeleton() {
    const row = "<tr class=\"skeleton\">" + "<td><div></div></td>".repeat(cols()) + "</tr>";
    $("rows").innerHTML = row.repeat(8);
  }

  function renderEmpty(data) {
    const box = $("empty");
    const filtered = FILTER_KEYS.some((k) => state[k]) || state.min_hours != null || state.max_hours != null;
    if (data.total > 0) { box.hidden = true; return; }
    box.hidden = false;
    if (filtered) {
      box.innerHTML = "<h3>Không có cảnh báo khớp bộ lọc</h3><p>Thử bỏ bớt điều kiện lọc hoặc từ khoá tìm kiếm.</p><button type=\"button\" class=\"btn\" id=\"empty-clear\">Xoá bộ lọc</button>";
    } else if (data.mode === "range") {
      box.innerHTML = "<h3>Không có cảnh báo nào trong khoảng đã chọn</h3><p>" +
        (data.started_only ? "Thử bỏ tick \"Chỉ cảnh báo phát sinh trong khoảng\" hoặc mở rộng khoảng thời gian." : "Thử mở rộng khoảng thời gian.") + "</p>";
    } else if (data.mode === "history") {
      box.innerHTML = "<h3>Không có cảnh báo nào đang diễn ra lúc " + TC.esc(data.at_display) + "</h3><p>" +
        (data.before_data ? "TrucCa chưa lưu dữ liệu ở thời điểm này." : "Thử chọn thời điểm khác.") + "</p>";
    } else {
      box.innerHTML = "<h3>Không có cảnh báo đang diễn ra</h3><p>Danh sách sẽ tự cập nhật khi Alertmanager có cảnh báo mới.</p>";
    }
    const btn = $("empty-clear");
    if (btn) btn.addEventListener("click", clearFilters);
  }

  function renderAgeBar(data) {
    buckets = data.age_buckets || [];
    const total = buckets.reduce((s, b) => s + b.count, 0);
    const bar = $("agebar");
    const legend = $("agelegend");
    const active = state.min_hours != null || state.max_hours != null;
    bar.classList.toggle("filtering", active);
    legend.style.setProperty("--n", buckets.length);
    bar.innerHTML = buckets.map((b, i) => {
      const pressed = active && state.min_hours === b.min_hours && (state.max_hours ?? null) === (b.max_hours ?? null);
      const grow = total ? Math.max(b.count / total, 0.03) : 1;
      const label = b.label + ": " + b.count + " cảnh báo" + (b.over_handover ? " (cần bàn giao)" : "");
      return '<button type="button" class="lvl-' + b.level + (b.count ? "" : " zero") + '" style="flex:' + grow.toFixed(4) +
        '" data-i="' + i + '" aria-pressed="' + pressed + '" aria-label="' + TC.esc(label) + '" title="' + TC.esc(label) + '"></button>';
    }).join("");
    legend.innerHTML = buckets.map((b, i) =>
      '<button type="button" tabindex="-1" data-i="' + i + '" class="lvl-' + b.level + (b.over_handover ? " handover" : "") + '"><b>' +
      TC.fmtNum(b.count) + "</b>" + TC.esc(b.label) + "</button>").join("");
    $("age-hint").textContent = active ? "Đang lọc theo thời gian tồn – bấm lại để bỏ" :
      "Từ " + data.handover_threshold_hours + "h trở lên cần bàn giao";
  }

  function renderConn(col, serverNow) {
    const pill = $("conn-pill");
    const banner = $("conn-banner");
    if (col && col.last_error) {
      pill.className = "conn down"; pill.textContent = "Mất kết nối Alertmanager";
      banner.hidden = false;
      const last = col.last_success_at ? " Lần lấy dữ liệu thành công gần nhất: " + TC.fmtDateTime(col.last_success_at) + "." : "";
      $("conn-banner-text").textContent = " " + col.last_error.message + "." + last +
        " Dữ liệu đang hiển thị được giữ nguyên, không có cảnh báo nào bị đánh dấu clear.";
    } else if (col && col.last_success_at && new Date(serverNow) - new Date(col.last_success_at) > Math.max(pollSeconds * 3, 120) * 1000) {
      pill.className = "conn warn"; pill.textContent = "Alertmanager: chưa lấy được dữ liệu mới từ " + TC.fmtTime(col.last_success_at);
      banner.hidden = true;
    } else if (col && col.last_success_at) {
      pill.className = "conn ok"; pill.textContent = "Alertmanager OK";
      banner.hidden = true;
    } else {
      pill.className = "conn"; pill.textContent = "Đang chờ lần lấy dữ liệu đầu tiên";
      banner.hidden = true;
    }
  }

  function renderChips() {
    const chips = [];
    FILTER_KEYS.forEach((k) => {
      if (!state[k]) return;
      const v = state[k] === MISSING ? MISSING_TEXT : (k === "severity" ? sevLabel(state[k].toLowerCase()) : state[k]);
      chips.push('<span class="chip">' + LABELS[k] + ": " + TC.esc(v) + '<button type="button" data-k="' + k + '" aria-label="Bỏ lọc ' + LABELS[k] + '">×</button></span>');
    });
    if (state.min_hours != null || state.max_hours != null) {
      const b = buckets.find((x) => x.min_hours === state.min_hours && (x.max_hours ?? null) === (state.max_hours ?? null));
      chips.push('<span class="chip">Thời gian tồn: ' + TC.esc(b ? b.label : "tuỳ chọn") + '<button type="button" data-k="age" aria-label="Bỏ lọc thời gian tồn">×</button></span>');
    }
    $("chips").innerHTML = chips.join("");
  }

  function renderSortHeaders() {
    document.querySelectorAll("th[data-sort]").forEach((th) => {
      const on = th.dataset.sort === state.sort;
      th.setAttribute("aria-sort", on ? (state.order === "asc" ? "ascending" : "descending") : "none");
      th.querySelector(".arrow").textContent = on ? (state.order === "asc" ? "▲" : "▼") : "▲▼";
    });
  }

  function fillSelect(sel, values, current, labelOf) {
    const label = labelOf || ((v) => v);
    const opts = ['<option value="">Tất cả</option>'];
    const seen = new Set();
    values.forEach((v) => {
      seen.add(v);
      opts.push('<option value="' + TC.esc(v) + '">' + TC.esc(v === MISSING ? MISSING_TEXT : label(v)) + "</option>");
    });
    if (current && !seen.has(current)) opts.push('<option value="' + TC.esc(current) + '">' + TC.esc(label(current)) + " (hiện không có)</option>");
    sel.innerHTML = opts.join("");
    sel.value = current || "";
  }

  // ---------- Tải dữ liệu ----------
  async function loadFilters() {
    try {
      const f = await TC.api("/api/alerts/filters" + (isHistory() ? "?" + new URLSearchParams(timeParams()) : ""));
      ["application", "owner", "alertname"].forEach((k) => fillSelect($("f-" + k), f[k] || [], state[k]));
      fillSelect($("f-severity"), SEV_ORDER, state.severity ? state.severity.toLowerCase() : "", sevLabel);
    } catch (e) { /* lỗi đã hiện ở banner chính khi load() */ }
  }

  async function load(opts) {
    // Tự làm mới không bao giờ huỷ lần tải đang chạy (nếu không, server chậm hơn chu kỳ thì không lần nào xong)
    if (inflight && opts && opts.auto) return;
    if (inflight) inflight.abort();
    clearTimeout(timer);
    const ctrl = new AbortController();
    inflight = ctrl;
    writeUrl();
    renderSortHeaders();
    if (firstLoad) renderSkeleton();
    $("table-wrap").setAttribute("aria-busy", "true");
    try {
      const since = !isHistory() && dataVersion ? "&new_since=" + encodeURIComponent(dataVersion) : "";
      const data = await TC.api("/api/alerts?" + queryString(false) + since, { signal: ctrl.signal, timeout: REQUEST_TIMEOUT });
      if (ctrl !== inflight) return;
      failures = 0;
      lastSuccess = Date.now();
      state.page = data.page;
      $("load-banner").hidden = true;
      $("total-count").textContent = TC.fmtNum(data.total_alerts);
      $("updated-at").textContent = TC.fmtTime(data.generated_at);
      $("updated-at").setAttribute("datetime", data.generated_at);
      if (data.sort) { state.sort = data.sort; state.order = data.order; renderSortHeaders(); }
      renderMode(data);
      trackNew(data);
      renderAgeBar(data);
      renderSevCounts(data.severity_counts);
      renderRows(data.items);
      renderEmpty(data);
      renderChips();
      renderConn(data.collector, data.generated_at);
      const unit = state.group ? " nhóm" : " cảnh báo";
      $("result-summary").textContent = data.total
        ? "Hiển thị " + TC.fmtNum((data.page - 1) * data.page_size + 1) + "–" + TC.fmtNum(Math.min(data.page * data.page_size, data.total)) + " / " + TC.fmtNum(data.total) + unit
        : "0" + unit;
      $("page-info").textContent = "Trang " + data.page + "/" + data.pages;
      $("prev-page").disabled = data.page <= 1;
      $("next-page").disabled = data.page >= data.pages;
      firstLoad = false;
      if (opts && opts.withFilters) loadFilters();
    } catch (e) {
      if (ctrl !== inflight) return;
      failures += 1;
      $("load-banner").hidden = false;
      const kept = firstLoad ? "" : " Đang hiển thị dữ liệu lúc " + $("updated-at").textContent + ".";
      const retry = isHistory() || !refreshSeconds ? "" : " Tự thử lại sau " + nextDelay() + " giây.";
      $("load-banner-text").textContent = " " + e.message + kept + retry;
      if (firstLoad) { $("rows").innerHTML = ""; }
    } finally {
      if (ctrl === inflight) { inflight = null; $("table-wrap").removeAttribute("aria-busy"); checkStale(); schedule(); }
    }
  }

  // Lỗi thì thử lại sớm hơn chu kỳ thường: 5, 10, 20... giây, tối đa bằng chu kỳ
  function nextDelay() {
    return failures ? Math.min(refreshSeconds, 5 * 2 ** Math.min(failures - 1, 6)) : refreshSeconds;
  }

  // Lần tải kế tiếp được hẹn khi lần hiện tại kết thúc (dù thành công hay lỗi). Vẫn chạy khi tab bị ẩn/che khuất.
  function schedule() {
    clearTimeout(timer);
    if (refreshSeconds > 0 && !isHistory()) timer = setTimeout(autoRefresh, nextDelay() * 1000);
  }

  function autoRefresh() { load({ withFilters: true, auto: true }); }

  function clearFilters() {
    FILTER_KEYS.forEach((k) => { state[k] = ""; });
    state.min_hours = null; state.max_hours = null; state.page = 1;
    $("f-q").value = "";
    ["application", "owner", "alertname", "severity"].forEach((k) => { $("f-" + k).value = ""; });
    load();
  }

  // ---------- Sự kiện ----------
  function bind() {
    let debounce = null;
    $("f-q").addEventListener("input", () => {
      clearTimeout(debounce);
      debounce = setTimeout(() => { state.q = $("f-q").value.trim(); state.page = 1; load(); }, 300);
    });
    $("filters").addEventListener("submit", (e) => e.preventDefault());
    ["application", "owner", "alertname", "severity"].forEach((k) => {
      $("f-" + k).addEventListener("change", (e) => { state[k] = e.target.value; state.page = 1; load(); });
    });
    $("clear-filters").addEventListener("click", clearFilters);
    $("f-group").addEventListener("change", (e) => { state.group = e.target.checked; state.page = 1; load(); });
    $("refresh-sel").addEventListener("change", (e) => { refreshSeconds = Number(e.target.value); lastSuccess = Date.now(); if (!inflight) schedule(); });
    $("refresh-now").addEventListener("click", () => load({ withFilters: true }));
    $("page-size").addEventListener("change", (e) => { state.page_size = Number(e.target.value); state.page = 1; load(); });
    $("prev-page").addEventListener("click", () => { state.page = Math.max(1, state.page - 1); load(); });
    $("next-page").addEventListener("click", () => { state.page += 1; load(); });
    document.querySelectorAll("th[data-sort] button").forEach((btn) => {
      btn.addEventListener("click", () => {
        const key = btn.parentElement.dataset.sort;
        if (state.sort === key) state.order = state.order === "asc" ? "desc" : "asc";
        else { state.sort = key; state.order = DESC_FIRST.has(key) ? "desc" : "asc"; }
        state.page = 1; load();
      });
    });
    function toggleBucket(i) {
      const b = buckets[i];
      if (!b) return;
      const same = state.min_hours === b.min_hours && (state.max_hours ?? null) === (b.max_hours ?? null);
      state.min_hours = same ? null : b.min_hours;
      state.max_hours = same ? null : b.max_hours;
      state.page = 1; load();
    }
    $("agebar").addEventListener("click", (e) => { const t = e.target.closest("button"); if (t) toggleBucket(Number(t.dataset.i)); });
    $("agelegend").addEventListener("click", (e) => { const t = e.target.closest("button"); if (t) toggleBucket(Number(t.dataset.i)); });
    $("chips").addEventListener("click", (e) => {
      const t = e.target.closest("button[data-k]");
      if (!t) return;
      const k = t.dataset.k;
      if (k === "age") { state.min_hours = null; state.max_hours = null; }
      else { state[k] = ""; if (k === "q") $("f-q").value = ""; else $("f-" + k).value = ""; }
      state.page = 1; load();
    });
    $("sev-counts").addEventListener("click", (e) => {
      const t = e.target.closest("button[data-sev]");
      if (!t) return;
      const lv = t.dataset.sev;
      state.severity = state.severity.toLowerCase() === lv ? "" : lv;
      $("f-severity").value = state.severity;
      state.page = 1; load();
    });
    $("export-btn").addEventListener("click", () => TC.toast("Đang chuẩn bị file Excel…"));
    const catchUp = () => { if (!document.hidden && refreshSeconds > 0 && !isHistory()) autoRefresh(); };
    document.addEventListener("visibilitychange", catchUp);
    window.addEventListener("online", catchUp);
    window.addEventListener("pageshow", (e) => { if (e.persisted) catchUp(); });
    setInterval(checkStale, 5000);
    $("stale-reload").addEventListener("click", () => load({ withFilters: true }));
    $("new-notice").addEventListener("click", showNewest);
    // ---- Tra cứu cảnh báo cũ
    function setTime(next) {
      Object.assign(state, { at: "", from: "", to: "" }, next, { page: 1 });
      if (!isHistory()) { lastSuccess = Date.now(); dataVersion = null; }
      firstLoad = true; // dữ liệu của phạm vi cũ không được nằm lại trên màn hình dưới tiêu đề mới
      renderTimebar();
      load({ withFilters: true });
    }
    const setLast = (h) => setTime({ from: hoursAgo(h), to: hoursAgo(0) });
    function applyRange() {
      const from = withSeconds($("f-from").value), to = withSeconds($("f-to").value) || hoursAgo(0);
      if (!from) return rangeError("Chọn thời gian bắt đầu.");
      if (from >= to) return rangeError("Thời gian bắt đầu phải trước thời gian kết thúc.");
      if (to > hoursAgo(0)) return rangeError("Không thể chọn thời gian ở tương lai.");
      setTime({ from, to, started_only: $("f-started").checked });
    }
    $("timebar").addEventListener("submit", (e) => { e.preventDefault(); if (mode() === "range") applyRange(); });
    document.querySelectorAll('#timebar input[name="mode"]').forEach((el) => el.addEventListener("change", () => {
      if (el.value === "at") setTime({ at: hoursAgo(1) });
      else if (el.value === "range") setLast(24);
      else setTime({});
    }));
    $("f-at").addEventListener("change", () => {
      const v = withSeconds($("f-at").value);
      if (v > hoursAgo(0)) { TC.toast("Không thể chọn thời điểm ở tương lai."); $("f-at").value = state.at; return; }
      if (v) setTime({ at: v });
    });
    document.querySelectorAll("[data-ago]").forEach((b) => b.addEventListener("click", () => setTime({ at: hoursAgo(Number(b.dataset.ago)) })));
    document.querySelectorAll("[data-last]").forEach((b) => b.addEventListener("click", () => setLast(Number(b.dataset.last))));
    $("prev-shift").addEventListener("click", () => setTime({
      from: toInputValue(new Date(previousShift.start)), to: toInputValue(new Date(previousShift.end)),
    }));
    $("f-started").addEventListener("change", applyRange);
    $("history-exit").addEventListener("click", () => setTime({}));
  }

  async function init() {
    let status = null;
    try { status = await TC.api("/api/status", { timeout: 8000 }); } catch (e) { /* load() sẽ hiện lỗi */ }
    const hasUrl = location.search.length > 1;
    if (status) {
      refreshSeconds = status.refresh_seconds;
      state.page_size = status.page_size;
      state.group = status.group_default;
      timeZone = status.timezone || timeZone;
      pollSeconds = status.poll_interval_seconds || pollSeconds;
      previousShift = status.previous_shift;
      if (previousShift) {
        $("prev-shift").hidden = false;
        $("prev-shift").textContent = "Ca trước (" + previousShift.name + ")";
      }
      if (status.current_shift) $("shift-now").textContent = "Đang trực " + status.current_shift.name;
    }
    if (hasUrl) readUrl();
    const sel = $("refresh-sel");
    if (![...sel.options].some((o) => Number(o.value) === refreshSeconds)) {
      sel.insertAdjacentHTML("afterbegin", '<option value="' + refreshSeconds + '">' + refreshSeconds + " giây</option>");
    }
    sel.value = String(refreshSeconds);
    const ps = $("page-size");
    if (![...ps.options].some((o) => Number(o.value) === state.page_size)) ps.insertAdjacentHTML("beforeend", "<option>" + state.page_size + "</option>");
    ps.value = String(state.page_size);
    $("f-q").value = state.q;
    renderTimebar();
    $("f-group").checked = state.group;
    bind();
    load({ withFilters: true }); // load() tự hẹn lần làm mới kế tiếp
  }

  init();
})();
