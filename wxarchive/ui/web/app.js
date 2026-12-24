/* 云微信备份 · 前端
 *
 * 与 Python 侧只通过 HTTP 通信：fetch 调 /api/<方法>，EventSource 收进度。
 * 不使用 pywebview 的 js_api 桥（那条桥在 pythonnet 下会崩）。
 */
(() => {
  "use strict";

  const $ = (s, root = document) => root.querySelector(s);
  const $$ = (s, root = document) => Array.from(root.querySelectorAll(s));

  const S = {
    accounts: [],
    convs: [],
    conv: null,
    head: null,           // 当前会话的 conversation_head 结果（头部文案用）
    loading: false,
    oldestTime: 0,
    noMore: false,
    view: "chats",
    selfWxid: "",
    stats: null,
    exporting: false,
    x: { scope: "all", fmt: "csv", encrypt: false, compress: "none",
         range: "all", since: 0, until: 0 },
    range: { key: "all", since: 0, until: 0 },
    kinds: null,          // 浏览与导出默认包含的类型（null = 全选）
    typeStats: [],
    keysRevealed: false,
    keys: null,
    lastExport: null,
    scanScope: "auto",     // auto｜full｜drives
    scanDrives: new Set(),
  };

  // 数据类型分组：键必须与后端 export.GROUP_SQL 对齐
  const TYPE_DEFS = [
    ["text", "文字"], ["image", "图片"], ["file", "文件"], ["link", "链接"],
    ["av", "语音视频"], ["sticker", "表情"], ["other", "其他"],
  ];
  const ALL_KINDS = TYPE_DEFS.map(([k]) => k);

  const STAGE_STEP = { prepare: 1, scan: 1, keys: 2, decrypt: 3, index: 4, done: 5 };
  const SCOPE_HINT = {
    auto: "只查常见安装位置，几秒钟就好",
    full: "每个盘逐层往下找，盘大的话要几分钟",
    drives: "只扫你勾选的磁盘",
  };
  const FMT_HINT = {
    csv: "表格，Excel / WPS / Numbers 双击就能开，一行一条消息。",
    html: "单个网页文件，带排版，适合通读和打印存档。",
    txt: "纯文本，适合搜索、粘贴，或导入别的笔记软件。",
    json: "结构化数据，每条消息一个对象，方便二次处理。",
  };
  const COMPRESS_HINT = {
    none: "只装进一个包，不压缩，打包最快。想加密码，下面的「文件加密」选加密。",
    zip: "标准 ZIP，比原始文件小三到四倍，双击就能打开。想加密码，下面选加密。",
    ultra: "LZMA2 超级压缩，纯文本通常能压到原来的十分之一，需要 7-Zip 或 WinRAR 打开。加密码时会先压成 .tar.xz 再装进加密 zip。",
  };
  const RANGE_LABEL = { all: "全部时间", 7: "近 7 天", 30: "近 30 天", 365: "近一年", custom: "自定义" };

  /* ------------------------------------------------ 小工具 */
  const esc = (s) => String(s == null ? "" : s)
    .replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  const fmtNum = (n) => Number(n || 0).toLocaleString("zh-CN");
  const initial = (name) => esc(String(name || "?").trim().slice(0, 1).toUpperCase());

  function highlight(text, kw) {
    const safe = esc(text);
    if (!kw) return safe;
    const k = esc(kw).replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    return safe.replace(new RegExp(k, "gi"), (m) => `<b>${m}</b>`);
  }

  function debounce(fn, ms) {
    let t;
    return function (...a) {
      clearTimeout(t);
      t = setTimeout(() => fn.apply(this, a), ms);
    };
  }

  function dayKey(ts) {
    const d = new Date(ts * 1000);
    return `${d.getFullYear()}-${d.getMonth() + 1}-${d.getDate()}`;
  }

  function dayLabel(ts) {
    const d = new Date(ts * 1000);
    const now = new Date();
    const same = (a, b) => a.toDateString() === b.toDateString();
    const yest = new Date(now.getTime() - 86400000);
    if (same(d, now)) return "今天";
    if (same(d, yest)) return "昨天";
    const sameYear = d.getFullYear() === now.getFullYear();
    return sameYear
      ? `${d.getMonth() + 1}月${d.getDate()}日`
      : `${d.getFullYear()}年${d.getMonth() + 1}月${d.getDate()}日`;
  }

  async function copy(text) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch (_) {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.style.cssText = "position:fixed;left:-9999px;top:0";
      document.body.appendChild(ta);
      ta.select();
      let ok = false;
      try { ok = document.execCommand("copy"); } catch (_) { ok = false; }
      ta.remove();
      return ok;
    }
  }

  function toast(text) {
    const el = document.createElement("div");
    el.textContent = text;
    el.style.cssText = [
      "position:fixed", "left:50%", "bottom:96px", "transform:translateX(-50%)",
      "z-index:99", "padding:9px 16px", "border-radius:999px",
      "background:rgba(28,28,30,.92)", "color:#fff", "font-size:13px",
      "pointer-events:none", "opacity:0", "transition:opacity .2s",
      "backdrop-filter:blur(12px)", "max-width:80vw", "text-align:center",
    ].join(";");
    document.body.appendChild(el);
    requestAnimationFrame(() => { el.style.opacity = "1"; });
    setTimeout(() => {
      el.style.opacity = "0";
      setTimeout(() => el.remove(), 260);
    }, 1600);
  }

  /* ------------------------------------------------ 类型 / 时间范围 */
  function dayStart(str) {
    if (!str) return 0;
    const [y, m, d] = str.split("-").map(Number);
    const t = new Date(y, m - 1, d, 0, 0, 0, 0).getTime();
    return Number.isFinite(t) ? Math.floor(t / 1000) : 0;
  }

  function dayEnd(str) {
    if (!str) return 0;
    const [y, m, d] = str.split("-").map(Number);
    const t = new Date(y, m - 1, d, 23, 59, 59, 0).getTime();
    return Number.isFinite(t) ? Math.floor(t / 1000) : 0;
  }

  function rangeTimes(key, fromStr, toStr) {
    if (!key || key === "all") return { since: 0, until: 0 };
    if (key === "custom") return { since: dayStart(fromStr), until: dayEnd(toStr) };
    const days = Number(key) || 30;
    return { since: Math.floor(Date.now() / 1000) - days * 86400, until: 0 };
  }

  /** 当前勾选的类型；null 表示「全选」交给后端不加条件。 */
  function selectedKinds() {
    if (!S.kinds || S.kinds.size === 0 || S.kinds.size === ALL_KINDS.length) return null;
    return Array.from(S.kinds);
  }

  function renderTypeChips(box, stats, onChange) {
    if (!box) return;
    const counts = new Map((stats || []).map((i) => [i.key, i]));
    box.innerHTML = TYPE_DEFS.map(([key, label]) => {
      const on = !S.kinds || S.kinds.has(key);
      const st = counts.get(key);
      const n = st ? `<span class="n">${fmtNum(st.count)}</span>` : "";
      return `<button type="button" class="chip${on ? " is-on" : ""}" data-kind="${key}"` +
        ` aria-pressed="${on}">${label}${n}</button>`;
    }).join("");

    $$(".chip", box).forEach((el) => el.addEventListener("click", () => {
      el.classList.toggle("is-on");
      el.setAttribute("aria-pressed", String(el.classList.contains("is-on")));
      let on = $$(".chip", box).filter((x) => x.classList.contains("is-on"));
      if (!on.length) {
        el.classList.add("is-on");
        el.setAttribute("aria-pressed", "true");
        on = [el];
        toast("至少留一类数据");
      }
      S.kinds = new Set(on.map((x) => x.dataset.kind));
      if (onChange) onChange(selectedKinds());
    }));
  }

  /* ------------------------------------------------ 通信 */
  const api = new Proxy({}, {
    get: (_, name) => (...args) =>
      fetch("/api/" + name, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(args),
      })
        .then((r) => r.json())
        .catch((e) => ({ ok: false, error: String(e) })),
  });

  function connectEvents() {
    const es = new EventSource("/api/events");
    es.onmessage = (e) => {
      try { handleEvent(JSON.parse(e.data)); } catch (_) { /* 忽略坏帧 */ }
    };
  }

  /* ------------------------------------------------ 引导流程 */
  const introEl = $("#ob-intro");
  const runEl = $("#ob-run");
  const doneEl = $("#ob-done");

  function showStage(which) {
    [introEl, runEl, doneEl].forEach((el) => el.classList.add("hidden"));
    if (which) which.classList.remove("hidden");
  }

  /** 引导页的静止态：没扫过就邀请扫描，扫过就显示已有档案 */
  function prepareOnboard() {
    if (S.scanning) return;
    const s = S.stats || {};
    const has = (s.messages || 0) > 0;
    showStage(introEl);
    const txt = $("#btn-scan-text");
    if (txt) txt.textContent = has ? "重新扫描" : "扫描微信";
    const arc = $("#ob-archive");
    if (arc) {
      arc.textContent = has
        ? `已有档案：${fmtNum(s.conversations)} 个会话 · ${fmtNum(s.messages)} 条消息`
        : "";
    }
    updateScopeHint();
  }

  /* ------------------------------------------------ 扫描范围 */
  function updateScopeHint() {
    const hint = $("#scope-hint");
    if (!hint) return;
    if (S.scanScope === "drives") {
      const picked = Array.from(S.scanDrives).sort();
      hint.textContent = picked.length
        ? `将扫描 ${picked.join("、")} 盘`
        : "还没有勾选磁盘，至少选一个";
    } else {
      hint.textContent = SCOPE_HINT[S.scanScope] || SCOPE_HINT.auto;
    }
  }

  async function renderDrives() {
    const box = $("#scope-drives");
    if (!box) return;
    if (S.scanScope !== "drives") {
      box.classList.add("hidden");
      return;
    }
    box.classList.remove("hidden");
    if (box.dataset.ready === "1") return;

    const r = await api.list_drives();
    const list = (r && r.drives) || [];
    if (!list.length) {
      box.innerHTML = '<p class="ob-hint">没有读到磁盘</p>';
      return;
    }
    box.innerHTML = list.map((d) => `
      <label class="drive">
        <input type="checkbox" value="${esc(d.letter)}">
        <span class="drive-k">${esc(d.letter)}:</span>
        <span class="drive-v">${esc(d.free)} 可用</span>
      </label>`).join("");
    box.dataset.ready = "1";
    $$("input", box).forEach((inp) => {
      inp.addEventListener("change", () => {
        if (inp.checked) S.scanDrives.add(inp.value);
        else S.scanDrives.delete(inp.value);
        inp.closest(".drive").classList.toggle("is-on", inp.checked);
        updateScopeHint();
      });
    });
  }

  function bindScope() {
    $$("#view-onboard .seg-item").forEach((btn) => {
      btn.addEventListener("click", () => {
        if (S.scanning) return;
        S.scanScope = btn.dataset.scope || "auto";
        $$("#view-onboard .seg-item").forEach((b) => {
          const on = b === btn;
          b.classList.toggle("is-on", on);
          b.setAttribute("aria-checked", on ? "true" : "false");
        });
        updateScopeHint();
        renderDrives();
      });
    });
  }

  function setStep(n) {
    $$("#steps .step").forEach((el) => {
      const i = Number(el.dataset.step);
      el.classList.toggle("active", i === n);
      el.classList.toggle("done", i > 0 && i < n);
    });
  }

  function setProgress(pct) {
    pct = Math.max(0, Math.min(100, pct));
    runPct = pct;
    const ring = $("#ring");
    if (ring) ring.style.strokeDashoffset = String(276.5 * (1 - pct / 100));
    const txt = $("#pct");
    if (txt) txt.textContent = Math.round(pct) + "%";
  }

  /* 计时：已用时长一直走，剩余时间按当前进度反推，并做平滑免得数字乱跳 */
  let tickId = null;
  let runStart = 0;
  let runPct = 0;
  let etaSmooth = 0;

  function fmtDur(sec) {
    sec = Math.max(0, Math.round(sec));
    if (sec < 60) return sec + " 秒";
    const m = Math.floor(sec / 60);
    if (m < 60) return `${m} 分 ${String(sec % 60).padStart(2, "0")} 秒`;
    return `${Math.floor(m / 60)} 小时 ${m % 60} 分`;
  }

  function tickClock() {
    const el = $("#t-elapsed");
    if (!el) return;
    const sec = (Date.now() - runStart) / 1000;
    el.textContent = fmtDur(sec);
    const eta = $("#t-eta");
    if (!eta) return;
    const key = $("#t-eta-k");
    const known = runPct >= 4 && runPct < 99;
    if (known) {
      const raw = (sec * (100 - runPct)) / runPct;
      etaSmooth = etaSmooth ? etaSmooth * 0.72 + raw * 0.28 : raw;
      eta.textContent = "约 " + fmtDur(etaSmooth);
      if (key) key.hidden = false;
    } else {
      eta.textContent = runPct >= 99 ? "就快好了" : "正在估算…";
      if (key) key.hidden = true;
    }
  }

  function startClock() {
    stopClock();
    runStart = Date.now();
    etaSmooth = 0;          // 进度由 setProgress 管，这里只清零时间与平滑值
    tickClock();
    tickId = setInterval(tickClock, 1000);
  }

  function stopClock() {
    if (tickId) {
      clearInterval(tickId);
      tickId = null;
    }
  }

  function addLog(text, cls) {
    const box = $("#log");
    if (!box) return;
    const div = document.createElement("div");
    if (cls) div.className = cls;
    div.textContent = text;
    box.appendChild(div);
    while (box.childElementCount > 300) box.removeChild(box.firstChild);
    box.scrollTop = box.scrollHeight;
  }

  function resetRun() {
    stopClock();
    $("#c-contacts").textContent = "0";
    $("#c-convs").textContent = "0";
    $("#c-msgs").textContent = "0";
    $("#log").innerHTML = "";
    $("#task-text").textContent = "";
    $("#run-sub").textContent = "";
    setProgress(0);
    const el = $("#t-elapsed");
    if (el) el.textContent = "0 秒";
    const eta = $("#t-eta");
    if (eta) eta.textContent = "正在估算…";
    const key = $("#t-eta-k");
    if (key) key.hidden = true;
    const lbox = $("#log-box");
    if (lbox) lbox.open = true;        // 运行时日志直接摊开，省得用户还要点一下
    const back = $("#btn-retry");
    if (back) back.classList.add("hidden");
  }

  async function startFlow() {
    if (S.scanScope === "drives" && !S.scanDrives.size) {
      setView("onboard");
      const hint = $("#scope-hint");
      if (hint) hint.textContent = "先勾选要扫描的磁盘，再点扫描";
      return;
    }
    S.scanning = true;
    showStage(runEl);
    resetRun();
    setStep(1);
    setProgress(3);          // 扫描阶段没有确定进度，给一点色比空环安心
    startClock();
    $("#run-title").textContent = "正在扫描微信数据目录";
    addLog(S.scanScope === "auto" ? "开始扫描常见位置…"
      : S.scanScope === "full" ? "开始全盘扫描，这一步可能比较久…"
      : `开始扫描 ${Array.from(S.scanDrives).sort().join("、")} 盘…`);

    const res = await api.scan(S.scanScope, Array.from(S.scanDrives).sort());
    const accounts = (res && res.accounts) || [];
    if (!accounts.length) {
      S.scanning = false;
      $("#run-title").textContent = "没有找到微信数据";
      $("#run-sub").textContent =
        "请确认本机装的是微信 4.x，并且至少登录过一次。找不到的话，可以在上面换「全盘」或「指定盘」再试一次。";
      addLog("没有找到 xwechat_files", "err");
      setProgress(0);
      stopClock();
      const eta = $("#t-eta");
      if (eta) eta.textContent = "已停止";
      const key = $("#t-eta-k");
      if (key) key.hidden = true;
      const back = $("#btn-retry");
      if (back) back.classList.remove("hidden");
      return;
    }

    const pick = accounts[0];   // 后端已按库体积降序
    const extra = accounts.length > 1 ? `　另有 ${accounts.length - 1} 个账号未同步` : "";
    $("#run-sub").textContent =
      `${pick.wxid}　${pick.db_count} 个库　${pick.db_size}${extra}`;
    addLog(`找到 ${accounts.length} 个账号，选用消息量最大的 ${pick.wxid}`);

    setStep(2);
    $("#run-title").textContent = "正在取出解密密钥";
    const r = await api.start_sync(pick.wxid, false);
    if (r && r.ok === false) {
      $("#run-sub").textContent = r.error || "启动失败";
      addLog("启动失败：" + (r.error || ""), "err");
    }
  }

  function onFinished(report) {
    const r = report || {};
    S.scanning = false;
    stopClock();
    setStep(5);
    setProgress(100);
    $("#run-title").textContent = "归档完成";
    $("#run-sub").textContent = "";
    showStage(doneEl);

    $("#done-text").textContent = r.ok
      ? `共导入 ${fmtNum(r.messages)} 条消息、${fmtNum(r.conversations)} 个会话、` +
        `${fmtNum(r.contacts)} 个联系人，用时 ${r.elapsed || 0} 秒。`
      : "同步没有走完，下面是原因。已有的数据仍然可以查看。";

    $("#done-counters").innerHTML = `
      <div class="counter"><b>${fmtNum(r.contacts)}</b><span>联系人</span></div>
      <div class="counter"><b>${fmtNum(r.conversations)}</b><span>会话</span></div>
      <div class="counter"><b>${fmtNum(r.messages)}</b><span>消息</span></div>
      <div class="counter"><b>${r.keys_found || 0}/${r.keys_total || 0}</b><span>密钥</span></div>`;

    const warns = [];
    if (r.error) warns.push("原因：" + r.error);
    if (r.dbs_failed && r.dbs_failed.length) {
      warns.push("这些库没能解密，已跳过：" + r.dbs_failed.join("、"));
    }
    warns.push("密钥用 Windows DPAPI 加密保存在本机，只对当前账户有效。");
    $("#done-warn").textContent = warns.join("　");

    $("#btn-enter").disabled = !(r.ok || (r.messages || 0) > 0);
    loadTypePicker().then(() => refreshRangeCount());
  }

  /* ------------------------------------------------ 类型选择（引导完成页 + 导出页共用） */
  async function loadTypePicker() {
    const prefs = await api.prefs_get();
    if (prefs && prefs.ok && Array.isArray(prefs.prefs.kinds) && prefs.prefs.kinds.length) {
      S.kinds = new Set(prefs.prefs.kinds.filter((k) => ALL_KINDS.includes(k)));
      if (!S.kinds.size) S.kinds = null;
    }
    const st = await api.type_stats(0);
    if (st && st.ok) S.typeStats = st.items;
    if (!S.typeStats.length) {
      $("#ob-chips").innerHTML = '<span class="t-caption-1 t-secondary">还没有归档数据</span>';
      $("#x-chips").innerHTML = '<span class="t-caption-1 t-secondary">还没有归档数据</span>';
      return;
    }
    const onChange = () => {
      api.prefs_set({ kinds: selectedKinds() || ALL_KINDS });
      if (S.conv) openConv(S.conv.id);
      refreshExportCount();
    };
    renderTypeChips($("#ob-chips"), S.typeStats, onChange);
    renderTypeChips($("#x-chips"), S.typeStats, onChange);
  }

  $("#pick-all").addEventListener("click", () => {
    S.kinds = null;
    renderTypeChips($("#ob-chips"), S.typeStats);
    renderTypeChips($("#x-chips"), S.typeStats);
    api.prefs_set({ kinds: ALL_KINDS });
    if (S.conv) openConv(S.conv.id);
    refreshExportCount();
  });

  /* ------------------------------------------------ 事件分发 */
  function handleEvent(ev) {
    if (!ev || !ev.kind) return;

    // 导出相关事件在 App 里处理，和同步互不干扰
    if (ev.kind === "export_progress") { onExportProgress(ev); return; }
    if (ev.kind === "export_done") { onExportDone(ev.result || {}); return; }

    // 同步事件只在引导页可见时才动界面
    switch (ev.kind) {
      case "stage": {
        const step = STAGE_STEP[ev.key];
        if (step) setStep(step);
        if (ev.title) {
          $("#run-title").textContent = ev.title;
          addLog("▶ " + ev.title);
        }
        if (ev.detail) $("#run-sub").textContent = ev.detail;
        break;
      }
      case "log":
        addLog(ev.text || "");
        break;
      case "progress": {
        if (ev.total) {
          setProgress((ev.current / ev.total) * 100);
          $("#task-text").textContent = `${fmtNum(ev.current)}/${fmtNum(ev.total)}　${ev.text || ""}`;
        }
        break;
      }
      case "subprogress":
        if (ev.total) {
          $("#task-text").textContent = `${fmtNum(ev.current)}/${fmtNum(ev.total)}　${ev.text || ""}`;
        }
        break;
      case "scan_step":
        $("#task-text").textContent = ev.count
          ? `已查 ${fmtNum(ev.count)} 个文件夹　${ev.path || ""}`
          : (ev.path || "正在查找…");
        break;
      case "count":
        if (ev.contacts != null) $("#c-contacts").textContent = fmtNum(ev.contacts);
        if (ev.conversations != null) $("#c-convs").textContent = fmtNum(ev.conversations);
        if (ev.messages != null) $("#c-msgs").textContent = fmtNum(ev.messages);
        break;
      case "error":
        addLog("✗ " + (ev.text || ""), "err");
        $("#run-sub").textContent = ev.text || "";
        break;
      case "finished":
        onFinished(ev.report);
        setTimeout(async () => {
          const s = await api.stats();
          if (s && s.ok) S.stats = s;
        }, 400);
        break;
    }

    // 密钥进度藏在标题里，顺手同步到日志一侧
    const m = /密钥就绪\s+(\d+)\/(\d+)/.exec($("#run-title").textContent || "");
    if (m) $("#run-sub").textContent = `密钥 ${m[1]}/${m[2]}`;
  }

  /* ------------------------------------------------ 主界面 */
  async function enterMain(view) {
    document.body.classList.add("in-app");
    $("#app").classList.remove("hidden");
    await loadStats();
    await loadConvs();
    await loadTypePicker();
    setView(view || "chats");
  }

  async function loadStats() {
    const s = await api.stats();
    if (!s || !s.ok) return;
    S.stats = s;
    S.selfWxid = s.wxid || "";
    $("#side-foot").innerHTML =
      `<b>${fmtNum(s.messages)}</b>条消息　${fmtNum(s.conversations)} 个会话<br>` +
      `${esc(s.account_name || s.wxid || "")}`;
    renderScopeHint();
  }

  async function loadConvs() {
    const kw = ($("#conv-filter").value || "").trim();
    const res = await api.conversations(kw, 500);
    S.convs = (res && res.ok) ? res.items : [];
    renderConvs();
  }

  function renderConvs() {
    const box = $("#conv-list");
    if (!S.convs.length) {
      box.innerHTML = '<div class="conv-empty">没有匹配的会话</div>';
      $("#conv-count").textContent = "";
      return;
    }
    box.innerHTML = S.convs.map((c) => {
      const name = c.display_name || c.username || "";
      const sum = c.last_summary || (c.msg_count ? `${fmtNum(c.msg_count)} 条消息` : "");
      return `<div class="conv${S.conv && S.conv.id === c.id ? " sel" : ""}" data-id="${c.id}">
        <div class="av">${initial(name)}</div>
        <div class="ctx">
          <div class="top"><div class="nm">${esc(name)}</div>
          <div class="tm">${esc(c.time_text || "")}</div></div>
          <div class="sub">${esc(sum)}</div>
        </div>
      </div>`;
    }).join("");

    $$(".conv", box).forEach((el) =>
      el.addEventListener("click", () => openConv(Number(el.dataset.id))));

    const total = S.convs.reduce((a, c) => a + (c.msg_count || 0), 0);
    const s = S.stats || {};
    $("#conv-count").textContent = s.conversations
      ? `${fmtNum(s.conversations)} 个 · ${fmtNum(s.messages)} 条`
      : `${fmtNum(S.convs.length)} 个 · ${fmtNum(total)} 条`;
  }

  async function openConv(id) {
    const conv = S.convs.find((c) => c.id === id);
    if (!conv) return;
    S.conv = conv;
    S.oldestTime = 0;
    S.noMore = false;
    renderConvs();
    renderScopeHint();

    $("#chat-empty").classList.add("hidden");
    $("#chat-body").classList.remove("hidden");
    document.body.classList.add("chat-open");

    const name = conv.display_name || conv.username || "";
    $("#chat-title").textContent = name;
    $("#chat-sub").textContent = `${conv.kind_label || ""} · ${fmtNum(conv.msg_count)} 条消息`;

    const box = $("#msg-list");
    box.innerHTML = "";
    box.classList.add("loading");

    const kw = ($("#msg-filter").value || "").trim();
    const r = S.range;
    const res = await api.messages(id, 0, 60, kw, r.since, r.until, selectedKinds());
    box.classList.remove("loading");
    renderMessages((res && res.ok) ? res.items : [], true);

    const head = await api.conversation_head(id);
    if (head && head.ok && head.item) {
      S.head = head.item;
      $("#chat-sub").textContent =
        `${head.item.kind_label || ""} · ${fmtNum(head.item.msg_count)} 条 · ${head.item.range_text || ""}`;
      const first = head.item.first_time, last = head.item.last_time;
      if (first && last) {
        const iso = (ts) => {
          const d = new Date(ts * 1000);
          return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-` +
            `${String(d.getDate()).padStart(2, "0")}`;
        };
        $("#d-from").min = iso(first);
        $("#d-from").max = iso(last);
        $("#d-to").min = iso(first);
        $("#d-to").max = iso(last);
        if (!$("#d-from").value) $("#d-from").value = iso(first);
        if (!$("#d-to").value) $("#d-to").value = iso(last);
      }
    }
    refreshRangeCount();
    if (window.innerWidth < 900) setView("chats");
  }

  function renderMessages(items, replace) {
    const box = $("#msg-list");
    if (replace) box.innerHTML = "";
    if (!items.length && replace) {
      box.innerHTML = '<div class="conv-empty">这个会话没有可显示的消息</div>';
      return;
    }

    const frag = document.createDocumentFragment();
    let lastDay = replace ? "" : (S.lastDay || "");
    let prevKey = replace ? null : (S.prevKey || null);

    items.forEach((m, i) => {
      const dk = dayKey(m.time);
      const newDay = dk !== lastDay;
      if (newDay) {
        const day = document.createElement("div");
        day.className = "day";
        day.innerHTML = `<span>${esc(dayLabel(m.time))}</span>`;
        frag.appendChild(day);
        lastDay = dk;
        prevKey = null;
      }

      const key = m.is_self ? "__self" : (m.sender || "__unknown");
      const cont = prevKey === key;
      const next = items[i + 1];
      const isLast = !next || next.sender !== m.sender ||
        (m.is_self !== next.is_self) || dayKey(next.time) !== dk;

      frag.appendChild(bubble(m, cont, isLast));
      prevKey = key;
    });
    S.lastDay = lastDay;
    S.prevKey = prevKey;

    if (replace) {
      box.appendChild(frag);
      box.scrollTop = box.scrollHeight;
    } else {
      const prevH = box.scrollHeight;
      box.insertBefore(frag, box.firstChild);
      box.scrollTop = box.scrollHeight - prevH;
    }
    S.oldestTime = items.length ? items[0].time : S.oldestTime;
    prefetchImages(replace ? 8 : 3);
  }

  /* 渲染完先把靠前的几张图直接拉出来，不等 IntersectionObserver 回调，
     免得用户看到一屏「图片」占位还以为没解出来 */
  function prefetchImages(limit) {
    $$("#msg-list .bubble.img-b").slice(0, limit).forEach((b) => loadImage(b));
  }

  function hhmm(ts) {
    const d = new Date(ts * 1000);
    return `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
  }

  const SYSTEM_KINDS = ["system", "friend_request"];

  /* 图片消息：滚到附近就解密，点一下看大图。
     观察的是气泡而不是 img——img 还没加载时是 hidden 的，
     display:none 的元素不会被 IntersectionObserver 判为可见。
     root 用视口而不是 #msg-list：列表有时是外层在滚，指定元素当 root
     会让「可见」按元素自身算，结果一堆图永远不触发，得手动点一下才出来。 */
  const imgObserver = ("IntersectionObserver" in window)
    ? new IntersectionObserver((entries) => {
      entries.forEach((e) => {
        if (!e.isIntersecting) return;
        imgObserver.unobserve(e.target);
        loadImage(e.target);
      });
    }, { rootMargin: "700px 0px" })
    : null;

  /* 图片解密是 CPU 活，一次只放 3 个并发，剩下的排队，
     否则首屏十几张图会互相抢线程，连带把消息列表的其它请求拖慢 */
  let imgLoading = 0;
  const imgQueue = [];
  function pumpImgQueue() {
    while (imgLoading < 3 && imgQueue.length) {
      const b = imgQueue.shift();
      imgLoading++;
      loadImageNow(b).finally(() => { imgLoading--; pumpImgQueue(); });
    }
  }

  function loadImage(bubble) {
    const img = bubble.querySelector && bubble.querySelector("img.msg-img");
    if (!img || img.dataset.loaded) return;
    img.dataset.loaded = "1";
    imgQueue.push(bubble);
    pumpImgQueue();
  }

  async function loadImageNow(bubble) {
    const img0 = bubble.querySelector && bubble.querySelector("img.msg-img");
    if (!img0) return;
    const mid = img0.dataset.mid;
    const res = await api.image_of(Number(mid), 460);
    // 等待期间列表可能整体重绘过，按 mid 找回当前 DOM 节点，别再写进已经废弃的气泡
    const live = document.querySelector(`#msg-list img.msg-img[data-mid="${mid}"]`) || img0;
    const liveBubble = live.closest(".bubble") || bubble;
    const ph = liveBubble.querySelector(".img-ph");
    live.dataset.loaded = "1";
    if (res && res.ok && res.src) {
      live.src = res.src;
      live.hidden = false;
      if (ph) ph.remove();
    } else if (ph) {
      ph.textContent = (res && res.error) || "图片打不开";
    }
  }

  function hookImage(el) {
    const img = el.querySelector("img.msg-img");
    if (!img) return;
    const bubbleEl = img.closest(".bubble") || img;
    img.addEventListener("click", () => {
      // 还没出图时点一下当作「重试」，别弹一个空的灯箱
      if (img.hidden || !img.src) {
        delete img.dataset.loaded;
        loadImage(bubbleEl);
        return;
      }
      openLightbox(img.src, img.dataset.mid);
    });
    if (imgObserver) imgObserver.observe(bubbleEl);
    else loadImage(bubbleEl);
    const ph = bubbleEl.querySelector(".img-ph");
    if (ph && !ph.dataset.hooked) {
      ph.dataset.hooked = "1";
      ph.title = "点一下重新解一次";
      ph.addEventListener("click", () => { delete img.dataset.loaded; loadImage(bubbleEl); });
    }
  }

  /* 拿到密钥后，把已经渲染出来的图片占位重新拉一遍 */
  function refreshMessagesIfImage() {
    $$("#msg-list .bubble.img-b").forEach((b) => {
      const img = b.querySelector("img.msg-img");
      if (!img || img.hidden) {
        if (img) delete img.dataset.loaded;
        loadImage(b);
      }
    });
  }

  function openLightbox(src, mid) {
    let box = $("#lightbox");
    if (!box) {
      box = document.createElement("div");
      box.id = "lightbox";
      box.className = "lightbox";
      box.innerHTML = '<img alt="图片"><button class="lb-close" aria-label="关闭">&#215;</button>';
      document.body.appendChild(box);
      box.addEventListener("click", (e) => {
        if (e.target === box || e.target.classList.contains("lb-close")) {
          box.classList.remove("on");
        }
      });
      document.addEventListener("keydown", (e) => {
        if (e.key === "Escape") box.classList.remove("on");
      });
    }
    const big = box.querySelector("img");
    big.src = src;
    box.classList.add("on");
    api.image_of(Number(mid), 1600).then((res) => {
      if (res && res.ok && res.src && box.classList.contains("on")) big.src = res.src;
    });
  }

  function bubble(m, cont, isLast) {
    if (SYSTEM_KINDS.includes(m.kind)) {
      const row = document.createElement("div");
      row.className = "sys-row";
      row.innerHTML = `<div class="sys-pill">${esc(m.text || "系统消息")}</div>`;
      return row;
    }

    const el = document.createElement("div");
    el.className = "msg" + (m.is_self ? " self" : "") + (cont ? " cont" : "");

    const isPh = m.kind !== "text";
    const who = (m.is_self || cont) ? ""
      : `<div class="who">${esc(m.sender_name || m.sender || "")}</div>`;
    const isImg = m.kind === "image";

    el.innerHTML = `
      <div class="av">${initial(m.sender_name || m.sender || "?")}</div>
      <div class="wrap">
        ${who}
        ${isImg
          ? `<div class="bubble img-b"><img class="msg-img" data-mid="${m.id}" alt="图片" loading="lazy" hidden><span class="img-ph">图片</span></div>`
          : `<div class="bubble${isPh ? " ph" : ""}">${esc(m.text || "（空）")}</div>`}
        ${isLast ? `<div class="mtime">${hhmm(m.time)}</div>` : ""}
      </div>
      <button class="copy-btn" title="复制这条消息" aria-label="复制这条消息">
        <svg class="ico" aria-hidden="true"><use href="#i-copy"/></svg>
      </button>`;

    if (isImg) hookImage(el);

    const btn = el.querySelector(".copy-btn");
    btn.addEventListener("click", async (e) => {
      e.stopPropagation();
      const line = `[${m.time_text}] ${m.sender_name || m.sender || ""}：${m.text || ""}`;
      if (await copy(line)) {
        btn.classList.add("done");
        toast("已复制这一条");
        setTimeout(() => btn.classList.remove("done"), 1400);
      } else {
        toast("复制失败，试试手动选中");
      }
    });

    return el;
  }

  /* ------------------------------------------------ 视图切换 */
  function setView(v) {
    S.view = v;
    $$(".sidebar-item[data-view]").forEach((b) => {
      if (b.dataset.view === v) b.setAttribute("aria-current", "page");
      else b.removeAttribute("aria-current");
    });
    $$(".tab[data-view]").forEach((b) => {
      if (b.dataset.view === v) b.setAttribute("aria-current", "page");
      else b.removeAttribute("aria-current");
    });

    ["chats", "search", "export", "settings", "onboard"].forEach((name) => {
      const el = $("#view-" + name);
      if (el) el.classList.toggle("hidden", name !== v);
    });

    if (v !== "chats") document.body.classList.remove("chat-open");
    if (v === "search") setTimeout(() => $("#search-input").focus(), 60);
    if (v === "export") {
      renderScopeHint();
      renderFmtHint();
      setCompress(S.x.compress || "none");
      setEncrypt(S.x.encrypt || false);
      refreshExportCount();
      loadKeys(S.keysRevealed);
    }
    if (v === "onboard") prepareOnboard();
    if (v === "settings") { loadSettings(); loadCache(); }
  }

  /* ------------------------------------------------ 上滚加载 */
  $("#msg-list").addEventListener("scroll", debounce(async function () {
    if (!S.conv || S.loading || S.noMore) return;
    if (this.scrollTop > 40) return;
    S.loading = true;
    const kw = ($("#msg-filter").value || "").trim();
    const r = S.range;
    const res = await api.messages(S.conv.id, S.oldestTime, 60, kw,
                                   r.since, r.until, selectedKinds());
    if (res && res.ok && res.items.length) {
      renderMessages(res.items, false);
      if (res.items.length < 60) S.noMore = true;
    } else {
      S.noMore = true;
    }
    S.loading = false;
  }, 120));

  $("#conv-filter").addEventListener("input", debounce(loadConvs, 220));
  $("#msg-filter").addEventListener("input", debounce(() => {
    if (S.conv) openConv(S.conv.id);
  }, 320));

  /* ------------------------------------------------ 日期范围条 */
  function syncChatSub(count) {
    const el = $("#chat-sub");
    const h = S.head;
    if (!el || !h) return;
    const kind = h.kind_label || "";
    const all = S.range.key === "all";
    if (all || count === null || count === undefined) {
      el.textContent = `${kind} · ${fmtNum(h.msg_count)} 条 · ${h.range_text || ""}`;
      return;
    }
    el.textContent = `${kind} · 共 ${fmtNum(h.msg_count)} 条 · 当前范围 ${fmtNum(count)} 条`;
  }

  function refreshRangeCount() {
    const el = $("#range-count");
    if (!el) return;
    if (!S.conv) { el.textContent = ""; return; }
    api.range_count(S.conv.id, S.range.since, S.range.until, selectedKinds())
      .then((res) => {
        if (!res || !res.ok) { el.textContent = ""; syncChatSub(null); return; }
        el.textContent = `${RANGE_LABEL[S.range.key] || "所选范围"} · ${fmtNum(res.count)} 条`;
        syncChatSub(res.count);
      });
  }

  function applyRange(key) {
    S.range.key = key;
    $$("#range-chips .chip").forEach((b) =>
      b.classList.toggle("is-on", b.dataset.range === key));
    $("#date-custom").classList.toggle("hidden", key !== "custom");
    const r = rangeTimes(key, $("#d-from").value, $("#d-to").value);
    S.range.since = r.since;
    S.range.until = r.until;
    if (S.conv) openConv(S.conv.id);
    else refreshRangeCount();
  }

  $$("#range-chips .chip").forEach((b) =>
    b.addEventListener("click", () => applyRange(b.dataset.range)));

  ["#d-from", "#d-to"].forEach((sel) => {
    $(sel).addEventListener("change", () => {
      if (S.range.key === "custom") applyRange("custom");
    });
  });

  $("#btn-back").addEventListener("click", () => {
    document.body.classList.remove("chat-open");
  });

  /* 复制整段 / 导出本会话 */
  $("#btn-copy-conv").addEventListener("click", async () => {
    if (!S.conv) return;
    const btn = $("#btn-copy-conv");
    btn.disabled = true;
    btn.textContent = "整理中…";
    const res = await api.conversation_text(S.conv.id, 1500000,
                                            S.range.since, S.range.until, selectedKinds());
    btn.disabled = false;
    btn.textContent = "复制全部";
    if (!res || !res.ok) { toast("复制失败：" + ((res && res.error) || "")); return; }
    if (await copy(res.text)) {
      const cut = res.chars >= 1500000 ? "（记录太长，只复制了最近 150 万字）" : "";
      toast(`已复制 ${fmtNum(res.chars)} 字${cut}`);
    } else {
      toast("复制失败，试试导出成文件");
    }
  });

  $("#btn-export-conv").addEventListener("click", () => {
    if (!S.conv) return;
    S.x.scope = "current";
    setView("export");
    reflectScope();
  });

  /* ------------------------------------------------ 搜索 */
  $("#search-input").addEventListener("input", debounce(async function () {
    const q = this.value.trim();
    const box = $("#search-results");
    const meta = $("#search-meta");
    if (q.length < 2) {
      box.innerHTML = '<div class="conv-empty">输入两个字以上开始搜索</div>';
      meta.textContent = "";
      return;
    }
    box.innerHTML = '<div class="conv-empty">搜索中…</div>';
    const res = await api.search(q, 80, 0);
    if (!res || !res.ok) {
      box.innerHTML = `<div class="conv-empty">${esc((res && res.error) || "搜索失败")}</div>`;
      return;
    }
    meta.textContent = `${fmtNum(res.items.length)} 条 · ${res.elapsed_ms} ms · ` +
      (res.mode === "fts" ? "全文索引" : "模糊匹配");
    if (!res.items.length) {
      box.innerHTML = '<div class="conv-empty">没有找到</div>';
      return;
    }
    box.innerHTML = res.items.map((m) => `
      <div class="hit" data-conv="${m.conv_id}" data-time="${m.time}">
        <div class="h-top">
          <span>${esc(m.conv_name || "")}　·　${esc(m.sender_name || m.sender || "")}</span>
          <span>${esc(m.time_text || "")}</span>
        </div>
        <div class="h-body">${highlight(m.text || "", q)}</div>
      </div>`).join("");

    $$(".hit", box).forEach((el) =>
      el.addEventListener("click", async () => {
        const cid = Number(el.dataset.conv);
        if (!S.convs.find((c) => c.id === cid)) {
          const r = await api.conversations("", 500);
          S.convs = (r && r.ok) ? r.items : S.convs;
        }
        await openConv(cid);
        setView("chats");
      }));
  }, 280));

  /* ------------------------------------------------ 导出 */
  function reflectScope() {
    $$("#seg-scope button").forEach((b) =>
      b.setAttribute("aria-pressed", String(b.dataset.scope === S.x.scope)));
    renderScopeHint();
    refreshExportCount();
  }

  function renderScopeHint() {
    const hint = $("#scope-hint");
    if (!hint) return;
    const btnCur = $('#seg-scope button[data-scope="current"]');
    if (btnCur) btnCur.disabled = !S.conv;
    if (S.x.scope === "current") {
      hint.textContent = S.conv
        ? `只导出「${S.conv.display_name || S.conv.username}」，约 ${fmtNum(S.conv.msg_count)} 条消息。`
        : "还没有选中会话，先在「会话」里点开一个。";
    } else {
      const s = S.stats || {};
      hint.textContent = s.messages
        ? `导出全部 ${fmtNum(s.conversations)} 个会话、${fmtNum(s.messages)} 条消息。`
        : "导出归档里的全部会话。";
    }
  }

  function renderFmtHint() {
    $("#fmt-hint").textContent = FMT_HINT[S.x.fmt] || "";
  }

  $$("#seg-scope button").forEach((b) => b.addEventListener("click", () => {
    if (b.disabled) return;
    S.x.scope = b.dataset.scope;
    reflectScope();
  }));

  $$("#seg-fmt button").forEach((b) => b.addEventListener("click", () => {
    S.x.fmt = b.dataset.fmt;
    $$("#seg-fmt button").forEach((x) =>
      x.setAttribute("aria-pressed", String(x.dataset.fmt === S.x.fmt)));
    renderFmtHint();
  }));

  /* ---------- 加密 ---------- */
  function setEncrypt(on) {
    S.x.encrypt = !!on;
    $$("#seg-encrypt button").forEach((b) =>
      b.setAttribute("aria-pressed", String((b.dataset.enc === "1") === S.x.encrypt)));
    $("#pwd-box").classList.toggle("hidden", !S.x.encrypt);
    const hint = $("#enc-hint");
    if (hint) {
      hint.textContent = S.x.encrypt
        ? "加密：导出包用 AES-256 加密，打开时必须输这串密码；明文不留在磁盘上。"
        : "不加密：导出后双击就能打开，谁拿到文件都能看。";
    }
    if (S.x.encrypt) setTimeout(() => $("#pwd").focus(), 60);
  }

  $$("#seg-encrypt button").forEach((b) =>
    b.addEventListener("click", () => setEncrypt(b.dataset.enc === "1")));

  /* ---------- 压缩方式 ---------- */
  function setCompress(key) {
    S.x.compress = key;
    $$("#seg-compress button").forEach((b) =>
      b.setAttribute("aria-pressed", String(b.dataset.compress === key)));
    $("#compress-hint").textContent = COMPRESS_HINT[key] || "";
  }

  $$("#seg-compress button").forEach((b) =>
    b.addEventListener("click", () => setCompress(b.dataset.compress)));

  /* ---------- 导出页的时间范围 ---------- */
  function applyExportRange(key) {
    S.x.range = key;
    $$("#x-range-chips .chip").forEach((b) =>
      b.classList.toggle("is-on", b.dataset.range === key));
    $("#x-date-custom").classList.toggle("hidden", key !== "custom");
    const r = rangeTimes(key, $("#x-from").value, $("#x-to").value);
    S.x.since = r.since;
    S.x.until = r.until;
    refreshExportCount();
  }

  $$("#x-range-chips .chip").forEach((b) =>
    b.addEventListener("click", () => applyExportRange(b.dataset.range)));

  ["#x-from", "#x-to"].forEach((sel) => {
    $(sel).addEventListener("change", () => {
      if (S.x.range === "custom") applyExportRange("custom");
    });
  });

  let exportCountTimer = null;

  function refreshExportCount() {
    const hint = $("#x-range-hint");
    if (!hint) return;
    if (exportCountTimer) clearTimeout(exportCountTimer);
    exportCountTimer = setTimeout(async () => {
      const conv = (S.x.scope === "current" && S.conv) ? S.conv.id : 0;
      const res = await api.range_count(conv, S.x.since, S.x.until, selectedKinds());
      const n = (res && res.ok) ? res.count : 0;
      hint.textContent = `${RANGE_LABEL[S.x.range] || "所选范围"} · ` +
        `这个范围里有 ${fmtNum(n)} 条消息`;
    }, 180);
  }

  /* ---------- 密钥卡 ---------- */
  async function loadKeys(reveal) {
    const info = await api.keys_info(!!reveal);
    S.keys = info;
    const box = $("#key-detail");
    if (!info || !info.ok) {
      $("#key-count").textContent = "未获取";
      $("#key-wxid").textContent = "—";
      $("#key-fp").textContent = "—";
      box.classList.add("hidden");
      return;
    }
    $("#key-count").textContent = info.count ? `${info.count} 把` : "未获取";
    $("#key-wxid").textContent = info.wxid || "—";
    const fp = (info.items && info.items[0] && info.items[0].fingerprint) || "";
    $("#key-fp").textContent = fp ? fp.slice(0, 8) : "—";
    if (reveal && info.items && info.items.length) {
      box.classList.remove("hidden");
      box.innerHTML = info.items.map((it) =>
        `<div class="k-row"><span class="k-rel">${esc(it.rel)}</span>` +
        `<span>${esc(it.key)}</span></div>`).join("");
      $("#btn-key-reveal").textContent = "隐藏明文";
    } else {
      box.classList.add("hidden");
      box.innerHTML = "";
      $("#btn-key-reveal").textContent = "显示明文";
    }
  }

  $("#btn-key-reveal").addEventListener("click", () => {
    S.keysRevealed = !S.keysRevealed;
    loadKeys(S.keysRevealed);
    if (S.keysRevealed && S.keys && S.keys.count) {
      toast(`已显示 ${S.keys.count} 把密钥，别截屏外发`);
    }
  });

  $("#btn-key-export").addEventListener("click", async () => {
    let pwd = "";
    if (S.x.encrypt) {
      pwd = $("#pwd").value;
      if (pwd.length < 6) {
        toast("密码至少 6 位，先设好再导出密钥");
        $("#pwd").focus();
        return;
      }
    }
    const res = await api.keys_export(pwd);
    if (!res || !res.ok) { toast((res && res.error) || "导出失败"); return; }
    toast(pwd ? "密钥已加密导出" : "密钥已导出为明文，请妥善保管");
  });

  /* ---------- 图片密钥 ---------- */
  function renderImgKey(st) {
    const el = $("#imgkey-state");
    const btn = $("#btn-imgkey");
    if (!el) return;
    if (st && st.has_key) {
      el.textContent = st.source === "kvcomm"
        ? `已获取 · 来自微信 kvcomm（code ${st.code ?? "—"}）`
        : "已获取 · 内存扫描";
      btn.textContent = "重新获取";
      btn.disabled = false;
    } else if (st && st.running) {
      el.textContent = "扫描中 · 请在微信里点开两三张大图";
      btn.textContent = "扫描中…";
      btn.disabled = true;
    } else {
      el.textContent = (st && st.kvcomm)
        ? "未获取 · 点一下就能从微信配置里算出来"
        : "未获取 · 新版图片会显示成占位卡";
      btn.textContent = "获取";
      btn.disabled = false;
    }
  }

  async function refreshImgKey() {
    const st = await api.keygrab_status();
    renderImgKey(st);
    return st;
  }

  let imgKeyTimer = null;

  $("#btn-imgkey").addEventListener("click", async () => {
    const res = await api.keygrab_start();
    if (!res || !res.ok) {
      toast((res && res.error) || "启动失败");
      return;
    }
    if (res.already) {
      toast("密钥已经在了");
      refreshImgKey();
      return;
    }
    if (res.done) {
      toast(`图片密钥已获取（code ${res.code}），聊天里的图片能看了`);
      refreshImgKey();
      refreshMessagesIfImage();
      return;
    }
    toast("开始扫描，现在请在微信里点开几张大图");
    refreshImgKey();
    if (imgKeyTimer) clearInterval(imgKeyTimer);
    imgKeyTimer = setInterval(async () => {
      const st = await refreshImgKey();
      if (st && st.has_key) {
        clearInterval(imgKeyTimer);
        imgKeyTimer = null;
        toast("密钥已获取");
        refreshMessagesIfImage();
      }
    }, 2500);
  });

  $("#btn-export").addEventListener("click", async () => {
    if (S.exporting) return;

    if (S.x.scope === "current" && !S.conv) {
      toast("先选一个会话");
      return;
    }

    let password = "";
    if (S.x.encrypt) {
      const p1 = $("#pwd").value;
      const p2 = $("#pwd2").value;
      if (p1.length < 6) { toast("密码至少 6 位"); $("#pwd").focus(); return; }
      if (p1 !== p2) { toast("两次输入的密码不一致"); $("#pwd2").focus(); return; }
      password = p1;
    }

    const ids = S.x.scope === "current" ? [S.conv.id] : null;
    const btn = $("#btn-export");
    btn.disabled = true;
    btn.textContent = "导出中…";
    S.exporting = true;
    $("#export-result").classList.add("hidden");
    $("#export-error").classList.add("hidden");
    $("#export-progress").classList.remove("hidden");
    $("#export-bar").style.width = "0%";
    $("#export-task").textContent = "正在准备…";

    const res = await api.export_start(ids, S.x.fmt, password,
                                       S.x.since, S.x.until, selectedKinds(),
                                       S.x.compress);
    if (!res || !res.ok) {
      S.exporting = false;
      btn.disabled = false;
      btn.textContent = "开始导出";
      $("#export-progress").classList.add("hidden");
      showExportError((res && res.error) || "无法启动导出");
    }
  });

  function onExportProgress(ev) {
    if (!S.exporting) return;
    const pct = ev.total ? (ev.current / ev.total) * 100 : 0;
    $("#export-bar").style.width = Math.min(100, pct) + "%";
    $("#export-task").textContent = ev.total
      ? `${fmtNum(ev.current)} / ${fmtNum(ev.total)} 条`
      : `已写入 ${fmtNum(ev.current)} 条`;
  }

  function onExportDone(result) {
    S.exporting = false;
    const btn = $("#btn-export");
    btn.disabled = false;
    btn.textContent = "开始导出";
    $("#export-progress").classList.add("hidden");

    if (!result || !result.ok) {
      showExportError((result && result.error) || "导出失败");
      return;
    }

    S.lastExport = result;
    $("#export-bar").style.width = "100%";
    $("#result-name").textContent = result.name;
    const bits = [
      `${fmtNum(result.count)} 条消息`,
      `${fmtNum(result.conversations)} 个会话`,
      result.size,
    ];
    if (result.raw_bytes && result.bytes && result.bytes < result.raw_bytes * 0.98) {
      bits.push(`压缩到 ${Math.round((result.ratio || 1) * 100)}%`);
    } else if (result.compress === "zip") {
      bits.push("标准 ZIP");
    } else if (result.compress === "ultra") {
      bits.push("超级压缩");
    }
    bits.push(result.encrypted ? "已加密（AES-256）" : "明文");
    $("#result-meta").textContent = bits.join("　·　");
    $("#export-result").classList.remove("hidden");
    $("#export-error").classList.add("hidden");
    if (S.x.encrypt) { $("#pwd").value = ""; $("#pwd2").value = ""; }
  }

  function showExportError(text) {
    $("#export-error-text").textContent = text;
    $("#export-error").classList.remove("hidden");
    $("#export-result").classList.add("hidden");
    $("#export-progress").classList.add("hidden");
  }

  $("#btn-open-exports").addEventListener("click", () => {
    if (S.lastExport && S.lastExport.path) api.open_path(S.lastExport.path);
    else api.open_path("");
  });

  /* ------------------------------------------------ 设置 */
  async function loadSettings() {
    await loadStats();
    const s = S.stats || {};
    const last = s.last_sync
      ? new Date(s.last_sync * 1000).toLocaleString("zh-CN")
      : "—";
    $("#info-list").innerHTML = `
      <div class="list-row"><span>微信账号</span><span class="t-secondary mono">${esc(s.wxid || "—")}</span></div>
      <div class="list-row"><span>消息总数</span><span class="t-secondary mono">${fmtNum(s.messages)}</span></div>
      <div class="list-row"><span>会话</span><span class="t-secondary mono">${fmtNum(s.conversations)}</span></div>
      <div class="list-row"><span>联系人</span><span class="t-secondary mono">${fmtNum(s.contacts)}</span></div>
      <div class="list-row"><span>归档库</span><span class="t-secondary mono">${esc(s.archive_size || "—")}</span></div>
      <div class="list-row"><span>上次同步</span><span class="t-secondary">${esc(last)}</span></div>`;
    loadSettingImgKey();
    await loadSchedule();
  }

  /* 设置页的图片密钥一行：让「为什么有些图看不了」在界面里就有答案 */
  async function loadSettingImgKey() {
    const el = $("#set-imgkey");
    if (!el) return;
    const st = await api.keygrab_status();
    if (st && st.has_key) {
      el.textContent = st.source === "kvcomm" ? "已获取 · 来自微信 kvcomm" : "已获取 · 内存扫描";
    } else {
      el.textContent = "未获取 · 到导出页点「获取」";
    }
  }

  async function loadSchedule() {
    const box = $("#sched-status");
    const res = await api.schedule_status();
    if (!res || !res.ok) {
      box.innerHTML = `<span class="off">读取失败：${esc((res && res.error) || "")}</span>`;
      return;
    }
    const on = !!res.enabled;
    $("#sched-on").setAttribute("aria-checked", String(on));
    if (res.interval_hours) {
      const sel = $("#sched-interval");
      const v = String(res.interval_hours);
      if ([...sel.options].some((o) => o.value === v)) sel.value = v;
    }
    const bits = [`状态：<span class="${on ? "on" : "off"}">${on ? "已启用" : "未启用"}</span>`];
    if (on) {
      if (res.interval_hours) bits.push(`间隔：每 ${res.interval_hours} 小时`);
      if (res.next_run) bits.push(`下次运行：${esc(res.next_run)}`);
      if (res.last_run) {
        bits.push(`上次运行：${esc(res.last_run)}` +
          (res.last_result ? `（结果 ${esc(res.last_result)}）` : ""));
      }
    }
    box.innerHTML = bits.join("<br>");
  }

  $("#sched-on").addEventListener("click", () => {
    const cur = $("#sched-on").getAttribute("aria-checked") === "true";
    $("#sched-on").setAttribute("aria-checked", String(!cur));
  });

  $("#btn-sched-save").addEventListener("click", async () => {
    const btn = $("#btn-sched-save");
    const want = $("#sched-on").getAttribute("aria-checked") === "true";
    btn.disabled = true;
    btn.textContent = "保存中…";
    const interval = Number($("#sched-interval").value) || 6;
    const res = want ? await api.schedule_enable(interval) : await api.schedule_disable();
    btn.disabled = false;
    btn.textContent = "保存定时设置";
    if (!res || !res.ok) {
      toast("保存失败：" + ((res && res.error) || "未知原因"));
      return;
    }
    toast(want ? `已启用，每 ${interval} 小时自动备份一次` : "已关闭自动备份");
    await loadSchedule();
  });

  $("#btn-sched-run").addEventListener("click", async () => {
    const res = await api.schedule_run_now();
    if (!res || !res.ok) {
      toast("启动失败：" + ((res && res.error) || "任务可能还没启用"));
      return;
    }
    toast("已在后台开始，稍后回来看状态");
  });

  $("#btn-resync").addEventListener("click", async () => {
    if (!confirm("重新同步会再扫一遍微信数据，补齐新增的消息。可能需要几分钟。继续？")) return;
    setView("onboard");
    await startFlow();
  });

  $("#btn-open-data").addEventListener("click", () => api.open_data_dir());

  /** 品牌区的仓库链接：交给系统浏览器打开，避免在窗口内跳走 */
  const brandRepo = $("#brand-repo");
  if (brandRepo) {
    brandRepo.addEventListener("click", (ev) => {
      ev.preventDefault();
      api.open_repo();
    });
  }

  /** 版本号只有一处真相（wxarchive/version.py），这里只负责显示 */
  async function fillVersion() {
    const r = await api.about();
    if (!r || !r.version) return;
    const v = "v" + r.version;
    const a = $("#brand-ver");
    if (a) a.textContent = `${v} · ${r.author || ""}`;
    const b = $("#ob-ver");
    if (b) b.textContent = `${v}　·　${r.author || ""}`;
    const c = $("#set-ver");
    if (c) c.textContent = r.version;
    const d = $("#set-author");
    if (d && r.author) d.textContent = r.author;
    const e = $("#set-license");
    if (e && r.license) e.textContent = r.license;
    const f = $("#brand-repo");
    if (f && r.repo) { f.href = r.repo; f.title = r.repo; }
    document.title = `云微信备份 ${v}`;
  }

  async function loadCache() {
    const el = $("#cache-size");
    if (!el) return;
    const r = await api.cache_info();
    if (!r || !r.ok) { el.textContent = "—"; return; }
    el.textContent = r.total ? r.total_text : "空";
  }

  $("#btn-clear-cache").addEventListener("click", async () => {
    const btn = $("#btn-clear-cache");
    if (btn.disabled) return;
    btn.disabled = true;
    const label = $("#cache-size");
    if (label) label.textContent = "清理中…";
    const r = await api.clear_cache();
    btn.disabled = false;
    if (!r || !r.ok) {
      toast("清理失败：" + ((r && r.error) || "未知原因"));
      if (label) label.textContent = "—";
      return;
    }
    toast(r.freed ? `已释放 ${r.freed_text}` : "没有可清理的内容");
    await loadCache();
  });

  $("#btn-enter").addEventListener("click", async () => {
    await loadStats();
    await loadConvs();
    setView("chats");
  });

  /* ------------------------------------------------ 导航绑定 */
  $$(".sidebar-item[data-view]").forEach((b) =>
    b.addEventListener("click", () => setView(b.dataset.view)));
  $$(".tab[data-view]").forEach((b) =>
    b.addEventListener("click", () => setView(b.dataset.view)));

  $("#btn-scan").addEventListener("click", startFlow);
  bindScope();

  $("#btn-retry").addEventListener("click", () => {
    S.scanning = false;
    showStage(introEl);
    updateScopeHint();
  });

  /* 快捷键：Ctrl/Cmd + K 直达搜索 */
  window.addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
      if (document.body.classList.contains("in-app")) {
        e.preventDefault();
        setView("search");
      }
    }
    if (e.key === "Escape" && document.body.classList.contains("chat-open")) {
      document.body.classList.remove("chat-open");
    }
  });

  /* ------------------------------------------------ 启动 */
  window.addEventListener("DOMContentLoaded", async () => {
    connectEvents();
    fillVersion();
    refreshImgKey();
    const s = await api.stats();
    const hasData = !!(s && s.ok && s.messages > 0);

    const target = (location.hash || "").replace("#", "");
    const known = ["chats", "search", "export", "settings", "onboard"];
    const startView = known.includes(target) ? target : (hasData ? "chats" : "onboard");

    try {
      await enterMain(startView);
      if (target.startsWith("conv=")) {
        const id = Number(target.slice(5));
        if (id) await openConv(id);
      }
    } catch (err) {
      // 首次运行还没有归档库时，主界面可能取不到数据，别让引导页跟着消失
      console.error("启动时加载数据失败：", err);
      document.body.classList.add("in-app");
      $("#app").classList.remove("hidden");
      setView(hasData ? "chats" : "onboard");
    }
  });
})();