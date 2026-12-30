(() => {
  "use strict";
  const D = window.__SIGNAL_DATA__ || { meta: {}, screener: [], backtest: {}, universe: [] };
  const META = D.meta || {};
  const TFS = META.timeframes || [];
  const TF_IDS = TFS.map(t => t.id);
  const IND_NAMES = META.ind_names || ["Momentum","ROC","MACD","TSI","RSI","Supertrend","EMA50/200","ADX"];
  const IND_LABELS = META.ind_labels || [];
  const IND_REASONS = META.ind_reasons || [];
  const DEF_MIN_BUY = META.min_buy || 3;
  const DEF_MIN_SELL = META.min_sell || 2;

  const LS_TRADES = "signal_trades_v1";
  const LS_ALLOC = "signal_bt_alloc_v1";
  const LS_PREFS = "signal_ui_prefs_v1";
  const LS_SCORE = "signal_score_cfg_v1";
  const LS_BTSL = "signal_bt_sl_v1";
  const LS_WL = "signal_watchlist_v1";
  const LS_METALS = "signal_metals_v3";

  const LIVE_MAP = new Map();
  for (const r of (D.screener || [])) LIVE_MAP.set(r.t, r);
  const UNI_MAP = new Map();
  for (const u of (D.universe || [])) UNI_MAP.set(u.t, u);

  const BT_TRADE_CACHE = new Map();
  const BT_TRADE_LOADING = new Set();
  const BT_TRADE_ERR = new Map();
  const BT_SUMMARY_STATE = { status: "idle", err: "" };

  const ALL_SECTORS = [...new Set([
    ...(D.universe || []).map(u => u.sec),
    ...(D.screener || []).map(r => r.sec),
  ].filter(Boolean))].sort();

  const state = {
    page: "screener",
    trades: loadTrades(),
    alloc: loadAlloc(),
    prefs: loadPrefs(),
    scoreCfg: loadScoreCfg(),
    btSl: loadBtSl(),
    watchlist: loadWatchlist(),
    metalsCfg: loadMetalsCfg(),
    metalsNewsCat: { gold: "All" },
    metalsMounted: { gold: false },
    expandedSc: new Set(),
    expandedBt: new Set(),
    selectedBtTf: {},
    btTradeUi: {},
    btModal: null,
    sc: { page: 1, sort: "sig", dir: "a", sector: "", cap: "", sig: "", size: 50 },
    bt: { page: 1, tf: "BEST", sort: "net_desc", sector: "", cap: "", size: 50, edgeOnly: false },
    uni: { page: 1, sort: "sc", dir: "d", sector: "", cap: "", gate: "", size: 50 },
    tr: { status: "", tf: "" },
    guideSim: { inds: ["B","B","B","N","N","B","N","B"], mb: 3, ms: 2 },
    broker: {
      mode: "checking", // checking | static | offline | connected
      tokenConfigured: false,
      tokenMask: "",
      liveEnabled: false,
      maxOrderValue: 50000,
      bindHost: "",
      profile: null,
      funds: null,
      holdings: [],
      positions: [],
      orders: [],
      trades: [],
      tradeSegment: "EQUITY",
      subtab: "holdings", // holdings | positions | orders | trades
      authTab: "token", // token | totp
      msg: null, // { kind: "ok"|"err"|"info", text: "" }
      searchHits: [],
      quote: null,
      quoteMeta: null,
      margin: null,
      pendingAction: null,
      liveQuotesUpdated: "",
      liveQuotesCount: 0,
      order: {
        symbol: "RELIANCE.NS",
        securityId: "",
        exchange: "NSE",
        segment: "EQUITY",
        product: "CNC",
        txnType: "BUY",
        orderType: "LIMIT",
        qty: 1,
        limitPrice: "",
        remarks: "",
        dryRun: true,
        isAmo: false,
      },
    },
  };

  // ---------------- Storage Helpers ----------------
  function loadTrades() {
    try { const raw = JSON.parse(localStorage.getItem(LS_TRADES) || "[]"); return Array.isArray(raw) ? raw : []; } catch { return []; }
  }
  function saveTrades() { localStorage.setItem(LS_TRADES, JSON.stringify(state.trades)); updateTabCounts(); }
  function loadAlloc() {
    const v = parseFloat(localStorage.getItem(LS_ALLOC) || "");
    return (!isNaN(v) && v > 0) ? v : (META.default_alloc || 10000);
  }
  function saveAlloc(v) { state.alloc = v > 0 ? v : 10000; localStorage.setItem(LS_ALLOC, String(state.alloc)); }
  function loadPrefs() {
    try { const p = JSON.parse(localStorage.getItem(LS_PREFS) || "{}"); return { focusTf: p.focusTf || "1D", viewMode: p.viewMode || "matrix" }; }
    catch { return { focusTf: "1D", viewMode: "matrix" }; }
  }
  function savePrefs() { localStorage.setItem(LS_PREFS, JSON.stringify(state.prefs)); }
  function loadScoreCfg() {
    try {
      const p = JSON.parse(localStorage.getItem(LS_SCORE) || "{}");
      return {
        minBuy: Math.min(5, Math.max(1, parseInt(p.minBuy, 10) || DEF_MIN_BUY)),
        minSell: Math.min(5, Math.max(1, parseInt(p.minSell, 10) || DEF_MIN_SELL)),
      };
    } catch { return { minBuy: DEF_MIN_BUY, minSell: DEF_MIN_SELL }; }
  }
  function saveScoreCfg() { localStorage.setItem(LS_SCORE, JSON.stringify(state.scoreCfg)); }
  function loadBtSl() {
    try {
      const p = JSON.parse(localStorage.getItem(LS_BTSL) || "{}");
      return {
        fixedSl: Number(p.fixedSl) || 0,
        minHold: parseInt(p.minHold, 10) || 0,
        cooldown: parseInt(p.cooldown, 10) || 0,
        costPct: p.costPct != null ? (Number(p.costPct) || 0) : (Number(META.cost_pct) || 0),
      };
    } catch { return { fixedSl: 0, minHold: 0, cooldown: 0, costPct: 0 }; }
  }
  function saveBtSl() { localStorage.setItem(LS_BTSL, JSON.stringify(state.btSl)); }
  function loadWatchlist() {
    try { const a = JSON.parse(localStorage.getItem(LS_WL) || "[]"); return new Set(Array.isArray(a) ? a : []); } catch { return new Set(); }
  }
  function saveWatchlist() { localStorage.setItem(LS_WL, JSON.stringify([...state.watchlist].sort())); }
  function defaultMetalsCfg() {
    return {
      gold: {
        targetG: 1000,
        currentG: 0,
        avgBuyQar: "",
        sipQar: 1500,
        priceMode: "qatar",
        spreadPct: 1.5,
        customRateQar: "",
        purity: "22k",
        indiaDutyPct: 15,
        indiaGstPct: 3,
      },
    };
  }
  function loadMetalsCfg() {
    const def = defaultMetalsCfg();
    try {
      const rawV3 = localStorage.getItem(LS_METALS);
      if (rawV3) {
        const p = JSON.parse(rawV3);
        const g = p.gold || {};
        const mode = ["qatar", "spot", "custom"].includes(g.priceMode) ? g.priceMode : "qatar";
        const purity = ["24k", "22k", "21k", "18k"].includes(g.purity) ? g.purity : "22k";
        return { gold: { ...def.gold, ...g, priceMode: mode, purity } };
      }
      const rawV2 = localStorage.getItem("signal_metals_v2");
      if (rawV2) {
        const p2 = JSON.parse(rawV2);
        const g2 = p2.gold || {};
        const mode = ["qatar", "spot", "custom"].includes(g2.priceMode) ? g2.priceMode : "qatar";
        const migrated = { ...def.gold, ...g2, priceMode: mode, purity: "22k" };
        localStorage.setItem(LS_METALS, JSON.stringify({ gold: migrated }));
        return { gold: migrated };
      }
      const rawV1 = localStorage.getItem("signal_metals_v1");
      if (rawV1) {
        const p1 = JSON.parse(rawV1);
        const g1 = p1.gold || {};
        const migrated = {
          ...def.gold,
          targetG: Number(g1.targetG) > 0 ? Number(g1.targetG) : def.gold.targetG,
          currentG: Number(g1.currentG) >= 0 ? Number(g1.currentG) : def.gold.currentG,
          indiaDutyPct: g1.dutyPct != null && g1.dutyPct !== "" ? Number(g1.dutyPct) : def.gold.indiaDutyPct,
          indiaGstPct: g1.gstPct != null && g1.gstPct !== "" ? Number(g1.gstPct) : def.gold.indiaGstPct,
        };
        localStorage.setItem(LS_METALS, JSON.stringify({ gold: migrated }));
        return { gold: migrated };
      }
      return def;
    } catch { return def; }
  }
  function saveMetalsCfg() { localStorage.setItem(LS_METALS, JSON.stringify(state.metalsCfg)); }

  // ---------------- Dynamic Signal Threshold Evaluator ----------------
  function scoreToSig(bs, ss) {
    const mb = state.scoreCfg.minBuy, ms = state.scoreCfg.minSell;
    if (bs >= mb && bs > ss) return "B";
    if (ss >= ms && ss > bs) return "S";
    return "N";
  }
  function evalTf(tfObj) {
    if (!tfObj) return null;
    const isDefault = state.scoreCfg.minBuy === DEF_MIN_BUY && state.scoreCfg.minSell === DEF_MIN_SELL;
    if (isDefault) return tfObj;
    const hist = (tfObj.h || []).map(h => [scoreToSig(h[1] ?? 0, h[2] ?? 0), h[1] ?? 0, h[2] ?? 0, h[3] || ""]);
    const s = scoreToSig(tfObj.bs ?? 0, tfObj.ss ?? 0);
    const prevS = hist.length > 1 ? hist[1][0] : s;
    const ns = (s === "B" && prevS !== "B") ? "B" : (s === "S" && prevS !== "S") ? "S" : "";
    return { ...tfObj, s, ns, h: hist };
  }

  // ---------------- Formatting Helpers ----------------
  const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({ "&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;" }[c]));
  const safeUrl = u => { const s = String(u ?? "").trim(); return /^https?:\/\//i.test(s) ? s : ""; };
  const num = (v, d = 2) => (v == null || isNaN(v)) ? "—" : Number(v).toLocaleString("en-IN", { minimumFractionDigits: d, maximumFractionDigits: d });
  const inr = (v, showSign = false, d = 2) => {
    if (v == null || isNaN(v)) return "—";
    const s = Math.abs(v).toLocaleString("en-IN", { minimumFractionDigits: d, maximumFractionDigits: d });
    const sign = v < 0 ? "-" : (showSign && v > 0 ? "+" : "");
    return sign + "₹" + s;
  };
  const qar = (v, showSign = false, d = 2) => {
    if (v == null || isNaN(v)) return "—";
    const s = Math.abs(v).toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d });
    const sign = v < 0 ? "-" : (showSign && v > 0 ? "+" : "");
    return sign + "QAR " + s;
  };
  const usd = (v, d = 2, showSign = false) => {
    if (v == null || isNaN(v)) return "—";
    const s = Math.abs(v).toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d });
    const sign = v < 0 ? "-" : (showSign && v > 0 ? "+" : "");
    return sign + "$" + s;
  };
  const pct = (v, d = 2, showSign = true) => (v == null || isNaN(v)) ? "—" : ((showSign && v > 0) ? "+" : "") + Number(v).toFixed(d) + "%";
  const pctRaw = (v, d = 1) => (v == null || isNaN(v)) ? "—" : (Number(v) * 100).toFixed(d) + "%";
  const clsPnL = v => (v == null || isNaN(v) || v === 0) ? "dim" : (v > 0 ? "pos" : "neg");
  const todayStr = () => new Date().toISOString().slice(0, 10);
  const sigText = c => c === "B" ? "BUY" : c === "S" ? "SELL" : c === "N" ? "NEUTRAL" : "—";
  const sigClass = c => c === "B" ? "sig-B" : c === "S" ? "sig-S" : c === "N" ? "sig-N" : "sig-X";
  const indStateClass = lbl => !lbl ? "dim" : lbl.startsWith("BUY") ? "pos" : lbl.startsWith("SELL") ? "neg" : "dim";

  function liveClose(ticker) {
    const r = LIVE_MAP.get(ticker);
    if (!r) { const u = UNI_MAP.get(ticker); return u ? u.c : null; }
    if (r.c != null) return r.c;
    for (const id of ["1D","1h","2h","4h","30m","1W","1M"]) { if (r.tf && r.tf[id] && r.tf[id].c != null) return r.tf[id].c; }
    return null;
  }

  function calcTrade(tr) {
    const entry = Number(tr.entryPrice) || 0;
    const qty = Number(tr.qty) || 0;
    const charges = Number(tr.charges) || 0;
    const sl = tr.stopLoss != null && tr.stopLoss !== "" && Number(tr.stopLoss) > 0 ? Number(tr.stopLoss) : null;
    const tgt = tr.targetPrice != null && tr.targetPrice !== "" && Number(tr.targetPrice) > 0 ? Number(tr.targetPrice) : null;
    const sideMult = tr.side === "SELL" ? -1 : 1;
    const invested = entry * qty;
    const isClosed = !!tr.isExited;
    const refPrice = isClosed
      ? (tr.exitPrice != null && tr.exitPrice !== "" ? Number(tr.exitPrice) : entry)
      : (liveClose(tr.ticker) ?? entry);
    const gross = (refPrice - entry) * qty * sideMult;
    const net = gross - charges;
    const netPct = invested > 0 ? (net / invested) * 100 : 0;
    const riskInr = sl != null ? Math.max(0, (entry - sl) * sideMult * qty) : null;
    const slHit = !isClosed && sl != null && (sideMult === 1 ? refPrice <= sl : refPrice >= sl);
    const tgtHit = !isClosed && tgt != null && (sideMult === 1 ? refPrice >= tgt : refPrice <= tgt);
    return { entry, qty, charges, sl, tgt, invested, isClosed, refPrice, gross, net, netPct, riskInr, slHit, tgtHit };
  }
  const tradesForTicker = tk => state.trades.filter(t => t.ticker === tk);
  const activeTradeForTicker = tk => { const l = tradesForTicker(tk); return l.find(t => !t.isExited) || l[l.length - 1] || null; };

  function portfolioStats(list) {
    let realized = 0, unrealized = 0, totalCharges = 0, openCount = 0, closedCount = 0, wins = 0, openInvested = 0, grossWin = 0, grossLoss = 0;
    for (const tr of list) {
      const c = calcTrade(tr);
      totalCharges += c.charges;
      if (c.isClosed) {
        closedCount++; realized += c.net;
        if (c.net > 0) { wins++; grossWin += c.net; } else if (c.net < 0) { grossLoss += Math.abs(c.net); }
      } else { openCount++; unrealized += c.net; openInvested += c.invested; }
    }
    return {
      total: list.length, openCount, closedCount, wins, realized, unrealized,
      overall: realized + unrealized,
      wr: closedCount > 0 ? (wins / closedCount) * 100 : null,
      pf: grossLoss > 0 ? (grossWin / grossLoss) : (grossWin > 0 ? Infinity : null),
      totalCharges, openInvested,
    };
  }

  function newTradeObj(ticker, tf, entryPrice) {
    const ep = Number(entryPrice) || liveClose(ticker) || 100;
    const qty = Math.max(1, Math.floor(state.alloc / ep));
    const slPct = state.btSl.fixedSl > 0 ? state.btSl.fixedSl : 0;
    const slPrice = slPct > 0 ? Number((ep * (1 - slPct / 100)).toFixed(2)) : null;
    const nowIso = new Date().toISOString();
    return {
      id: "tr_" + Date.now().toString(36) + "_" + Math.random().toString(36).slice(2, 6),
      ticker, tf: (tf && tf !== "BEST") ? tf : (state.prefs.focusTf !== "BEST" ? state.prefs.focusTf : "1D"),
      side: "BUY", entrySignal: "BUY", entryPrice: Number(ep.toFixed(2)), entryDate: todayStr(),
      qty, stopLoss: slPrice, targetPrice: null,
      isExited: false, exitSignal: "SELL", exitPrice: null, exitDate: "",
      charges: 0, notes: "", createdAt: nowIso, updatedAt: nowIso,
    };
  }

  function pagerHtml(total, page, size, idPrefix) {
    const pages = Math.max(1, Math.ceil(total / size));
    const p = Math.min(Math.max(1, page), pages);
    const start = total === 0 ? 0 : (p - 1) * size + 1;
    const end = Math.min(total, p * size);
    return `<span>Showing <b class="mono">${start}–${end}</b> of <b class="mono">${total}</b></span>
      <div class="pager-btns">
        <button class="btn btn-sm" data-pg="${idPrefix}" data-val="1" ${p <= 1 ? "disabled" : ""}>«</button>
        <button class="btn btn-sm" data-pg="${idPrefix}" data-val="${p - 1}" ${p <= 1 ? "disabled" : ""}>‹ Prev</button>
        <span class="mono" style="padding:0 6px;">${p} / ${pages}</span>
        <button class="btn btn-sm" data-pg="${idPrefix}" data-val="${p + 1}" ${p >= pages ? "disabled" : ""}>Next ›</button>
        <button class="btn btn-sm" data-pg="${idPrefix}" data-val="${pages}" ${p >= pages ? "disabled" : ""}>»</button>
      </div>`;
  }

  function renderTileGroup(elId, label, items, activeVal, dataAttr) {
    const el = document.getElementById(elId);
    if (!el) return;
    el.innerHTML = (label ? `<span class="tile-lbl">${esc(label)}</span>` : "") + items.map(it => {
      const isAct = String(activeVal) === String(it.v);
      const cls = `tile${isAct ? " active" : ""}${it.cls ? " " + it.cls : ""}`;
      const cnt = it.c != null ? `<span class="tc">${it.c}</span>` : "";
      return `<button type="button" class="${cls}" ${dataAttr}="${esc(it.v)}"${it.tip ? ` title="${esc(it.tip)}"` : ""}>${esc(it.l)}${cnt}</button>`;
    }).join("");
  }

  function updateTabCounts() {
    document.getElementById("tab-uni-cnt").textContent = (D.universe || []).length;
    document.getElementById("tab-open-cnt").textContent = state.trades.filter(t => !t.isExited).length;
  }

  function initSelectors() {
    document.getElementById("meta-updated").textContent = META.updated_ist
      ? `${META.updated_ist} IST · ${(D.screener || []).length} tickers`
      : `${(D.screener || []).length} tickers`;
    if (META.failed && META.failed.length) {
      document.getElementById("footer-failed").textContent = `No data (${META.failed.length}): ${META.failed.slice(0, 12).join(", ")}${META.failed.length > 12 ? "…" : ""}`;
    }
    if (!TF_IDS.includes(state.prefs.focusTf) && state.prefs.focusTf !== "BEST") state.prefs.focusTf = TF_IDS.includes("1D") ? "1D" : (TF_IDS[0] || "1D");
    document.getElementById("bt-alloc").value = state.alloc;
    document.getElementById("m-tf").innerHTML = TFS.map(t => `<option value="${t.id}">${t.label}</option>`).join("");
    const allTk = [...new Set([...(D.screener || []).map(r => r.t), ...(D.universe || []).map(u => u.t)])].sort();
    document.getElementById("ticker-datalist").innerHTML = allTk.map(t => `<option value="${esc(t)}"></option>`).join("");
    updateTabCounts();
  }

  // ---------------- Routing ----------------
  function switchPage(page) {
    if (!["screener","backtest","universe","gold","broker","trades","guide","changelog"].includes(page)) page = "screener";
    state.page = page;
    document.querySelectorAll("nav.tabs button").forEach(b => b.classList.toggle("active", b.dataset.page === page));
    document.querySelectorAll("section.page").forEach(s => s.classList.toggle("active", s.id === "page-" + page));
    try { history.replaceState(null, "", "#" + page); } catch {}
    renderActivePage();
  }
  function renderActivePage() {
    if (state.page === "screener") renderScreener();
    else if (state.page === "backtest") renderBacktest();
    else if (state.page === "universe") renderUniverse();
    else if (state.page === "gold") renderMetalPage("gold");
    else if (state.page === "broker") renderBrokerPage();
    else if (state.page === "trades") renderTrades();
    else if (state.page === "guide") renderGuideSim();
    else if (state.page === "changelog") renderChangelog();
  }

  // ---------------- Health Pill & Diagnostics Modal (Quiet Header Only!) ----------------
  function parseIstStr(s) {
    if (!s) return null;
    const m = String(s).match(/(\d{4})-(\d{2})-(\d{2})\s+(\d{2}):(\d{2})/);
    return m ? new Date(`${m[1]}-${m[2]}-${m[3]}T${m[4]}:${m[5]}:00+05:30`) : null;
  }
  function nowIstParts() {
    const parts = new Intl.DateTimeFormat("en-GB", {
      timeZone: "Asia/Kolkata", weekday: "short", year: "numeric", month: "2-digit", day: "2-digit",
      hour: "2-digit", minute: "2-digit", hour12: false,
    }).formatToParts(new Date());
    const map = {};
    for (const p of parts) map[p.type] = p.value;
    const mins = parseInt(map.hour, 10) * 60 + parseInt(map.minute, 10);
    const isoDate = `${map.year}-${map.month}-${map.day}`;
    const holName = (META.holidays && META.holidays[isoDate]) || "";
    const isWknd = map.weekday === "Sat" || map.weekday === "Sun";
    const isOpen = !isWknd && !holName && mins >= (9 * 60 + 15) && mins <= (15 * 60 + 45);
    return { isWknd, holName, isOpen, mins, label: holName ? `HOLIDAY (${holName})` : (isWknd ? "WEEKEND" : (isOpen ? "OPEN" : "CLOSED")) };
  }
  function fmtAge(dt) {
    if (!dt || isNaN(dt)) return "—";
    const mins = Math.max(0, Math.round((Date.now() - dt.getTime()) / 60000));
    if (mins < 60) return `${mins}m ago`;
    const hrs = Math.floor(mins / 60);
    return hrs < 48 ? `${hrs}h ${mins % 60}m ago` : `${Math.floor(hrs / 24)}d ${hrs % 24}h ago`;
  }
  function nextScanHint() {
    const p = nowIstParts();
    if (p.isWknd) return "Mon 09:47 IST";
    if (p.mins < 9 * 60 + 47) return "Today 09:47 IST";
    if (p.mins <= 15 * 60 + 17) {
      const slot = Math.floor((p.mins - (9 * 60 + 17)) / 30) * 30 + (9 * 60 + 47);
      const next = slot <= p.mins ? slot + 30 : slot;
      if (next > 15 * 60 + 17) return "Today 15:40 IST (close)";
      return `Today ${String(Math.floor(next / 60)).padStart(2, "0")}:${String(next % 60).padStart(2, "0")} IST`;
    }
    if (p.mins < 15 * 60 + 40) return "Today 15:40 IST (close)";
    if (p.mins < 16 * 60 + 30) return "Today 16:30 IST (backtest)";
    return "Next weekday 09:47 IST";
  }
  function computeHealthReport() {
    const srv = META.health || null, btSrv = META.bt_health || null, issues = [];
    if (srv && Array.isArray(srv.issues)) for (const i of srv.issues) issues.push({ src: "scan", ...i });
    if (btSrv && Array.isArray(btSrv.issues)) for (const i of btSrv.issues) { if (!issues.some(x => x.code === i.code)) issues.push({ src: "backtest", ...i }); }
    if (!srv && META.failed && META.failed.length) {
      issues.push({ src: "scan", severity: "warn", code: "MISSING_TICKERS", title: `${META.failed.length} ticker(s) returned no data`, detail: "Missing: " + META.failed.slice(0, 12).join(", "), fix: "Verify symbol on Yahoo Finance or remove invalid ticker from universe.csv.", tickers: META.failed });
    }
    const market = nowIstParts(), scanDt = parseIstStr(META.updated_ist), btDt = parseIstStr(META.bt_updated);
    if (scanDt && market.isOpen && (Date.now() - scanDt.getTime()) / 60000 > 55) {
      issues.unshift({ src: "schedule", severity: "error", code: "SCAN_OVERDUE", title: `Live scan is ${Math.round((Date.now() - scanDt.getTime()) / 60000)}m old during NSE hours`, detail: `Last scan: ${META.updated_ist} IST.`, fix: "Open GitHub Actions → 30-Min Scan to check delayed/failed runs.", tickers: [] });
    }
    if (BT_SUMMARY_STATE.status === "error") {
      issues.push({ src: "backtest", severity: "error", code: "BT_SUMMARY_ERR", title: "Could not load bt_summary.json", detail: BT_SUMMARY_STATE.err || "Fetch failed", fix: "Run Backtest Scan workflow or open via GitHub Pages / HTTP server.", tickers: [] });
    } else if (btDt && ((Date.now() - btDt.getTime()) / 3600000) > 72) {
      issues.push({ src: "backtest", severity: "warn", code: "BT_STALE", title: `Backtest snapshot is ${fmtAge(btDt)}`, detail: `Last updated ${META.bt_updated} IST.`, fix: "Check Backtest Scan workflow (daily 16:30 IST).", tickers: [] });
    }
    const errCnt = issues.filter(i => i.severity === "error").length;
    const warnCnt = issues.filter(i => i.severity === "warn").length;
    return { status: errCnt > 0 ? "error" : (warnCnt > 0 ? "warn" : "ok"), errCnt, warnCnt, issues, market, scanDt, btDt, srv, btSrv };
  }
  function renderHealthHeader() {
    const h = computeHealthReport();
    const pill = document.getElementById("health-pill");
    pill.className = "health-pill " + h.status;
    pill.textContent = h.status === "error"
      ? `✖ ${h.errCnt} Error${h.errCnt === 1 ? "" : "s"}${h.warnCnt ? " · " + h.warnCnt + "W" : ""}`
      : (h.status === "warn" ? `▲ ${h.warnCnt} Warn${h.warnCnt === 1 ? "" : "s"}` : "● Healthy");
  }
  function openHealthModal() {
    const h = computeHealthReport();
    const fetchObj = (h.srv && h.srv.fetch) || {};
    const tfStats = (h.srv && h.srv.tf_stats) || {};
    const fetchRows = Object.keys(fetchObj).map(iv => {
      const f = fetchObj[iv];
      return `<tr><td class="left"><b>${esc(iv)}</b></td><td>${esc(f.mode || "—")}</td><td class="mono">${f.reused ?? "—"}</td><td class="mono pos">+${f.new_bars ?? 0}</td><td class="mono">${f.stale_refetched ?? 0}</td><td class="mono ${(f.chunks_failed || 0) > 0 ? "neg" : "dim"}">${f.chunks_failed ?? 0}/${f.chunks_total ?? 0}</td><td class="mono dim">${f.elapsed_s != null ? f.elapsed_s + "s" : "—"}</td><td class="left muted mono">${esc(f.delta_start || f.full_at || "—")}</td></tr>`;
    }).join("");
    const tfRows = TFS.map(tdef => {
      const st = tfStats[tdef.id];
      let ok = st ? st.ok : 0, exp = st ? st.expected : (META.total_universe || (D.universe || []).length), bar = st ? st.latest_bar : "", staleN = st ? st.stale_count : 0;
      if (!st) { const p = (D.screener || []).filter(r => r.tf && r.tf[tdef.id]); ok = p.length; bar = p.length ? (p[0].tf[tdef.id].ts || "") : ""; }
      const ratio = exp > 0 ? Math.min(100, (ok / exp) * 100) : 0;
      return `<tr><td class="left"><b>${esc(tdef.label)}</b></td><td class="mono">${ok} / ${exp}<span class="bar-bg"><span class="bar-fill" style="width:${ratio}%;background:${ratio >= 95 ? "var(--buy)" : ratio >= 80 ? "var(--warn)" : "var(--sell)"};"></span></span></td><td class="mono muted">${esc(bar || "—")}</td><td class="mono ${staleN > 0 ? "warn" : "dim"}">${staleN}</td></tr>`;
    }).join("");
    const issuesHtml = h.issues.length ? h.issues.map(i => `<div class="health-issue-card ${esc(i.severity)}">
      <div style="display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap;"><b>${i.severity === "error" ? "✖ " : i.severity === "warn" ? "▲ " : "ℹ "}${esc(i.title)}</b><span class="muted" style="font-size:10px;text-transform:uppercase;">${esc(i.src)} · ${esc(i.code)}</span></div>
      <div class="dim" style="margin-top:2px;">${esc(i.detail)}</div>
      ${i.tickers && i.tickers.length ? `<div class="muted mono" style="font-size:10.5px;margin-top:3px;">Tickers: ${esc(i.tickers.slice(0, 20).join(", "))}${i.tickers.length > 20 ? "…" : ""}</div>` : ""}
      <div class="health-issue-fix">→ Fix: ${esc(i.fix)}</div></div>`).join("") : `<div class="muted" style="padding:10px 0;">All intervals, caches, and tickers look healthy.</div>`;
    document.getElementById("health-modal-body").innerHTML = `
      <div class="kpi-grid" style="margin-bottom:12px;">
        <div class="kpi"><div class="kpi-label">NSE Market</div><div class="kpi-val ${h.market.isOpen ? "pos" : "dim"}" style="font-size:16px;">${h.market.label}</div><div class="kpi-sub">Mon–Fri 09:15–15:30 IST</div></div>
        <div class="kpi"><div class="kpi-label">Last Scan</div><div class="kpi-val" style="font-size:15px;">${esc(META.updated_ist || "—")}</div><div class="kpi-sub">${fmtAge(h.scanDt)} · ${h.srv ? h.srv.elapsed_s + "s run" : "IST"}</div></div>
        <div class="kpi"><div class="kpi-label">Next Expected Scan</div><div class="kpi-val" style="font-size:14px;color:var(--accent);">${esc(nextScanHint())}</div><div class="kpi-sub">30-Min Scan (09:47–15:40 IST)</div></div>
        <div class="kpi"><div class="kpi-label">Last Backtest</div><div class="kpi-val" style="font-size:15px;">${esc(META.bt_updated || "—")}</div><div class="kpi-sub">${fmtAge(h.btDt)} · Daily 16:30 IST</div></div>
      </div>
      <div style="font-size:12px;font-weight:700;margin:8px 0 6px;">Issues &amp; Recommended Fixes (${h.issues.length})</div>${issuesHtml}
      ${fetchRows ? `<div style="font-size:12px;font-weight:700;margin:12px 0 6px;">Interval Fetch &amp; Cache Telemetry</div><div class="table-wrap"><table class="ind-grid-table"><thead><tr><th class="left">Interval</th><th>Mode</th><th>Reused</th><th>New Bars</th><th>Refetched</th><th>Failed Chunks</th><th>Time</th><th class="left">Delta / Seed</th></tr></thead><tbody>${fetchRows}</tbody></table></div>` : ""}
      <div style="font-size:12px;font-weight:700;margin:12px 0 6px;">Per-Timeframe Coverage</div>
      <div class="table-wrap"><table class="ind-grid-table"><thead><tr><th class="left">TF</th><th>Tickers Loaded</th><th>Cohort Latest Bar</th><th>Lagging</th></tr></thead><tbody>${tfRows}</tbody></table></div>`;
    document.getElementById("health-modal").classList.add("open");
  }

  // ---------------- Equity SVG (supports optional comparison baseline curve) ----------------
  function buildEquitySvg(points, startVal, height = 110, baselinePts = null) {
    if (!points || points.length < 2) return "";
    const w = 720, h = height, pad = 8;
    const allVals = [startVal, ...points.map(p => p.eq)];
    if (baselinePts && baselinePts.length >= 2) for (const b of baselinePts) allVals.push(b.eq);
    let minV = Math.min(...allVals), maxV = Math.max(...allVals);
    if (maxV === minV) { maxV += 1; minV -= 1; }
    const x = (i, len) => pad + (i / Math.max(1, len - 1)) * (w - pad * 2);
    const y = v => pad + (1 - (v - minV) / (maxV - minV)) * (h - pad * 2);
    const linePts = points.map((p, i) => `${x(i, points.length).toFixed(1)},${y(p.eq).toFixed(1)}`).join(" ");
    const baseY = y(startVal).toFixed(1);
    const lastEq = points[points.length - 1].eq;
    const strokeCol = lastEq >= startVal ? "#10b981" : "#f43f5e";
    const fillCol = lastEq >= startVal ? "rgba(16,185,129,0.16)" : "rgba(244,63,94,0.16)";
    const areaPts = `${x(0, points.length).toFixed(1)},${baseY} ${linePts} ${x(points.length - 1, points.length).toFixed(1)},${baseY}`;
    const baseLineSvg = (baselinePts && baselinePts.length >= 2)
      ? `<polyline points="${baselinePts.map((b, i) => `${x(i, baselinePts.length).toFixed(1)},${y(b.eq).toFixed(1)}`).join(" ")}" fill="none" stroke="#64748b" stroke-width="1.5" stroke-dasharray="4 3"/>`
      : "";
    const circles = points.length <= 60 ? points.map((p, i) => `<circle cx="${x(i, points.length).toFixed(1)}" cy="${y(p.eq).toFixed(1)}" r="2.2" fill="${strokeCol}"><title>${esc(p.label)}: ${inr(p.eq)}</title></circle>`).join("") : "";
    const leg = baselinePts ? ` <span class="muted">(dashed = signal-only)</span>` : "";
    return `<div class="chart-box">
      <div class="chart-head"><span>Equity Curve (start ${inr(startVal)})${leg}</span><span class="mono">Low ${inr(minV)} · High ${inr(maxV)} · End <b class="${clsPnL(lastEq - startVal)}">${inr(lastEq)}</b></span></div>
      <svg viewBox="0 0 ${w} ${h}" preserveAspectRatio="none">
        <line x1="${pad}" y1="${baseY}" x2="${w - pad}" y2="${baseY}" stroke="#475569" stroke-dasharray="4 4" stroke-width="1"/>
        ${baseLineSvg}
        <polygon points="${areaPts}" fill="${fillCol}"/>
        <polyline points="${linePts}" fill="none" stroke="${strokeCol}" stroke-width="2"/>
        ${circles}
      </svg>
    </div>`;
  }

  // ---------------- PAGE 1: LIVE SCREENER ----------------
  function buyConfluenceCount(r) {
    let n = 0;
    for (const id of TF_IDS) { const t = evalTf(r.tf && r.tf[id]); if (t && t.s === "B") n++; }
    return n;
  }
  function isExitWatchTicker(r) {
    return state.trades.some(tr => {
      if (tr.ticker !== r.t || tr.isExited) return false;
      const tf = evalTf(r.tf && r.tf[tr.tf || "1D"]);
      const c = calcTrade(tr);
      if (c.slHit) return true;
      if (!tf) return false;
      return tr.side === "SELL" ? tf.s === "B" : (tf.s === "S" || tf.s === "N");
    });
  }

  function focusTfForRow(r, fTf) {
    if (fTf !== "BEST") return fTf;
    const b = bestTfInfo(r);
    if (b && r.tf && r.tf[b.id]) return b.id;
    if (r.tf && r.tf["1D"]) return "1D";
    return TF_IDS.find(id => r.tf && r.tf[id]) || "1D";
  }
  const focusTfLabel = fTf => fTf === "BEST" ? "Best TF" : fTf;

  function renderScreenerKpis() {
    const ps = portfolioStats(state.trades);
    const fTf = state.prefs.focusTf;
    let buys = 0, sells = 0, newB = 0, newS = 0;
    for (const r of (D.screener || [])) {
      const rTf = focusTfForRow(r, fTf);
      const t = evalTf(r.tf && r.tf[rTf]);
      if (!t) continue;
      if (t.s === "B") buys++; if (t.s === "S") sells++;
      if (t.ns === "B") newB++; if (t.ns === "S") newS++;
    }
    const overallPct = ps.openInvested > 0 ? (ps.overall / ps.openInvested) * 100 : null;
    document.getElementById("sc-kpis").innerHTML = `
      <div class="kpi"><div class="kpi-label">Overall Portfolio P&amp;L</div><div class="kpi-val ${clsPnL(ps.overall)}">${inr(ps.overall, true)}</div><div class="kpi-sub">${ps.total} logged · ${overallPct != null ? pct(overallPct) + " vs open cap" : "Realized + Unrealized"}</div></div>
      <div class="kpi"><div class="kpi-label">Realized P&amp;L</div><div class="kpi-val ${clsPnL(ps.realized)}">${inr(ps.realized, true)}</div><div class="kpi-sub">${ps.closedCount} closed · Charges ${inr(ps.totalCharges)}</div></div>
      <div class="kpi"><div class="kpi-label">Unrealized P&amp;L</div><div class="kpi-val ${clsPnL(ps.unrealized)}">${inr(ps.unrealized, true)}</div><div class="kpi-sub">${ps.openCount} open · Cap ${inr(ps.openInvested)}</div></div>
      <div class="kpi"><div class="kpi-label">Win Rate</div><div class="kpi-val">${ps.wr != null ? ps.wr.toFixed(1) + "%" : "—"}</div><div class="kpi-sub">${ps.wins}/${ps.closedCount} closed winners</div></div>
      <div class="kpi"><div class="kpi-label">Open Positions</div><div class="kpi-val">${ps.openCount}</div><div class="kpi-sub">Persisted locally</div></div>
      <div class="kpi"><div class="kpi-label">Signals (${esc(focusTfLabel(fTf))} · ≥${state.scoreCfg.minBuy}/≥${state.scoreCfg.minSell})</div><div class="kpi-val"><span class="pos">${buys}</span> / <span class="neg">${sells}</span></div><div class="kpi-sub">NEW: <span class="pos">${newB} B</span> · <span class="neg">${newS} S</span></div></div>
    `;
  }

  function renderScreenerInsights() {
    const fTf = state.prefs.focusTf, all = D.screener || [], curSig = state.sc.sig;
    let newB = 0, newS = 0, conf4 = 0, qBuy = 0, exitW = 0;
    for (const r of all) {
      const t = evalTf(r.tf && r.tf[focusTfForRow(r, fTf)]);
      if (t && t.ns === "B") newB++;
      if (t && t.ns === "S") newS++;
      if (buyConfluenceCount(r) >= 4) conf4++;
      if (t && t.s === "B" && (r.sc ?? 0) >= 65 && r.g) qBuy++;
      if (isExitWatchTicker(r)) exitW++;
    }
    const chip = (val, lbl, count, cls, sub) => `<button type="button" class="action-chip ${curSig === val ? "active" : ""}" data-sc-chip="${val}">
      <span class="c-lbl">${lbl}</span><span class="c-val ${cls}">${count}</span><span class="c-sub">${sub}</span></button>`;
    const breadthRows = TFS.map(tdef => {
      let b = 0, s = 0, n = 0;
      for (const r of all) {
        const tf = evalTf(r.tf && r.tf[tdef.id]);
        if (!tf) continue;
        if (tf.s === "B") b++; else if (tf.s === "S") s++; else n++;
      }
      const tot = b + s + n || 1;
      return `<div class="breadth-row ${fTf === tdef.id ? "active" : ""}" data-sc-breadth="${tdef.id}" title="${tdef.label}: ${b} BUY · ${n} NEUTRAL · ${s} SELL — click to focus">
        <b class="mono" style="font-size:11px;">${tdef.label}</b>
        <div class="breadth-bar"><div class="breadth-seg-b" style="width:${(b/tot)*100}%"></div><div class="breadth-seg-n" style="width:${(n/tot)*100}%"></div><div class="breadth-seg-s" style="width:${(s/tot)*100}%"></div></div>
        <span class="mono" style="font-size:10.5px;text-align:right;"><span class="pos">${b}</span>/<span class="neg">${s}</span></span></div>`;
    }).join("");
    document.getElementById("sc-insights").innerHTML = `
      <div class="insight-card">
        <div class="insight-title"><span>Quick Action Insights (${esc(focusTfLabel(fTf))})</span><span class="muted" style="font-weight:400;text-transform:none;">Click to filter</span></div>
        <div class="action-chips">
          ${chip("NB", "Fresh BUY", newB, "pos", "New transition")}
          ${chip("CONF4", "Confluence ≥4/7", conf4, "pos", "Multi-TF aligned")}
          ${chip("QBUY", "Quality BUY", qBuy, "pos", "Fund≥65 & Gate")}
          ${chip("EXITW", "Exit / SL Watch", exitW, exitW ? "warn" : "dim", "Open trade alert")}
          ${chip("NS", "Fresh SELL", newS, "neg", "New breakdown")}
        </div>
      </div>
      <div class="insight-card">
        <div class="insight-title"><span>Market Breadth by Timeframe</span><span class="muted" style="font-weight:400;text-transform:none;"><span class="pos">BUY</span> / <span class="neg">SELL</span> · click to focus</span></div>
        ${breadthRows}
      </div>`;
  }

  function renderScreenerTiles() {
    const isCustom = state.scoreCfg.minBuy !== DEF_MIN_BUY || state.scoreCfg.minSell !== DEF_MIN_SELL;
    document.getElementById("sc-buy-val").textContent = state.scoreCfg.minBuy;
    document.getElementById("sc-sell-val").textContent = state.scoreCfg.minSell;
    document.getElementById("sc-score-reset").style.display = isCustom ? "inline-flex" : "none";
    document.getElementById("sc-score-tag").style.display = isCustom ? "inline-block" : "none";

    renderTileGroup("sc-cap-tiles", "Cap", [
      { v: "", l: "All" }, { v: "LARGE", l: "Large" }, { v: "MID", l: "Mid" }, { v: "SMALL", l: "Small" },
    ], state.sc.cap, "data-sc-cap");
    renderTileGroup("sc-tf-tiles", "Focus TF", [
      { v: "BEST", l: "★ Best TF", cls: "t-buy", tip: "Per-stock highest-return 6M backtest timeframe (falls back to 1D if unavailable)" },
      ...TFS.map(t => ({ v: t.id, l: t.label, tip: t.note })),
    ], state.prefs.focusTf, "data-sc-tf");
    renderTileGroup("sc-sig-tiles", "Signal", [
      { v: "", l: "All" },
      { v: "WL", l: "★ Watchlist", cls: "t-warn", c: state.watchlist.size },
      { v: "B", l: "BUY", cls: "t-buy" },
      { v: "S", l: "SELL", cls: "t-sell" },
      { v: "NB", l: "NEW BUY", cls: "t-buy" },
      { v: "NS", l: "NEW SELL", cls: "t-sell" },
      { v: "CONF4", l: "≥4/7 B", cls: "t-buy" },
      { v: "QBUY", l: "Quality B", cls: "t-buy" },
      { v: "EXITW", l: "Exit/SL", cls: "t-warn" },
      { v: "N", l: "Neutral" },
      { v: "TR", l: "My Trades" },
    ], state.sc.sig, "data-sc-sig");
    renderTileGroup("sc-view-tiles", "View", [
      { v: "matrix", l: "Multi-TF" }, { v: "indicators", l: "8 Indicators" },
    ], state.prefs.viewMode, "data-sc-view");
    renderTileGroup("sc-size-tiles", "Rows", [
      { v: 50, l: "50" }, { v: 100, l: "100" }, { v: 250, l: "250" }, { v: 9999, l: "All" },
    ], state.sc.size, "data-sc-size");
    const sCnt = new Map();
    for (const r of (D.screener || [])) if (r.sec) sCnt.set(r.sec, (sCnt.get(r.sec) || 0) + 1);
    const sItems = [{ v: "", l: "All" }, ...ALL_SECTORS.filter(s => sCnt.has(s)).map(s => ({ v: s, l: s, c: sCnt.get(s) }))];
    renderTileGroup("sc-sector-tiles", "", sItems, state.sc.sector, "data-sc-sec");
  }

  function renderScreener() {
    renderHealthHeader();
    renderScreenerKpis();
    renderScreenerInsights();
    renderScreenerTiles();

    const q = document.getElementById("sc-search").value.trim().toUpperCase();
    const { sector: sec, cap, sig: sigF, size } = state.sc;
    const fTf = state.prefs.focusTf, view = state.prefs.viewMode;

    let rows = (D.screener || []).filter(r => {
      if (q && !(r.t.toUpperCase().includes(q) || (r.n || "").toUpperCase().includes(q) || (r.sec || "").toUpperCase().includes(q))) return false;
      if (sec && r.sec !== sec) return false;
      if (cap && r.cap !== cap) return false;
      if (sigF) {
        const tf = evalTf(r.tf && r.tf[focusTfForRow(r, fTf)]);
        if (sigF === "TR") return tradesForTicker(r.t).length > 0;
        if (sigF === "WL") return state.watchlist.has(r.t);
        if (sigF === "CONF4") return buyConfluenceCount(r) >= 4;
        if (sigF === "EXITW") return isExitWatchTicker(r);
        if (sigF === "QBUY") return !!(tf && tf.s === "B" && (r.sc ?? 0) >= 65 && r.g);
        if (!tf) return false;
        if (sigF === "B" && tf.s !== "B") return false;
        if (sigF === "S" && tf.s !== "S") return false;
        if (sigF === "NB" && tf.ns !== "B") return false;
        if (sigF === "NS" && tf.ns !== "S") return false;
        if (sigF === "N" && tf.s !== "N") return false;
      }
      return true;
    });

    const sKey = state.sc.sort, dir = state.sc.dir === "d" ? -1 : 1;
    const sigRank = c => c === "B" ? 0 : c === "S" ? 1 : c === "N" ? 2 : 3;
    rows.sort((a, b) => {
      const ta = evalTf(a.tf && a.tf[focusTfForRow(a, fTf)]) || {}, tb = evalTf(b.tf && b.tf[focusTfForRow(b, fTf)]) || {};
      let x, y;
      if (sKey === "t") { x = a.t; y = b.t; }
      else if (sKey === "c") { x = a.c ?? -1; y = b.c ?? -1; }
      else if (sKey === "p") { x = ta.p ?? a.p ?? -999; y = tb.p ?? b.p ?? -999; }
      else if (sKey === "bs") { x = ta.bs ?? -1; y = tb.bs ?? -1; }
      else if (sKey === "ss") { x = ta.ss ?? -1; y = tb.ss ?? -1; }
      else if (sKey === "bc") { x = ta.bc ?? 9999; y = tb.bc ?? 9999; }
      else if (sKey === "best") { const ba = bestTfInfo(a), bb = bestTfInfo(b); x = ba ? ba.net : -1e9; y = bb ? bb.net : -1e9; }
      else if (sKey === "pnl") {
        x = tradesForTicker(a.t).length ? portfolioStats(tradesForTicker(a.t)).overall : -1e12;
        y = tradesForTicker(b.t).length ? portfolioStats(tradesForTicker(b.t)).overall : -1e12;
      } else {
        const na = ta.ns ? 0 : 1, nb = tb.ns ? 0 : 1;
        if (na !== nb) return (na - nb) * dir;
        const ra = sigRank(ta.s), rb = sigRank(tb.s);
        if (ra !== rb) return (ra - rb) * dir;
        const ma = Math.max(ta.bs ?? 0, ta.ss ?? 0), mb = Math.max(tb.bs ?? 0, tb.ss ?? 0);
        if (ma !== mb) return (mb - ma) * dir;
        return a.t.localeCompare(b.t);
      }
      return typeof x === "string" ? x.localeCompare(y) * dir : (x - y) * dir;
    });

    document.getElementById("sc-count").textContent = `${rows.length} stocks`;
    const pages = Math.max(1, Math.ceil(rows.length / size));
    state.sc.page = Math.min(Math.max(1, state.sc.page), pages);
    const slice = rows.slice((state.sc.page - 1) * size, state.sc.page * size);
    const tbl = document.getElementById("sc-table");
    const sortArrow = k => state.sc.sort === k ? (state.sc.dir === "a" ? " ▲" : " ▼") : "";

    if (view === "indicators") {
      const indTh = IND_NAMES.map(n => `<th>${esc(n)}</th>`).join("");
      const head = `<thead><tr>
        <th class="left sticky-col sortable" data-sc-sort="t">Ticker${sortArrow("t")}</th>
        <th>Trade</th>
        <th class="right sortable" data-sc-sort="c">Close${sortArrow("c")}</th>
        <th class="right sortable" data-sc-sort="p">Chg%${sortArrow("p")}</th>
        <th class="grp-l sortable" data-sc-sort="best">Best TF${sortArrow("best")}</th>
        <th class="sortable" data-sc-sort="sig">${esc(focusTfLabel(fTf))} Signal${sortArrow("sig")}</th>
        <th class="sortable" data-sc-sort="bs">Buy${sortArrow("bs")}</th>
        <th class="sortable" data-sc-sort="ss">Sell${sortArrow("ss")}</th>
        <th class="sortable" data-sc-sort="bc">Bars${sortArrow("bc")}</th>
        <th>History (${esc(focusTfLabel(fTf))})</th>
        ${indTh}
        <th class="right sortable" data-sc-sort="pnl">Trade P&amp;L${sortArrow("pnl")}</th>
      </tr></thead>`;
      tbl.innerHTML = head + `<tbody>${slice.map(r => buildIndicatorRow(r, fTf)).join("") || `<tr><td colspan="19" class="muted" style="padding:24px;">No matching stocks.</td></tr>`}</tbody>`;
    } else {
      // ALL 7 timeframes share the EXACT same compact signal+history cell format!
      // Only Best TF and Focus TF keep their distinct layouts.
      const tfGHeads = TFS.map(t => `<th class="grp-l" title="${esc(t.note || "")}">${esc(t.label)}</th>`).join("");
      const tfSHeads = TFS.map(t => `<th class="grp-l sub-h" title="${esc((t.lookbacks || []).join(", "))}">Now / Past</th>`).join("");
      const gHead = `<tr class="group-head">
        <th colspan="4" class="sticky-col left">Stock &amp; Active Trade</th>
        <th class="grp-l" title="Best 6M backtest timeframe + current signal">Best TF</th>
        ${tfGHeads}
        <th colspan="2" class="grp-l">${esc(focusTfLabel(fTf))} Focus</th>
        <th class="grp-l">My Trade</th>
      </tr>`;
      const sHead = `<tr>
        <th class="left sticky-col sortable" data-sc-sort="t">Ticker${sortArrow("t")}</th>
        <th>Active</th>
        <th class="right sortable" data-sc-sort="c">Close${sortArrow("c")}</th>
        <th class="right sortable" data-sc-sort="p">Chg%${sortArrow("p")}</th>
        <th class="grp-l sub-h sortable" data-sc-sort="best">TF / Now${sortArrow("best")}</th>
        ${tfSHeads}
        <th class="grp-l sortable" data-sc-sort="bs">B/S${sortArrow("bs")}</th>
        <th class="sortable" data-sc-sort="bc">Age${sortArrow("bc")}</th>
        <th class="grp-l right sortable" data-sc-sort="pnl">Net P&amp;L${sortArrow("pnl")}</th>
      </tr>`;
      tbl.innerHTML = `<thead>${gHead}${sHead}</thead><tbody>${slice.map(r => buildMatrixRow(r, fTf)).join("") || `<tr><td colspan="${8 + TFS.length}" class="muted" style="padding:24px;">No matching stocks.</td></tr>`}</tbody>`;
    }
    document.getElementById("sc-pager").innerHTML = pagerHtml(rows.length, state.sc.page, size, "sc");
  }

  function bestTfInfo(r) {
    const m = (D.backtest || {})[r.t];
    if (!m) return null;
    const { bestTf, bestNet } = bestTfForTicker(m);
    if (!bestTf) return null;
    const a = m[bestTf];
    return { id: bestTf, net: bestNet, n: a[0], w: a[1], dd: a[4], wr: a[0] > 0 ? (a[1] / a[0]) * 100 : 0, tf: evalTf(r.tf && r.tf[bestTf]) };
  }
  function bestTfCell(r) {
    const b = bestTfInfo(r);
    if (!b) return `<td class="grp-l muted">—</td>`;
    const lbl = (TFS.find(t => t.id === b.id) || {}).label || b.id;
    const t = b.tf;
    const sig = t ? `<span class="sig-pill ${sigClass(t.s)}">${esc(t.s)}</span>${t.ns ? `<span class="sig-new ${t.ns === "S" ? "sell" : ""}">N</span>` : ""}` : `<span class="muted">—</span>`;
    const tip = `Best 6M TF: ${lbl} | Net ${pct(b.net, 1)} | ${b.n} tr | WR ${b.wr.toFixed(0)}% | DD ${b.dd}% — click to inspect`;
    return `<td class="grp-l" style="cursor:pointer;" data-jump-bt="${esc(r.t)}|${esc(b.id)}" title="${esc(tip)}">
      <div><span class="best-tf">${esc(lbl)}</span>${sig}</div>
      <div class="best-sub ${clsPnL(b.net)}">${pct(b.net, 1)} · ${b.wr.toFixed(0)}% W</div>
    </td>`;
  }
  function compactTfCell(rawTfObj, tfId) {
    const tfObj = evalTf(rawTfObj);
    if (!tfObj) return `<td class="grp-l muted">—</td>`;
    const hist = tfObj.h || [];
    const cur = hist[0] || [tfObj.s, tfObj.bs, tfObj.ss, tfObj.ts];
    const lbls = (TFS.find(t => t.id === tfId) || {}).lookbacks || [];
    const title = `${tfId} ${sigText(cur[0])} (B:${cur[1]} S:${cur[2]}) @ ${cur[3] || tfObj.ts}`;
    const newB = tfObj.ns ? `<span class="sig-new ${tfObj.ns === "S" ? "sell" : ""}">N</span>` : "";
    const past = hist.slice(1).map((h, i) => {
      const t = `${lbls[i+1] || ("-"+(i+1))}: ${sigText(h[0])} (B:${h[1]} S:${h[2]}) ${h[3] || ""}`;
      return `<span class="sig-mini ${sigClass(h[0])}" title="${esc(t)}">${esc(h[0] || "·")}</span>`;
    }).join("");
    return `<td class="grp-l"><div title="${esc(title)}"><span class="sig-pill ${sigClass(tfObj.s)}">${esc(tfObj.s)}</span>${newB}</div>${past ? `<div class="hist-strip">${past}</div>` : ""}</td>`;
  }
  function tickerMetaCell(r, isExp) {
    const capPill = r.cap && r.cap !== "UNCLASSIFIED" ? `<span class="cap-pill cap-${esc(r.cap)}">${esc(r.cap[0])}</span>` : "";
    const d1Bar = r.tf && r.tf["1D"] ? r.tf["1D"].ts : "";
    const cohort1d = (META.health && META.health.tf_stats && META.health.tf_stats["1D"]) ? META.health.tf_stats["1D"].latest_bar : "";
    const staleIcon = (d1Bar && cohort1d && d1Bar < cohort1d) ? `<span class="stale-dot" title="Stale 1D bar ${esc(d1Bar)} vs ${esc(cohort1d)}">⚠</span>` : "";
    const conf = buyConfluenceCount(r);
    const confPill = conf >= 4 ? `<span class="muted" style="font-size:9.5px;margin-left:3px;" title="${conf}/7 TFs aligned BUY"><b class="pos">${conf}/7</b></span>` : "";
    const isWl = state.watchlist.has(r.t);
    return `<td class="left sticky-col"><div class="tk-wrap"><button class="exp-btn" data-exp-sc="${esc(r.t)}" title="Expand indicators & trade controls">${isExp ? "▾" : "▸"}</button><button type="button" class="star-btn ${isWl ? "on" : ""}" data-wl-toggle="${esc(r.t)}" title="${isWl ? "Remove from Watchlist" : "Add to Watchlist"}">${isWl ? "★" : "☆"}</button><div><div class="tk-name">${esc(r.t)} ${capPill}${staleIcon}${confPill}</div><div class="tk-sub" title="${esc((r.n || "") + (r.sec ? " · " + r.sec : ""))}">${esc(r.sec || r.n || "")}</div></div></div></td>`;
  }
  function tradeToggleCell(r) {
    const list = tradesForTicker(r.t);
    const active = list.find(t => !t.isExited);
    const closedOnly = !active && list.length > 0;
    const slHit = active && calcTrade(active).slHit;
    return `<td><label class="trade-toggle"><span class="switch"><input type="checkbox" data-tr-toggle="${esc(r.t)}" ${active ? "checked" : ""}><span class="slider"></span></span></label>${slHit ? `<div style="margin-top:2px;"><span class="sig-pill sig-SL" style="font-size:9px;padding:0 4px;">SL HIT</span></div>` : (closedOnly ? `<div class="muted" style="font-size:9px;">${list.length} closed</div>` : "")}</td>`;
  }
  function tradePnlCell(r) {
    const list = tradesForTicker(r.t);
    if (!list.length) return `<td class="grp-l right muted">—</td>`;
    const ps = portfolioStats(list);
    return `<td class="grp-l right"><div class="mono ${clsPnL(ps.overall)}" style="font-weight:700;">${inr(ps.overall, true)}</div><div><span class="status-pill status-${ps.openCount > 0 ? "OPEN" : "CLOSED"}">${ps.openCount > 0 ? "OPEN" : "CLD"}</span></div></td>`;
  }
  function buildMatrixRow(r, fTf) {
    const isExp = state.expandedSc.has(r.t);
    const hasOpen = tradesForTicker(r.t).some(t => !t.isExited);
    const rTf = focusTfForRow(r, fTf);
    const ft = evalTf(r.tf && r.tf[rTf]);
    const chg = ft && ft.p != null ? ft.p : r.p;
    const bs = ft ? `<span class="pos">${ft.bs}</span>/<span class="neg">${ft.ss}</span>` : "—";
    const age = ft && ft.bc != null ? `${ft.bc}b` : "—";
    const fTip = fTf === "BEST" ? ` title="Resolved Best TF: ${esc(rTf)}"` : "";
    let html = `<tr class="data-row ${hasOpen ? "has-open" : ""}">
      ${tickerMetaCell(r, isExp)}${tradeToggleCell(r)}
      <td class="right mono">${num(r.c)}</td><td class="right mono ${clsPnL(chg)}">${pct(chg)}</td>
      ${bestTfCell(r)}
      ${TFS.map(t => compactTfCell(r.tf && r.tf[t.id], t.id)).join("")}
      <td class="grp-l mono"${fTip}>${bs}${fTf === "BEST" ? `<div class="muted" style="font-size:9px;">${esc(rTf)}</div>` : ""}</td><td class="mono dim">${age}</td>
      ${tradePnlCell(r)}</tr>`;
    if (isExp) html += buildScreenerDetailRow(r, 8 + TFS.length);
    return html;
  }
  function buildIndicatorRow(r, fTf) {
    const isExp = state.expandedSc.has(r.t);
    const rTf = focusTfForRow(r, fTf);
    const tf = evalTf(r.tf && r.tf[rTf]);
    const hasOpen = tradesForTicker(r.t).some(t => !t.isExited);
    const chg = tf && tf.p != null ? tf.p : r.p;
    const histBadges = tf && tf.h ? tf.h.map(h => `<span class="sig-pill ${sigClass(h[0])}" title="B:${h[1]} S:${h[2]} ${esc(h[3]||"")}">${esc(h[0]||"·")}</span>`).join(" ") : "—";
    let indCells = "";
    for (let i = 0; i < 8; i++) {
      if (!tf || !tf.i || tf.i[i] == null) indCells += `<td class="muted">—</td>`;
      else {
        const sIdx = tf.i[i];
        let lbl = IND_LABELS[sIdx] || "NONE";
        if (i === 7 && tf.adx != null) lbl += ` (${tf.adx})`;
        indCells += `<td class="${indStateClass(lbl)}" title="${esc(IND_REASONS[sIdx] || "")}" style="font-weight:600;">${esc(lbl)}</td>`;
      }
    }
    const newB = tf && tf.ns ? `<span class="sig-new ${tf.ns === "S" ? "sell" : ""}">NEW</span>` : "";
    let html = `<tr class="data-row ${hasOpen ? "has-open" : ""}">
      ${tickerMetaCell(r, isExp)}${tradeToggleCell(r)}
      <td class="right mono">${num(r.c)}</td><td class="right mono ${clsPnL(chg)}">${pct(chg)}</td>
      ${bestTfCell(r)}
      <td>${tf ? `<span class="sig-pill ${sigClass(tf.s)}">${esc(sigText(tf.s))}</span>${newB}${fTf === "BEST" ? `<div class="muted" style="font-size:9px;margin-top:1px;">${esc(rTf)}</div>` : ""}` : "—"}</td>
      <td class="mono pos">${tf ? tf.bs : "—"}</td><td class="mono neg">${tf ? tf.ss : "—"}</td>
      <td class="mono dim">${tf && tf.bc != null ? tf.bc : "—"}</td><td>${histBadges}</td>
      ${indCells}${tradePnlCell(r)}</tr>`;
    if (isExp) html += buildScreenerDetailRow(r, 19);
    return html;
  }
  function buildScreenerDetailRow(r, colspan) {
    const trList = tradesForTicker(r.t);
    const active = activeTradeForTicker(r.t);
    let tradeHtml = "";
    if (active) {
      const c = calcTrade(active);
      tradeHtml = `<div class="trade-panel" data-inline-trade="${esc(active.id)}">
        <div class="trade-panel-title">
          <span>Active / Latest Trade — ${esc(r.t)} <span class="status-pill status-${c.isClosed ? "CLOSED" : "OPEN"}">${c.isClosed ? "CLOSED" : "OPEN"}</span>${c.slHit ? ` <span class="status-pill status-SL">⚠ STOP-LOSS HIT</span>` : ""}${c.tgtHit ? ` <span class="status-pill status-OPEN" style="color:var(--buy);border-color:var(--buy-bd);">🎯 TARGET HIT</span>` : ""}</span>
          <div style="display:flex;gap:6px;align-items:center;flex-wrap:wrap;">
            <span class="mono ${clsPnL(c.net)}" style="font-size:12.5px;">${c.riskInr != null ? `Risk: <b class="warn">${inr(c.riskInr)}</b> · ` : ""}Gross: ${inr(c.gross, true)} · Charges: ${inr(c.charges)} · <b>Net: ${inr(c.net, true)} (${pct(c.netPct)})</b></span>
            <button class="btn btn-sm btn-primary" data-new-trade="${esc(r.t)}">+ Another</button>
            <button class="btn btn-sm" data-jump-broker="${esc(r.t)}|BUY|${esc(active.tf || state.prefs.focusTf)}">Broker ↗</button>
            <button class="btn btn-sm btn-sell" data-del-trade="${esc(active.id)}">Delete</button>
          </div>
        </div>
        <div class="trade-form-grid">
          <div class="field"><label>Timeframe</label><select data-tf-id="${esc(active.id)}" data-field="tf">${TF_IDS.map(id => `<option value="${id}" ${active.tf === id ? "selected" : ""}>${id}</option>`).join("")}</select></div>
          <div class="field"><label>Entry Signal</label><select data-tf-id="${esc(active.id)}" data-field="side"><option value="BUY" ${active.side === "BUY" ? "selected" : ""}>BUY (Long)</option><option value="SELL" ${active.side === "SELL" ? "selected" : ""}>SELL (Short)</option></select></div>
          <div class="field"><label>Entry Price (₹)</label><input type="number" step="0.01" class="mono" data-tf-id="${esc(active.id)}" data-field="entryPrice" value="${esc(active.entryPrice)}"></div>
          <div class="field"><label>Quantity</label><input type="number" step="1" min="1" class="mono" data-tf-id="${esc(active.id)}" data-field="qty" value="${esc(active.qty)}"></div>
          <div class="field"><label>Capital (₹)</label><input type="number" step="100" class="mono" data-tf-id="${esc(active.id)}" data-field="_cap" value="${Math.round(c.invested)}"></div>
          <div class="field"><label>Stop Loss (₹)</label><input type="number" step="0.01" min="0" class="mono" placeholder="Optional" data-tf-id="${esc(active.id)}" data-field="stopLoss" value="${esc(active.stopLoss ?? "")}"></div>
          <div class="field"><label>Target (₹)</label><input type="number" step="0.01" min="0" class="mono" placeholder="Optional" data-tf-id="${esc(active.id)}" data-field="targetPrice" value="${esc(active.targetPrice ?? "")}"></div>
          ${c.sl != null && Math.abs(c.entry - c.sl) > 0 ? `<div class="field"><label>Risk-Sized Qty (1% of ${inr(state.alloc)})</label><input type="text" class="mono" readonly value="${Math.max(1, Math.floor((state.alloc * 0.01) / Math.abs(c.entry - c.sl)))} sh (risk ${inr(state.alloc * 0.01)})"></div>` : ""}
          <div class="field"><label>Exit Toggle</label><label class="trade-toggle" style="padding:5px 0;"><span class="switch"><input type="checkbox" data-tf-id="${esc(active.id)}" data-field="isExited" ${active.isExited ? "checked" : ""}><span class="slider"></span></span><span class="dim">${active.isExited ? "Exited" : "Open"}</span></label></div>
          ${active.isExited ? `
            <div class="field"><label>Exit Price (₹)</label><input type="number" step="0.01" class="mono" data-tf-id="${esc(active.id)}" data-field="exitPrice" value="${esc(active.exitPrice ?? r.c ?? active.entryPrice)}"></div>
            <div class="field"><label>Charges (₹)</label><input type="number" step="0.01" min="0" class="mono" data-tf-id="${esc(active.id)}" data-field="charges" value="${esc(active.charges ?? 0)}"></div>
            <div class="field"><label>Exit Date</label><input type="date" data-tf-id="${esc(active.id)}" data-field="exitDate" value="${esc(active.exitDate || todayStr())}"></div>` : `
            <div class="field"><label>Charges (₹)</label><input type="number" step="0.01" min="0" class="mono" data-tf-id="${esc(active.id)}" data-field="charges" value="${esc(active.charges ?? 0)}"></div>
            <div class="field"><label>Live Close (₹)</label><input type="text" class="mono" readonly value="${num(r.c)}"></div>`}
        </div>
        ${trList.length > 1 ? `<div class="muted" style="margin-top:6px;font-size:11px;">${trList.length} total trades logged for ${esc(r.t)}.</div>` : ""}
      </div>`;
    } else {
      tradeHtml = `<div style="margin-bottom:10px;display:flex;align-items:center;gap:8px;flex-wrap:wrap;"><span class="dim">No active trade logged for <b>${esc(r.t)}</b>.</span><button class="btn btn-sm btn-buy" data-new-trade="${esc(r.t)}">+ Take Trade @ ₹${num(r.c)}</button><button class="btn btn-sm" data-jump-broker="${esc(r.t)}|BUY|${esc(focusTfForRow(r, state.prefs.focusTf))}">Trade on INDstocks ↗</button></div>`;
    }
    const indHead = `<tr><th class="left">TF</th><th>Signal</th><th>B/S</th><th>Age</th>${IND_NAMES.map(n => `<th>${esc(n)}</th>`).join("")}<th>RSI</th><th class="left">Bar</th></tr>`;
    const indRows = TFS.map(tdef => {
      const tf = evalTf(r.tf && r.tf[tdef.id]);
      if (!tf) return `<tr><td class="left"><b>${tdef.label}</b></td><td colspan="13" class="muted">No data</td></tr>`;
      const cells = [];
      for (let i = 0; i < 8; i++) {
        const sIdx = tf.i && tf.i[i];
        let lbl = (sIdx != null ? IND_LABELS[sIdx] : "—") || "NONE";
        if (i === 7 && tf.adx != null) lbl += ` (${tf.adx})`;
        cells.push(`<td class="${indStateClass(lbl)}" title="${esc(sIdx != null ? (IND_REASONS[sIdx] || "") : "")}">${esc(lbl)}</td>`);
      }
      return `<tr><td class="left"><b>${tdef.label}</b></td><td><span class="sig-pill ${sigClass(tf.s)}">${esc(sigText(tf.s))}</span>${tf.ns ? `<span class="sig-new ${tf.ns === "S" ? "sell" : ""}">NEW</span>` : ""}</td><td class="mono"><span class="pos">${tf.bs}</span>/<span class="neg">${tf.ss}</span></td><td class="mono dim">${tf.bc != null ? tf.bc : "—"}</td>${cells.join("")}<td class="mono">${tf.rsi != null ? tf.rsi : "—"}</td><td class="left muted mono">${esc(tf.ts || "")}</td></tr>`;
    }).join("");
    return `<tr class="detail-row"><td colspan="${colspan}">${tradeHtml}<div class="table-wrap"><table class="ind-grid-table"><thead>${indHead}</thead><tbody>${indRows}</tbody></table></div></td></tr>`;
  }

  // ---------------- PAGE 2: BACKTEST (6M) + STOP-LOSS SIMULATOR ----------------
  function btRowFromArr(ticker, tfId, arr, bestTf, bestNet) {
    const [n, w, gp, gl, dd, origNetPct, openFlag, avgBars] = arr;
    const costPct = Number(state.btSl.costPct) || 0;
    const closedN = Math.max(0, n - (openFlag ? 1 : 0));
    const costDragPct = closedN * costPct;
    const netPct = origNetPct - costDragPct;
    const wr = n > 0 ? (w / n) * 100 : 0;
    const pf = gl > 0 ? gp / gl : (gp > 0 ? Infinity : null);
    const uni = UNI_MAP.get(ticker) || LIVE_MAP.get(ticker) || {};
    return { ticker, name: uni.n || "", sec: uni.sec || "", cap: uni.cap || "", tf: tfId, n, w, gp, gl, dd, netPct, origNetPct, costDragPct, netInr: state.alloc * (netPct / 100), wr, pf, openFlag, avgBars, bestTf, bestNet };
  }
  function bestTfForTicker(btMap) {
    const costPct = Number(state.btSl.costPct) || 0;
    let bestTf = null, bestNet = -Infinity;
    for (const id of TF_IDS) {
      const a = btMap && btMap[id]; if (!a || a[0] === 0) continue;
      const adj = a[5] - Math.max(0, a[0] - (a[6] ? 1 : 0)) * costPct;
      if (adj > bestNet) { bestNet = adj; bestTf = id; }
    }
    return { bestTf, bestNet: bestTf ? bestNet : null };
  }

  function renderBacktestTiles() {
    renderTileGroup("bt-cost-tiles", "Cost/RT", [
      { v: 0, l: "0%" }, { v: 0.1, l: "0.1%" }, { v: 0.15, l: "0.15%" }, { v: 0.2, l: "0.2%" }, { v: 0.25, l: "0.25%" }, { v: 0.35, l: "0.35%" }, { v: 0.5, l: "0.5%" },
    ], state.btSl.costPct, "data-bt-cost");
    renderTileGroup("bt-sl-tiles", "Fixed SL", [
      { v: 0, l: "Off" }, { v: 1, l: "1%" }, { v: 2, l: "2%" }, { v: 3, l: "3%" }, { v: 5, l: "5%" }, { v: 8, l: "8%" },
    ], state.btSl.fixedSl, "data-bt-sl");
    renderTileGroup("bt-hold-tiles", "Min Hold", [
      { v: 0, l: "Off" }, { v: 2, l: "2b" }, { v: 3, l: "3b" }, { v: 5, l: "5b" },
    ], state.btSl.minHold, "data-bt-hold");
    renderTileGroup("bt-cd-tiles", "Cooldown", [
      { v: 0, l: "Off" }, { v: 1, l: "1b" }, { v: 2, l: "2b" }, { v: 3, l: "3b" },
    ], state.btSl.cooldown, "data-bt-cd");
    renderTileGroup("bt-tf-tiles", "Timeframe", [
      { v: "BEST", l: "Best TF" }, { v: "ALL", l: "All TFs" }, ...TFS.map(t => ({ v: t.id, l: t.label })),
    ], state.bt.tf, "data-bt-tf");
    renderTileGroup("bt-cap-tiles", "Cap", [
      { v: "", l: "All" }, { v: "LARGE", l: "Large" }, { v: "MID", l: "Mid" }, { v: "SMALL", l: "Small" },
    ], state.bt.cap, "data-bt-cap");
    renderTileGroup("bt-sort-tiles", "Sort", [
      { v: "net_desc", l: "Net P&L ↓" }, { v: "net_asc", l: "Net P&L ↑" },
      { v: "wr_desc", l: "Win Rate ↓" }, { v: "pf_desc", l: "Profit Factor ↓" },
      { v: "dd_asc", l: "Max DD ↑" }, { v: "trades_desc", l: "Trades ↓" }, { v: "ticker_asc", l: "Ticker A–Z" },
    ], state.bt.sort, "data-bt-sort");
    renderTileGroup("bt-size-tiles", "Rows", [
      { v: 50, l: "50" }, { v: 100, l: "100" }, { v: 250, l: "250" }, { v: 9999, l: "All" },
    ], state.bt.size, "data-bt-size");
    document.getElementById("bt-edge-btn").classList.toggle("active", !!state.bt.edgeOnly);
  }

  function renderBacktest() {
    renderHealthHeader();
    renderBacktestTiles();
    const btObj = D.backtest || {}, tickers = Object.keys(btObj);
    if (!tickers.length) {
      document.getElementById("bt-kpis").innerHTML = "";
      document.getElementById("bt-tf-strip").innerHTML = "";
      document.getElementById("bt-sector-chart").innerHTML = `<div class="muted">${BT_SUMMARY_STATE.status === "loading" ? "Loading bt_summary.json…" : "No backtest summary loaded yet. Run Backtest Scan workflow."}</div>`;
      document.getElementById("bt-table").innerHTML = "";
      document.getElementById("bt-pager").innerHTML = "";
      document.getElementById("bt-count").textContent = "0 rows";
      return;
    }
    const q = document.getElementById("bt-search").value.trim().toUpperCase();
    const { sector: sec, cap, tf: tfFilter, sort: sortBy, size } = state.bt;
    const baseTickers = tickers.filter(t => {
      const u = UNI_MAP.get(t) || LIVE_MAP.get(t) || {};
      if (q && !(t.toUpperCase().includes(q) || (u.n || "").toUpperCase().includes(q) || (u.sec || "").toUpperCase().includes(q))) return false;
      if (sec && u.sec !== sec) return false;
      if (cap && u.cap !== cap) return false;
      return true;
    });
    let bestOverallTf = "—", bestOverallPnl = -Infinity;
    document.getElementById("bt-tf-strip").innerHTML = TFS.map(tdef => {
      let totN = 0, totW = 0, totGp = 0, totGl = 0, totNetPct = 0, totClosed = 0;
      for (const t of baseTickers) { const a = btObj[t] && btObj[t][tdef.id]; if (!a) continue; totN += a[0]; totW += a[1]; totGp += a[2]; totGl += a[3]; totNetPct += a[5]; totClosed += Math.max(0, a[0] - (a[6] ? 1 : 0)); }
      totNetPct -= totClosed * (Number(state.btSl.costPct) || 0);
      const totPnl = state.alloc * (totNetPct / 100), wr = totN > 0 ? (totW / totN) * 100 : 0;
      const pf = totGl > 0 ? (totGp / totGl).toFixed(2) : (totGp > 0 ? "∞" : "—");
      if (totN > 0 && totPnl > bestOverallPnl) { bestOverallPnl = totPnl; bestOverallTf = tdef.label; }
      return `<div class="tf-card ${tfFilter === tdef.id ? "active" : ""}" data-bt-card="${tdef.id}">
        <div class="tf-card-head"><span>${tdef.label}</span><span class="muted" style="font-weight:400;font-size:10px;">${tdef.id === "30m" ? "60d" : "6M"}</span></div>
        <div class="tf-card-pnl ${clsPnL(totPnl)}">${inr(totPnl, true)}</div>
        <div class="tf-card-meta"><span>WR ${wr.toFixed(1)}%</span><span>PF ${pf}</span><span>${totN} tr</span></div></div>`;
    }).join("");

    let rows = [];
    for (const t of baseTickers) {
      const m = btObj[t] || {}, { bestTf, bestNet } = bestTfForTicker(m);
      if (tfFilter === "BEST") { if (bestTf) rows.push(btRowFromArr(t, bestTf, m[bestTf], bestTf, bestNet)); }
      else if (tfFilter === "ALL") { for (const id of TF_IDS) if (m[id] && m[id][0] > 0) rows.push(btRowFromArr(t, id, m[id], bestTf, bestNet)); }
      else if (m[tfFilter]) rows.push(btRowFromArr(t, tfFilter, m[tfFilter], bestTf, bestNet));
    }
    if (state.bt.edgeOnly) rows = rows.filter(r => r.n >= 5 && r.netPct > 0 && r.wr >= 50 && (r.pf === Infinity || (r.pf ?? 0) >= 1.2));

    // Sector net P&L clickable pills
    const secMap = new Map();
    for (const r of rows) { const k = r.sec || "Other"; if (!secMap.has(k)) secMap.set(k, { sec: k, pnl: 0 }); secMap.get(k).pnl += r.netInr; }
    const secArr = [...secMap.values()].sort((a, b) => b.pnl - a.pnl);
    const secShow = secArr.length > 10 ? [...secArr.slice(0, 5), ...secArr.slice(-5)] : secArr;
    const secMax = Math.max(1, ...secShow.map(s => Math.abs(s.pnl)));
    document.getElementById("bt-sector-chart").innerHTML = `<div class="insight-title"><span>Sector Net P&amp;L (${esc(tfFilter)} · ${secArr.length} sectors)</span><span class="muted" style="font-weight:400;text-transform:none;">Click a tile to filter</span></div>
      <div class="tile-scroll"><button type="button" class="tile ${sec === "" ? "active" : ""}" data-bt-sec="">All</button>${secShow.map(s => `<button type="button" class="tile ${sec === s.sec ? "active" : ""}" data-bt-sec="${esc(s.sec)}"><span>${esc(s.sec)}</span><span class="bar-bg" style="width:36px;margin:0;"><span class="bar-fill" style="width:${Math.round(Math.abs(s.pnl)/secMax*100)}%;background:${s.pnl >= 0 ? "var(--buy)" : "var(--sell)"};"></span></span><b class="mono ${clsPnL(s.pnl)}">${inr(s.pnl, true)}</b></button>`).join("")}</div>`;

    let aggN = 0, aggW = 0, aggGp = 0, aggGl = 0, aggNetPct = 0, maxDd = 0, sumDd = 0;
    for (const r of rows) { aggN += r.n; aggW += r.w; aggGp += r.gp; aggGl += r.gl; aggNetPct += r.netPct; if (r.dd > maxDd) maxDd = r.dd; sumDd += r.dd; }
    const aggWr = aggN > 0 ? (aggW / aggN) * 100 : null;
    const aggPf = aggGl > 0 ? aggGp / aggGl : (aggGp > 0 ? Infinity : null);
    const aggNetInr = state.alloc * (aggNetPct / 100);
    document.getElementById("bt-kpis").innerHTML = `
      <div class="kpi"><div class="kpi-label">Total Trades</div><div class="kpi-val">${aggN.toLocaleString("en-IN")}</div><div class="kpi-sub">${rows.length} stock-TF rows</div></div>
      <div class="kpi"><div class="kpi-label">Win Rate</div><div class="kpi-val">${aggWr != null ? aggWr.toFixed(1) + "%" : "—"}</div><div class="kpi-sub">${aggW} wins / ${aggN}</div></div>
      <div class="kpi"><div class="kpi-label">Profit Factor</div><div class="kpi-val ${aggPf != null && aggPf >= 1 ? "pos" : "neg"}">${aggPf === Infinity ? "∞" : (aggPf != null ? aggPf.toFixed(2) : "—")}</div><div class="kpi-sub">Gross win / loss</div></div>
      <div class="kpi"><div class="kpi-label">Avg / Worst DD</div><div class="kpi-val neg">${(rows.length ? sumDd / rows.length : 0).toFixed(1)}%</div><div class="kpi-sub">Worst: -${maxDd.toFixed(1)}%</div></div>
      <div class="kpi"><div class="kpi-label">Aggregate Net P&amp;L</div><div class="kpi-val ${clsPnL(aggNetInr)}">${inr(aggNetInr, true)}</div><div class="kpi-sub">${pct(rows.length ? aggNetPct / rows.length : 0)} avg/row</div></div>
      <div class="kpi"><div class="kpi-label">Best Timeframe</div><div class="kpi-val pos">${esc(bestOverallTf)}</div><div class="kpi-sub">${bestOverallPnl > -Infinity ? inr(bestOverallPnl, true) : "—"}</div></div>`;

    rows.sort((a, b) => {
      switch (sortBy) {
        case "net_asc": return a.netPct - b.netPct;
        case "wr_desc": return b.wr - a.wr;
        case "pf_desc": return (b.pf === Infinity ? 1e9 : (b.pf ?? -1)) - (a.pf === Infinity ? 1e9 : (a.pf ?? -1));
        case "dd_asc": return a.dd - b.dd;
        case "trades_desc": return b.n - a.n;
        case "ticker_asc": return a.ticker.localeCompare(b.ticker);
        default: return b.netPct - a.netPct;
      }
    });
    document.getElementById("bt-count").textContent = `${rows.length} rows`;
    const pages = Math.max(1, Math.ceil(rows.length / size));
    state.bt.page = Math.min(Math.max(1, state.bt.page), pages);
    const slice = rows.slice((state.bt.page - 1) * size, state.bt.page * size);
    const head = `<thead><tr><th class="left">Ticker</th><th class="left">Sector</th><th>Cap</th><th>TF</th><th>Trades</th><th>Win Rate</th><th>Profit Factor</th><th>Max DD%</th><th class="right">Net P&amp;L (₹)</th><th class="right">Net P&amp;L (%)</th><th>Avg Bars</th><th>Best TF</th></tr></thead>`;
    const body = slice.map(r => {
      const key = r.ticker + "|" + r.tf, isExp = state.expandedBt.has(key);
      const pfStr = r.pf === Infinity ? "∞" : (r.pf != null ? r.pf.toFixed(2) : "—");
      let html = `<tr class="data-row">
        <td class="left"><div class="tk-wrap"><button class="exp-btn" data-exp-bt="${esc(key)}">${isExp ? "▾" : "▸"}</button><div><div class="tk-name">${esc(r.ticker)}<button type="button" class="jump-link" data-jump-sc="${esc(r.ticker)}">Live ↗</button></div><div class="tk-sub">${esc(r.name)}</div></div></div></td>
        <td class="left dim">${esc(r.sec || "—")}</td>
        <td>${r.cap ? `<span class="cap-pill cap-${esc(r.cap)}">${esc(r.cap)}</span>` : "—"}</td>
        <td><b>${esc(r.tf)}</b></td>
        <td class="mono"><button class="btn btn-sm" data-open-bt-tf="${esc(r.ticker)}|${esc(r.tf)}|${esc(key)}" style="font-family:var(--font-mono);padding:2px 7px;">${r.n}</button>${r.openFlag ? ` <span class="status-pill status-OPEN">M2M</span>` : ""}</td>
        <td class="mono">${r.wr.toFixed(1)}%<span class="bar-bg"><span class="bar-fill" style="width:${Math.min(100, r.wr)}%;background:${r.wr >= 50 ? "var(--buy)" : "var(--sell)"};"></span></span></td>
        <td class="mono ${r.pf != null && r.pf >= 1 ? "pos" : "neg"}">${pfStr}</td>
        <td class="mono neg">-${r.dd.toFixed(2)}%</td>
        <td class="right mono ${clsPnL(r.netInr)}" style="font-weight:700;">${inr(r.netInr, true)}</td>
        <td class="right mono ${clsPnL(r.netPct)}">${pct(r.netPct)}</td>
        <td class="mono dim">${r.avgBars != null ? r.avgBars.toFixed(1) : "—"}</td>
        <td>${r.bestTf ? `<span class="sig-pill ${r.bestNet >= 0 ? "sig-B" : "sig-S"}">${esc(r.bestTf)} (${pct(r.bestNet, 1)})</span>` : "—"}</td></tr>`;
      if (isExp) {
        const m = btObj[r.ticker] || {}, selTf = state.selectedBtTf[key] || null;
        const subRows = TFS.map(tdef => {
          const a = m[tdef.id];
          if (!a) return `<tr><td class="left"><b>${tdef.label}</b></td><td colspan="8" class="muted">No data</td></tr>`;
          const sr = btRowFromArr(r.ticker, tdef.id, a, r.bestTf, r.bestNet), isAct = selTf === tdef.id;
          return `<tr class="bt-sub-row ${isAct ? "active-tf" : ""}" data-select-bt-tf="${esc(key)}|${esc(tdef.id)}">
            <td class="left"><b>${tdef.label}</b> ${tdef.id === "30m" ? `<span class="muted">(60d)</span>` : ""}</td>
            <td class="mono">${sr.n}${sr.openFlag ? " (M2M)" : ""}</td>
            <td class="mono">${sr.wr.toFixed(1)}%</td>
            <td class="mono">${sr.pf === Infinity ? "∞" : (sr.pf != null ? sr.pf.toFixed(2) : "—")}</td>
            <td class="mono neg">-${sr.dd.toFixed(2)}%</td>
            <td class="right mono ${clsPnL(sr.netInr)}">${inr(sr.netInr, true)}</td>
            <td class="right mono ${clsPnL(sr.netPct)}">${pct(sr.netPct)}</td>
            <td class="mono dim">${sr.avgBars.toFixed(1)}</td>
            <td>${sr.n > 0 ? `<button class="btn btn-sm ${isAct ? "btn-primary" : ""}" data-select-bt-tf="${esc(key)}|${esc(tdef.id)}">${isAct ? "Hide ▴" : `View ${sr.n} trades ▸`}</button>` : `<span class="muted">0</span>`}</td></tr>`;
        }).join("");
        const tradeLogHtml = selTf ? renderBtTradesPanel(r.ticker, selTf, false) : `<div class="muted" style="font-size:11.5px;margin-top:8px;">Click any timeframe row above to inspect every individual trade with live stop-loss simulation &amp; indicator audit.</div>`;
        html += `<tr class="detail-row"><td colspan="12"><div style="font-size:11.5px;color:var(--accent);font-weight:700;margin-bottom:6px;">All 7 Timeframes — ${esc(r.ticker)} (Alloc: ${inr(state.alloc)}/signal)</div><div class="table-wrap"><table class="ind-grid-table"><thead><tr><th class="left">TF</th><th>Trades</th><th>Win Rate</th><th>Profit Factor</th><th>Max DD%</th><th class="right">Net P&amp;L (₹)</th><th class="right">Net P&amp;L (%)</th><th>Avg Bars</th><th>Trade Log</th></tr></thead><tbody>${subRows}</tbody></table></div>${tradeLogHtml}</td></tr>`;
      }
      return html;
    }).join("");
    document.getElementById("bt-table").innerHTML = head + `<tbody>${body || `<tr><td colspan="12" class="muted" style="padding:24px;">No matching backtest rows.</td></tr>`}</tbody>`;
    document.getElementById("bt-pager").innerHTML = pagerHtml(rows.length, state.bt.page, size, "bt");
    if (state.btModal) document.getElementById("bt-modal-body").innerHTML = renderBtTradesPanel(state.btModal.ticker, state.btModal.tf, true);
  }

  // ---------------- Backtest Per-Trade Drilldown & SL Simulation ----------------
  function getBtTradeUi(ticker, tf) {
    const k = `${ticker}|${tf}`;
    if (!state.btTradeUi[k]) state.btTradeUi[k] = { filter: "ALL", sort: "idx", dir: "a", size: 50, page: 1, expRows: new Set() };
    return state.btTradeUi[k];
  }
  function getCachedBtTrades(tk) { return (D.backtest_trades && D.backtest_trades[tk]) || (BT_TRADE_CACHE.has(tk) ? BT_TRADE_CACHE.get(tk) : null); }
  function ensureBtTradesLoaded(tk) {
    if (getCachedBtTrades(tk) || BT_TRADE_LOADING.has(tk)) return;
    BT_TRADE_LOADING.add(tk); BT_TRADE_ERR.delete(tk);
    const url = `${META.bt_trades_dir || "bt_trades"}/${encodeURIComponent(tk)}.json`;
    fetch(url).then(res => { if (!res.ok) throw new Error(`HTTP ${res.status} (${url})`); return res.json(); })
      .then(data => { BT_TRADE_CACHE.set(tk, data || {}); BT_TRADE_LOADING.delete(tk); if (state.page === "backtest" || state.btModal) renderBacktest(); })
      .catch(err => { BT_TRADE_LOADING.delete(tk); BT_TRADE_ERR.set(tk, err.message || String(err)); if (state.page === "backtest" || state.btModal) renderBacktest(); });
  }
  function fmtHoldDuration(inTs, outTs) {
    if (!inTs || !outTs) return "";
    const p = s => new Date(String(s).replace(" ", "T") + (String(s).length <= 10 ? "T00:00:00+05:30" : "+05:30"));
    const a = p(inTs), b = p(outTs);
    if (isNaN(a) || isNaN(b)) return "";
    const mins = Math.max(0, Math.round((b - a) / 60000));
    if (mins < 60) return `${mins}m`;
    const hrs = Math.floor(mins / 60), rm = mins % 60;
    if (hrs < 24) return rm ? `${hrs}h ${rm}m` : `${hrs}h`;
    const d = Math.floor(hrs / 24), rh = hrs % 24;
    return rh && d < 7 ? `${d}d ${rh}h` : `${d}d`;
  }
  function simulateBtTrades(rawList, alloc, slCfg) {
    const fixedSl = Number(slCfg.fixedSl) || 0;
    const minHold = parseInt(slCfg.minHold, 10) || 0;
    const cooldown = parseInt(slCfg.cooldown, 10) || 0;
    const costPct = Number(slCfg.costPct) || 0;
    const simActive = fixedSl > 0 || minHold > 0 || cooldown > 0 || costPct > 0;
    let origEq = alloc, eq = alloc, peak = alloc, stoppedOut = 0, skipped = 0, skipRemaining = 0, totCost = 0;
    const basePts = [{ eq: alloc, label: "Start" }], simPts = [{ eq: alloc, label: "Start" }];

    const rows = rawList.map((t, i) => {
      const [inTs, outTs, inP, outP, inBs, inSs, outBs, outSs, bars, openFlag, inInds, outInds, inRsi, outRsi, inAdx, outAdx, storedReason] = t;
      const origReason = storedReason || (openFlag ? "M2M" : "SELL");
      const origPnlPct = inP > 0 ? ((outP / inP) - 1) * 100 : 0;
      const origPnl = alloc * (origPnlPct / 100);
      origEq += origPnl;
      basePts.push({ eq: origEq, label: `#${i + 1} ${outTs}` });

      let isSkipped = false, skipWhy = "", effOutP = outP, effReason = origReason;
      if (skipRemaining > 0 && !openFlag) { isSkipped = true; skipWhy = "COOLDOWN"; skipRemaining--; skipped++; }
      else if (minHold > 0 && !openFlag && bars < minHold && origReason === "SELL") { isSkipped = true; skipWhy = "MIN_HOLD"; skipped++; }
      else if (fixedSl > 0 && origPnlPct < -fixedSl) {
        effOutP = inP * (1 - fixedSl / 100);
        effReason = "SL"; stoppedOut++;
        if (cooldown > 0) skipRemaining = cooldown;
      } else if (origReason === "SL" || origReason === "TSL" || origReason === "ATR_SL" || origReason === "ST_SL") {
        stoppedOut++;
        if (cooldown > 0) skipRemaining = cooldown;
      }

      const units = inP > 0 ? alloc / inP : 0;
      const wholeQty = inP > 0 ? Math.floor(alloc / inP) : 0;
      const exitVal = inP > 0 ? alloc * (effOutP / inP) : alloc;
      const grossPnl = isSkipped ? 0 : (exitVal - alloc);
      const tradeCost = (!isSkipped && !openFlag && costPct > 0) ? alloc * (costPct / 100) : 0;
      totCost += tradeCost;
      const pnl = grossPnl - tradeCost;
      const pnlPct = isSkipped ? 0 : (inP > 0 ? ((effOutP / inP) - 1) * 100 - (!openFlag ? costPct : 0) : 0);
      if (!isSkipped) { eq += pnl; if (eq > peak) peak = eq; simPts.push({ eq, label: `#${i + 1} ${outTs}` }); }
      const ddPct = peak > 0 ? Math.min(100, ((peak - eq) / peak) * 100) : 0;
      return {
        idx: i + 1, inTs, outTs, inP, outP: effOutP, origOutP: outP, inBs, inSs, outBs, outSs, bars,
        openFlag: !!openFlag, inInds: inInds || [], outInds: outInds || [], inRsi, outRsi, inAdx, outAdx,
        exitReason: isSkipped ? skipWhy : effReason, isSkipped,
        amtUsed: alloc, units, wholeQty, exitVal, tradeCost, pnl, pnlPct, origPnl, origPnlPct, cumEq: eq, ddPct,
        dur: fmtHoldDuration(inTs, outTs),
      };
    });
    return { rows, simActive, stoppedOut, skipped, totCost, origNet: origEq - alloc, simNet: eq - alloc, basePts, simPts };
  }
  function indSummaryTitle(inds, rsi, adx) {
    if (!inds || !inds.length) return "";
    const parts = IND_NAMES.map((name, i) => `${name}: ${inds[i] != null ? (IND_LABELS[inds[i]] || "NONE") : "NONE"}${i === 7 && adx != null ? ` (${adx})` : ""}`);
    if (rsi != null) parts.push(`RSI val: ${rsi}`);
    return parts.join("\n");
  }
  function exportBtTradesCsv(ticker, tf) {
    const data = getCachedBtTrades(ticker), raw = (data && data[tf]) || [];
    if (!raw.length) { alert("No trades loaded to export."); return; }
    const sim = simulateBtTrades(raw, state.alloc, state.btSl);
    const csvEsc = v => { const s = String(v ?? ""); return /[",\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s; };
    const headers = ["Trade#","Status","Exit_Reason","Ticker","Timeframe","Time_In_IST","Time_Out_IST","Entry_BuyScore","Entry_SellScore","Price_In","Exit_BuyScore","Exit_SellScore","Price_Out","Amount_Used_INR","Units_Virtual","Exit_Value_INR","PnL_INR","PnL_Pct","Bars_Held","Duration","Cum_Equity_INR","Drawdown_Pct","Entry_RSI","Exit_RSI","Entry_ADX","Exit_ADX",...IND_NAMES.map(n=>`Entry_${n}`),...IND_NAMES.map(n=>`Exit_${n}`)];
    const lines = [headers.join(",")];
    for (const r of sim.rows) {
      lines.push([r.idx, r.isSkipped ? "SKIPPED" : (r.openFlag ? "OPEN_M2M" : "CLOSED"), r.exitReason, ticker, tf, r.inTs, r.outTs, r.inBs, r.inSs, r.inP.toFixed(2), r.outBs, r.outSs, r.outP.toFixed(2), r.amtUsed.toFixed(2), r.units.toFixed(4), r.exitVal.toFixed(2), r.pnl.toFixed(2), r.pnlPct.toFixed(2), r.bars, r.dur, r.cumEq.toFixed(2), r.ddPct.toFixed(2), r.inRsi ?? "", r.outRsi ?? "", r.inAdx ?? "", r.outAdx ?? "", ...IND_NAMES.map((_, i) => r.inInds[i] != null ? (IND_LABELS[r.inInds[i]] || "") : ""), ...IND_NAMES.map((_, i) => r.outInds[i] != null ? (IND_LABELS[r.outInds[i]] || "") : "")].map(csvEsc).join(","));
    }
    const blob = new Blob([lines.join("\n")], { type: "text/csv;charset=utf-8;" });
    const a = document.createElement("a"); a.href = URL.createObjectURL(blob); a.download = `${ticker}_${tf}_backtest_trades.csv`; a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 500);
  }
  function renderBtTradesPanel(ticker, tf, inModal) {
    const key = `${ticker}|${tf}`, cached = getCachedBtTrades(ticker);
    if (!cached) {
      ensureBtTradesLoaded(ticker);
      const err = BT_TRADE_ERR.get(ticker);
      return `<div class="bt-trades-box"><div class="muted">${err ? `Could not load bt_trades/${esc(ticker)}.json (${esc(err)}).` : `Loading trades for ${esc(ticker)} (${esc(tf)})…`}</div></div>`;
    }
    const raw = cached[tf] || [];
    if (!raw.length) return `<div class="bt-trades-box"><div class="muted">No backtest trades recorded for <b>${esc(ticker)} (${esc(tf)})</b>.</div></div>`;
    const ui = getBtTradeUi(ticker, tf);
    const sim = simulateBtTrades(raw, state.alloc, state.btSl);
    const activeRows = sim.rows.filter(x => !x.isSkipped);
    const wins = activeRows.filter(x => x.pnl > 0), losses = activeRows.filter(x => x.pnl <= 0), opens = activeRows.filter(x => x.openFlag);
    const bestTr = activeRows.length ? activeRows.reduce((a, b) => b.pnl > a.pnl ? b : a, activeRows[0]) : { pnl: 0, pnlPct: 0 };
    const worstTr = activeRows.length ? activeRows.reduce((a, b) => b.pnl < a.pnl ? b : a, activeRows[0]) : { pnl: 0, pnlPct: 0 };
    const wr = activeRows.length ? (wins.length / activeRows.length) * 100 : 0;
    const tdef = TFS.find(x => x.id === tf) || {};
    const slTag = sim.simActive ? ` · SL Sim: ${state.btSl.fixedSl ? `SL ${state.btSl.fixedSl}% ` : ""}${state.btSl.minHold ? `Hold≥${state.btSl.minHold}b ` : ""}${state.btSl.cooldown ? `CD ${state.btSl.cooldown}b` : ""}` : "";

    let filtered = sim.rows.filter(x => {
      if (ui.filter === "WIN") return !x.isSkipped && x.pnl > 0;
      if (ui.filter === "LOSS") return !x.isSkipped && x.pnl <= 0;
      if (ui.filter === "OPEN") return x.openFlag;
      if (ui.filter === "SL") return x.exitReason === "SL" || x.exitReason === "TSL";
      return true;
    });
    const dir = ui.dir === "d" ? -1 : 1;
    filtered.sort((a, b) => (ui.sort === "inTs" || ui.sort === "outTs") ? String(a[ui.sort]).localeCompare(String(b[ui.sort])) * dir : ((a[ui.sort] ?? 0) - (b[ui.sort] ?? 0)) * dir);
    const size = ui.size || 50, pages = Math.max(1, Math.ceil(filtered.length / size));
    ui.page = Math.min(Math.max(1, ui.page), pages);
    const slice = filtered.slice((ui.page - 1) * size, ui.page * size);
    const arrow = k => ui.sort === k ? (ui.dir === "a" ? " ▲" : " ▼") : "";

    const head = `<thead><tr>
      <th class="sortable" data-bttr-sort="${esc(key)}|idx">#${arrow("idx")}</th><th>Status</th>
      <th class="left sortable" data-bttr-sort="${esc(key)}|inTs">Time In (IST)${arrow("inTs")}</th>
      <th class="left sortable" data-bttr-sort="${esc(key)}|outTs">Time Out (IST)${arrow("outTs")}</th>
      <th>Call / Score</th><th class="right sortable" data-bttr-sort="${esc(key)}|inP">Price In${arrow("inP")}</th>
      <th>Exit / Reason</th><th class="right sortable" data-bttr-sort="${esc(key)}|outP">Price Out${arrow("outP")}</th>
      <th class="right">Amt Used</th><th class="right">Units</th><th class="right">Exit Value</th>
      <th class="right sortable" data-bttr-sort="${esc(key)}|pnl">P&amp;L (₹)${arrow("pnl")}</th>
      <th class="right sortable" data-bttr-sort="${esc(key)}|pnlPct">P&amp;L (%)${arrow("pnlPct")}</th>
      <th class="sortable" data-bttr-sort="${esc(key)}|bars">Bars / Hold${arrow("bars")}</th>
      <th class="right sortable" data-bttr-sort="${esc(key)}|cumEq">Cum. Eq (₹)${arrow("cumEq")}</th>
      <th class="right sortable" data-bttr-sort="${esc(key)}|ddPct">DD%${arrow("ddPct")}</th></tr></thead>`;

    const body = slice.map(tr => {
      const isExp = ui.expRows.has(tr.idx);
      const exCls = (tr.exitReason === "SL" || tr.exitReason === "TSL") ? "sig-SL" : (tr.openFlag ? "sig-N" : (tr.isSkipped ? "sig-X" : "sig-S"));
      let h = `<tr class="bt-tr-row ${tr.isSkipped ? "skipped" : ""}" data-bttr-exp="${esc(key)}|${tr.idx}">
        <td class="mono dim">${isExp ? "▾" : "▸"} ${tr.idx}</td>
        <td><span class="status-pill status-${tr.isSkipped ? "CLOSED" : (tr.openFlag ? "OPEN" : ((tr.exitReason === "SL" || tr.exitReason === "TSL") ? "SL" : "CLOSED"))}">${tr.isSkipped ? "SKIP" : (tr.openFlag ? "M2M" : (tr.exitReason === "SL" || tr.exitReason === "TSL" ? tr.exitReason : "CLD"))}</span></td>
        <td class="left mono" style="font-size:11px;">${esc(tr.inTs)}</td>
        <td class="left mono" style="font-size:11px;">${tr.openFlag ? `<span class="warn">${esc(tr.outTs)} (Open)</span>` : esc(tr.outTs)}</td>
        <td title="${esc(indSummaryTitle(tr.inInds, tr.inRsi, tr.inAdx))}"><span class="sig-pill sig-B">BUY</span> <span class="mono muted" style="font-size:10px;">B:${tr.inBs}/S:${tr.inSs}</span></td>
        <td class="right mono">${num(tr.inP)}</td>
        <td title="${esc(indSummaryTitle(tr.outInds, tr.outRsi, tr.outAdx))}"><span class="sig-pill ${exCls}">${esc(tr.exitReason)}</span> <span class="mono muted" style="font-size:10px;">B:${tr.outBs}/S:${tr.outSs}</span></td>
        <td class="right mono">${num(tr.outP)}</td>
        <td class="right mono dim">${inr(tr.amtUsed)}</td>
        <td class="right mono dim">${tr.units >= 1 ? num(tr.units, 2) : tr.units.toFixed(4)}</td>
        <td class="right mono">${inr(tr.exitVal)}</td>
        <td class="right mono ${clsPnL(tr.pnl)}" style="font-weight:700;">${inr(tr.pnl, true)}</td>
        <td class="right mono ${clsPnL(tr.pnlPct)}">${pct(tr.pnlPct)}</td>
        <td class="mono dim">${tr.bars}b${tr.dur ? ` <span style="font-size:10px;">· ${esc(tr.dur)}</span>` : ""}</td>
        <td class="right mono ${clsPnL(tr.cumEq - state.alloc)}">${inr(tr.cumEq)}</td>
        <td class="right mono neg">-${tr.ddPct.toFixed(2)}%</td></tr>`;
      if (isExp) {
        const cmpRows = IND_NAMES.map((name, i) => {
          const iIdx = tr.inInds[i], oIdx = tr.outInds[i];
          const iLbl = (iIdx != null ? (IND_LABELS[iIdx] || "NONE") : "—") + (i === 7 && tr.inAdx != null ? ` (${tr.inAdx})` : "");
          const oLbl = (oIdx != null ? (IND_LABELS[oIdx] || "NONE") : "—") + (i === 7 && tr.outAdx != null ? ` (${tr.outAdx})` : "");
          return `<tr><td class="left"><b>${esc(name)}</b></td><td class="${indStateClass(iLbl)}" style="font-weight:600;">${esc(iLbl)}</td><td class="${indStateClass(oLbl)}" style="font-weight:600;">${esc(oLbl)}</td></tr>`;
        }).join("");
        h += `<tr class="detail-row"><td colspan="16" style="padding:10px 14px;background:#080e1a;"><div style="font-size:11px;color:var(--accent);font-weight:700;margin-bottom:6px;">Trade #${tr.idx} Indicator Audit — Entry (${esc(tr.inTs)} · RSI ${tr.inRsi ?? "—"}) vs Exit (${esc(tr.outTs)} · ${esc(tr.exitReason)} · RSI ${tr.outRsi ?? "—"})</div><div class="table-wrap" style="max-width:680px;"><table class="ind-grid-table"><thead><tr><th class="left">Indicator</th><th>At Entry (B:${tr.inBs}/S:${tr.inSs})</th><th>At Exit (B:${tr.outBs}/S:${tr.outSs})</th></tr></thead><tbody>${cmpRows}</tbody></table></div></td></tr>`;
      }
      return h;
    }).join("");

    return `<div class="bt-trades-box">
      <div class="bt-trades-head">
        <div class="bt-trades-title">${esc(ticker)} · ${esc(tf)} — ${sim.rows.length} Trades <span class="muted" style="font-weight:400;">(${esc(tdef.bt_window || "6mo")}${esc(slTag)})</span></div>
        <div style="display:flex;gap:4px;flex-wrap:wrap;align-items:center;">
          <button class="tile ${ui.filter === "ALL" ? "active" : ""}" data-bttr-filter="${esc(key)}|ALL">All (${sim.rows.length})</button>
          <button class="tile ${ui.filter === "WIN" ? "active t-buy" : ""}" data-bttr-filter="${esc(key)}|WIN">Win (${wins.length})</button>
          <button class="tile ${ui.filter === "LOSS" ? "active t-sell" : ""}" data-bttr-filter="${esc(key)}|LOSS">Loss (${losses.length})</button>
          ${sim.stoppedOut ? `<button class="tile ${ui.filter === "SL" ? "active t-warn" : ""}" data-bttr-filter="${esc(key)}|SL">SL (${sim.stoppedOut})</button>` : ""}
          ${opens.length ? `<button class="tile ${ui.filter === "OPEN" ? "active" : ""}" data-bttr-filter="${esc(key)}|OPEN">Open (${opens.length})</button>` : ""}
          ${[25,50,9999].map(n => `<button class="tile ${ui.size === n ? "active" : ""}" data-bttr-size="${esc(key)}|${n}">${n >= 9999 ? "All" : n}</button>`).join("")}
          ${!inModal ? `<button class="btn btn-sm" data-bttr-modal="${esc(key)}">⛶ Full</button>` : ""}
          <button class="btn btn-sm btn-primary" data-bttr-csv="${esc(key)}">⬇ CSV</button>
        </div>
      </div>
      <div class="bt-mini-kpis">
        <div class="bt-mini-kpi"><div class="l">Active (W/L)</div><div class="v">${activeRows.length} <span class="muted" style="font-size:10.5px;">(${wins.length}/${losses.length})</span></div></div>
        <div class="bt-mini-kpi"><div class="l">Win Rate</div><div class="v ${wr >= 50 ? "pos" : "neg"}">${wr.toFixed(1)}%</div></div>
        <div class="bt-mini-kpi"><div class="l">Stopped / Skipped</div><div class="v warn">${sim.stoppedOut} / ${sim.skipped}</div></div>
        <div class="bt-mini-kpi"><div class="l">Est. Costs (${state.btSl.costPct}%)</div><div class="v neg">-${inr(sim.totCost)}</div></div>
        <div class="bt-mini-kpi"><div class="l">Best / Worst</div><div class="v" style="font-size:11.5px;"><span class="pos">${inr(bestTr.pnl, true)}</span> / <span class="neg">${inr(worstTr.pnl, true)}</span></div></div>
        ${sim.simActive ? `<div class="bt-mini-kpi"><div class="l">Raw Signal P&amp;L</div><div class="v ${clsPnL(sim.origNet)}">${inr(sim.origNet, true)}</div></div>` : ""}
        <div class="bt-mini-kpi"><div class="l">${sim.simActive ? "Net (SL+Cost)" : "Net P&amp;L"}</div><div class="v ${clsPnL(sim.simNet)}">${inr(sim.simNet, true)} <span style="font-size:10px;">(${pct((sim.simNet / state.alloc) * 100, 1)})</span></div></div>
      </div>
      ${buildEquitySvg(sim.simPts, state.alloc, inModal ? 120 : 96, sim.simActive ? sim.basePts : null)}
      <div class="table-wrap" style="max-height:${inModal ? "58vh" : "500px"};overflow:auto;"><table class="ind-grid-table">${head}<tbody>${body || `<tr><td colspan="16" class="muted" style="padding:16px;">No trades match filter.</td></tr>`}</tbody></table></div>
      <div class="pager" style="margin-top:8px;"><span>Showing <b class="mono">${filtered.length ? (ui.page - 1) * size + 1 : 0}–${Math.min(filtered.length, ui.page * size)}</b> of <b class="mono">${filtered.length}</b></span><div class="pager-btns"><button class="btn btn-sm" data-bttr-pg="${esc(key)}|${ui.page - 1}" ${ui.page <= 1 ? "disabled" : ""}>‹ Prev</button><span class="mono" style="padding:0 6px;">${ui.page} / ${pages}</span><button class="btn btn-sm" data-bttr-pg="${esc(key)}|${ui.page + 1}" ${ui.page >= pages ? "disabled" : ""}>Next ›</button></div></div>
    </div>`;
  }

  // ---------------- PAGE 3: UNIVERSE ----------------
  function renderUniverse() {
    renderHealthHeader();
    const all = D.universe || [];
    const cntL = all.filter(u => u.cap === "LARGE").length, cntM = all.filter(u => u.cap === "MID").length, cntS = all.filter(u => u.cap === "SMALL").length;
    const passCnt = all.filter(u => u.g).length, scored = all.filter(u => u.sc != null);
    const avgSc = scored.length ? scored.reduce((a, b) => a + b.sc, 0) / scored.length : 0;
    document.getElementById("uni-kpis").innerHTML = `
      <div class="kpi"><div class="kpi-label">Universe Size</div><div class="kpi-val">${all.length}</div><div class="kpi-sub">from universe.csv</div></div>
      <div class="kpi"><div class="kpi-label">Large Cap</div><div class="kpi-val" style="color:#7dd3fc;">${cntL}</div><div class="kpi-sub">NIFTY 100</div></div>
      <div class="kpi"><div class="kpi-label">Mid Cap</div><div class="kpi-val" style="color:#d8b4fe;">${cntM}</div><div class="kpi-sub">NIFTY Midcap 150</div></div>
      <div class="kpi"><div class="kpi-label">Small Cap</div><div class="kpi-val warn">${cntS}</div><div class="kpi-sub">NIFTY Smallcap 250</div></div>
      <div class="kpi"><div class="kpi-label">Passing Gate</div><div class="kpi-val pos">${passCnt}</div><div class="kpi-sub">ROE&gt;10% &amp; D/E&lt;1.5</div></div>
      <div class="kpi"><div class="kpi-label">Avg Score</div><div class="kpi-val">${avgSc.toFixed(1)}</div><div class="kpi-sub">0–100 within cap</div></div>`;

    renderTileGroup("uni-cap-tiles", "Cap", [
      { v: "", l: "All", c: all.length }, { v: "LARGE", l: "Large", c: cntL }, { v: "MID", l: "Mid", c: cntM }, { v: "SMALL", l: "Small", c: cntS },
    ], state.uni.cap, "data-uni-cap");
    renderTileGroup("uni-gate-tiles", "Gate", [
      { v: "", l: "All" }, { v: "pass", l: "PASS", cls: "t-buy", c: passCnt }, { v: "fail", l: "Below", c: all.length - passCnt },
    ], state.uni.gate, "data-uni-gate");
    renderTileGroup("uni-size-tiles", "Rows", [
      { v: 50, l: "50" }, { v: 100, l: "100" }, { v: 250, l: "250" }, { v: 9999, l: "All" },
    ], state.uni.size, "data-uni-size");
    const uSecMap = new Map();
    for (const u of all) uSecMap.set(u.sec, (uSecMap.get(u.sec) || 0) + 1);
    const uSecItems = [{ v: "", l: "All", c: all.length }, ...[...uSecMap.entries()].sort((a, b) => b[1] - a[1]).map(([s, c]) => ({ v: s, l: s, c }))];
    renderTileGroup("uni-sector-tiles", "", uSecItems, state.uni.sector, "data-uni-sec");

    const q = document.getElementById("uni-search").value.trim().toUpperCase();
    const { sector: sec, cap, gate, size } = state.uni;
    let rows = all.filter(u => {
      if (q && !(u.t.toUpperCase().includes(q) || (u.n || "").toUpperCase().includes(q) || (u.sec || "").toUpperCase().includes(q))) return false;
      if (sec && u.sec !== sec) return false; if (cap && u.cap !== cap) return false;
      if (gate === "pass" && !u.g) return false; if (gate === "fail" && u.g) return false;
      return true;
    });
    const sk = state.uni.sort, dir = state.uni.dir === "d" ? -1 : 1;
    rows.sort((a, b) => {
      let x = a[sk], y = b[sk]; if (sk === "c") { x = liveClose(a.t) ?? a.c; y = liveClose(b.t) ?? b.c; }
      if (x == null && y == null) return 0; if (x == null) return 1; if (y == null) return -1;
      return typeof x === "string" ? x.localeCompare(y) * dir : (x - y) * dir;
    });
    document.getElementById("uni-count").textContent = `${rows.length} stocks`;
    const pages = Math.max(1, Math.ceil(rows.length / size));
    state.uni.page = Math.min(Math.max(1, state.uni.page), pages);
    const slice = rows.slice((state.uni.page - 1) * size, state.uni.page * size);
    const arrow = k => state.uni.sort === k ? (state.uni.dir === "a" ? " ▲" : " ▼") : "";
    const head = `<thead><tr><th class="left sortable" data-uni-sort="t">Ticker${arrow("t")}</th><th class="left sortable" data-uni-sort="n">Company${arrow("n")}</th><th class="right sortable" data-uni-sort="c">Close (₹)${arrow("c")}</th><th class="left sortable" data-uni-sort="sec">Sector${arrow("sec")}</th><th class="sortable" data-uni-sort="cap">Cap${arrow("cap")}</th><th class="right sortable" data-uni-sort="mc">MCap (₹ Cr)${arrow("mc")}</th><th class="sortable" data-uni-sort="sc">Fund. Score${arrow("sc")}</th><th class="left">Selection Basis</th><th>Gate</th></tr></thead>`;
    const body = slice.map(u => {
      const scPct = u.sc != null ? Math.min(100, Math.max(0, u.sc)) : 0;
      const scColor = scPct >= 65 ? "var(--buy)" : scPct >= 40 ? "var(--warn)" : "var(--sell)";
      const basis = [`ROE ${u.roe != null ? pctRaw(u.roe, 1) : "N/A"}`, `OPM ${u.opm != null ? pctRaw(u.opm, 1) : "N/A"}`, `Rev ${u.rg != null ? pctRaw(u.rg, 1) : "N/A"}`, `Earn ${u.eg != null ? pctRaw(u.eg, 1) : "N/A"}`, `D/E ${u.de != null ? u.de.toFixed(2) : "N/A"}`, `P/E ${u.pe != null ? u.pe.toFixed(1) : "N/A"}`, `(${u.mu ?? 0}/6)`].join(" · ");
      return `<tr class="data-row"><td class="left"><b>${esc(u.t)}</b><button type="button" class="jump-link" data-jump-sc="${esc(u.t)}">Live</button><button type="button" class="jump-link" data-jump-bt="${esc(u.t)}|BEST">BT</button></td><td class="left dim" style="max-width:210px;overflow:hidden;text-overflow:ellipsis;" title="${esc(u.n)}">${esc(u.n)}</td><td class="right mono">${num(liveClose(u.t) ?? u.c)}</td><td class="left dim">${esc(u.sec)}</td><td><span class="cap-pill cap-${esc(u.cap)}">${esc(u.cap)}</span></td><td class="right mono dim">${u.mc != null ? Math.round(u.mc).toLocaleString("en-IN") : "—"}</td><td class="mono"><b>${u.sc != null ? u.sc.toFixed(1) : "—"}</b><span class="bar-bg"><span class="bar-fill" style="width:${scPct}%;background:${scColor};"></span></span></td><td class="left muted" style="font-size:11px;">${esc(basis)}</td><td>${u.g ? `<span class="sig-pill sig-B">PASS</span>` : `<span class="sig-pill sig-N">NO</span>`}</td></tr>`;
    }).join("");
    document.getElementById("uni-table").innerHTML = head + `<tbody>${body || `<tr><td colspan="9" class="muted" style="padding:24px;">No matching stocks.</td></tr>`}</tbody>`;
    document.getElementById("uni-pager").innerHTML = pagerHtml(rows.length, state.uni.page, size, "uni");
  }

  // ---------------- PAGE 4: TRADE JOURNAL ----------------
  function groupAnalytics(list, keyFn) {
    const map = new Map();
    for (const tr of list) {
      const k = keyFn(tr); if (!map.has(k)) map.set(k, { key: k, total: 0, closed: 0, wins: 0, gross: 0, charges: 0, net: 0 });
      const g = map.get(k), c = calcTrade(tr);
      g.total++; g.gross += c.gross; g.charges += c.charges; g.net += c.net;
      if (c.isClosed) { g.closed++; if (c.net > 0) g.wins++; }
    }
    return [...map.values()].map(g => ({ ...g, wr: g.closed > 0 ? (g.wins / g.closed) * 100 : null }));
  }
  function renderBestWorstList(items) {
    if (!items.length) return `<div class="muted" style="font-size:12px;">Log trades on Page 1 or click "+ Log Manual Trade".</div>`;
    const sorted = [...items].sort((a, b) => b.net - a.net);
    const best = sorted.slice(0, 5), worst = sorted.filter(x => x.net < 0).slice(-5).reverse();
    const rowHtml = g => `<div style="display:flex;justify-content:space-between;align-items:center;padding:5px 0;border-bottom:1px solid rgba(34,48,75,.5);font-size:12px;"><span><b>${esc(g.key)}</b> <span class="muted">(${g.total} tr${g.wr != null ? " · WR " + g.wr.toFixed(0) + "%" : ""})</span></span><span class="mono ${clsPnL(g.net)}" style="font-weight:700;">${inr(g.net, true)}</span></div>`;
    return `<div style="font-size:11px;color:var(--buy);font-weight:700;margin-bottom:3px;text-transform:uppercase;">Top Performers</div>${best.map(rowHtml).join("")}<div style="font-size:11px;color:var(--sell);font-weight:700;margin:10px 0 3px;text-transform:uppercase;">Worst Performers</div>${worst.length ? worst.map(rowHtml).join("") : `<div class="muted" style="font-size:11.5px;">No losing entries yet.</div>`}`;
  }
  function renderTrades() {
    renderHealthHeader();
    renderTileGroup("tr-status-tiles", "Status", [
      { v: "", l: "All", c: state.trades.length },
      { v: "OPEN", l: "Open", c: state.trades.filter(t => !t.isExited).length },
      { v: "CLOSED", l: "Closed", c: state.trades.filter(t => t.isExited).length },
    ], state.tr.status, "data-tr-status");
    renderTileGroup("tr-tf-tiles", "Timeframe", [
      { v: "", l: "All" }, ...TFS.map(t => ({ v: t.id, l: t.label })),
    ], state.tr.tf, "data-tr-tf");

    const ps = portfolioStats(state.trades);
    const closedChrono = state.trades.filter(t => t.isExited).sort((a, b) => String(a.exitDate || a.updatedAt).localeCompare(String(b.exitDate || b.updatedAt)));
    let runEq = 0;
    const eqPts = closedChrono.length ? [{ eq: 0, label: "Start" }, ...closedChrono.map(t => { runEq += calcTrade(t).net; return { eq: runEq, label: `${t.ticker} (${t.exitDate || ""})` }; })] : [];
    document.getElementById("tr-equity-chart").innerHTML = eqPts.length >= 2 ? buildEquitySvg(eqPts, 0, 100) : "";

    document.getElementById("tr-kpis").innerHTML = `
      <div class="kpi"><div class="kpi-label">Total Trades</div><div class="kpi-val">${ps.total}</div><div class="kpi-sub">${ps.closedCount} closed · ${ps.openCount} open</div></div>
      <div class="kpi"><div class="kpi-label">Overall Net P&amp;L</div><div class="kpi-val ${clsPnL(ps.overall)}">${inr(ps.overall, true)}</div><div class="kpi-sub">After ${inr(ps.totalCharges)} charges</div></div>
      <div class="kpi"><div class="kpi-label">Realized P&amp;L</div><div class="kpi-val ${clsPnL(ps.realized)}">${inr(ps.realized, true)}</div><div class="kpi-sub">Closed trades only</div></div>
      <div class="kpi"><div class="kpi-label">Unrealized P&amp;L</div><div class="kpi-val ${clsPnL(ps.unrealized)}">${inr(ps.unrealized, true)}</div><div class="kpi-sub">Open vs latest Close</div></div>
      <div class="kpi"><div class="kpi-label">Win Rate</div><div class="kpi-val">${ps.wr != null ? ps.wr.toFixed(1) + "%" : "—"}</div><div class="kpi-sub">${ps.wins} winners / ${ps.closedCount} closed</div></div>
      <div class="kpi"><div class="kpi-label">Profit Factor</div><div class="kpi-val ${ps.pf != null && ps.pf >= 1 ? "pos" : "neg"}">${ps.pf === Infinity ? "∞" : (ps.pf != null ? ps.pf.toFixed(2) : "—")}</div><div class="kpi-sub">Closed trades</div></div>`;

    const byTf = groupAnalytics(state.trades, t => t.tf || "1D").sort((a, b) => b.net - a.net);
    const maxAbs = Math.max(1, ...byTf.map(g => Math.abs(g.net)));
    document.getElementById("tr-by-tf").innerHTML = `<thead><tr><th class="left">TF</th><th>Tr</th><th>WR%</th><th class="right">Charges</th><th class="right">Net P&amp;L</th><th>Visual</th></tr></thead><tbody>` +
      (byTf.length ? byTf.map(g => `<tr><td class="left"><b>${esc(g.key)}</b></td><td class="mono">${g.total}</td><td class="mono">${g.wr != null ? g.wr.toFixed(0) + "%" : "—"}</td><td class="right mono dim">${inr(g.charges)}</td><td class="right mono ${clsPnL(g.net)}" style="font-weight:700;">${inr(g.net, true)}</td><td><span class="bar-bg" style="width:60px;margin:0;"><span class="bar-fill" style="width:${Math.round(Math.abs(g.net)/maxAbs*100)}%;background:${g.net >= 0 ? "var(--buy)" : "var(--sell)"};"></span></span></td></tr>`).join("") : `<tr><td colspan="6" class="muted" style="padding:14px;">No trades logged yet.</td></tr>`) + `</tbody>`;
    document.getElementById("tr-best-worst-stock").innerHTML = renderBestWorstList(groupAnalytics(state.trades, t => t.ticker));
    document.getElementById("tr-best-worst-combo").innerHTML = renderBestWorstList(groupAnalytics(state.trades, t => `${t.ticker} · ${t.tf || "1D"}`));

    const q = document.getElementById("tr-search").value.trim().toUpperCase();
    const filtered = state.trades.filter(t => {
      if (q && !t.ticker.toUpperCase().includes(q)) return false;
      if (state.tr.status === "OPEN" && t.isExited) return false;
      if (state.tr.status === "CLOSED" && !t.isExited) return false;
      if (state.tr.tf && t.tf !== state.tr.tf) return false;
      return true;
    }).sort((a, b) => (b.updatedAt || "").localeCompare(a.updatedAt || ""));
    document.getElementById("tr-log-count").textContent = `${filtered.length} trade${filtered.length === 1 ? "" : "s"}`;
    const head = `<thead><tr><th class="left">Ticker</th><th>TF</th><th>Entry</th><th class="right">Entry Price</th><th class="right">Qty</th><th class="right">SL / Tgt</th><th>Exit</th><th class="right">Exit / Live</th><th class="right">Charges</th><th class="right">Gross</th><th class="right">Net P&amp;L</th><th>Status</th><th>Actions</th></tr></thead>`;
    const body = filtered.map(tr => {
      const c = calcTrade(tr);
      const slTxt = c.sl != null || c.tgt != null ? `${c.sl != null ? num(c.sl) : "—"} / ${c.tgt != null ? num(c.tgt) : "—"}` : "—";
      return `<tr class="data-row"><td class="left"><b>${esc(tr.ticker)}</b>${c.slHit ? ` <span class="sig-pill sig-SL" style="font-size:9px;padding:0 4px;">SL HIT</span>` : ""}${tr.notes ? `<div class="tk-sub">${esc(tr.notes)}</div>` : ""}</td><td><b>${esc(tr.tf || "1D")}</b></td><td><span class="sig-pill ${tr.side === "SELL" ? "sig-S" : "sig-B"}">${esc(tr.entrySignal || tr.side)}</span><div class="muted" style="font-size:10px;">${esc(tr.entryDate || "")}</div></td><td class="right mono">${num(c.entry)}</td><td class="right mono">${c.qty}</td><td class="right mono dim">${slTxt}</td><td>${c.isClosed ? `<span class="sig-pill sig-N">${esc(tr.exitSignal || "EXIT")}</span><div class="muted" style="font-size:10px;">${esc(tr.exitDate || "")}</div>` : `<span class="muted">Mark</span>`}</td><td class="right mono">${num(c.refPrice)}</td><td class="right mono dim">${inr(c.charges)}</td><td class="right mono ${clsPnL(c.gross)}">${inr(c.gross, true)}</td><td class="right mono ${clsPnL(c.net)}" style="font-weight:700;">${inr(c.net, true)}<div style="font-size:10px;font-weight:400;">${pct(c.netPct)}</div></td><td><span class="status-pill status-${c.isClosed ? "CLOSED" : "OPEN"}">${c.isClosed ? "CLOSED" : "OPEN"}</span></td><td><button class="btn btn-sm" data-edit-trade="${esc(tr.id)}">Edit</button> <button class="btn btn-sm btn-sell" data-del-trade="${esc(tr.id)}">Del</button></td></tr>`;
    }).join("");
    document.getElementById("tr-log-table").innerHTML = head + `<tbody>${body || `<tr><td colspan="13" class="muted" style="padding:24px;">No trades logged yet.</td></tr>`}</tbody>`;
  }

  // ---------------- PAGE 4: GOLD ACCUMULATION TERMINAL (QATAR · QAR / USD / INR) ----------------
  const TROY_OZ_G = 31.1034768;
  const QAR_PEG = 3.64;
  const GOLD_PURITY = {
    "24k": { label: "24K", full: "24K (999)", factor: 1.0 },
    "22k": { label: "22K", full: "22K (916)", factor: 22 / 24 },
    "21k": { label: "21K", full: "21K (875)", factor: 21 / 24 },
    "18k": { label: "18K", full: "18K (750)", factor: 18 / 24 },
  };
  const DEFAULT_METALS = {
    updated_ist: "2026-12-27 23:30",
    source: "snapshot",
    troy_oz_g: TROY_OZ_G,
    india_duty_pct: 15,
    india_gst_pct: 3,
    usd_qar: { label: "USD / QAR (Peg)", ticker: "QAR=X", price: QAR_PEG, chg_1d: 0, chg_1m: 0, chg_3m: 0, unit: "QAR" },
    usd_inr: { price: 92.88, chg_1d: 0.12, chg_1m: 0.85, chg_3m: 1.65, unit: "₹" },
    gsr: {
      current: 85.8, chg_1d: 0.42, avg_1y: 71.4, min_1y: 43.2, max_1y: 89.6,
      history: [
        ["2026-01-15", 48.5], ["2026-01-29", 43.2], ["2026-02-20", 52.8], ["2026-03-18", 59.4],
        ["2026-04-15", 64.1], ["2026-05-15", 68.7], ["2026-06-15", 72.3], ["2026-07-15", 75.8],
        ["2026-08-18", 78.9], ["2026-09-15", 81.2], ["2026-10-15", 84.5], ["2026-11-15", 87.1],
        ["2026-12-05", 85.1], ["2026-12-27", 85.8],
      ],
    },
    gold: {
      ticker: "GC=F", price_usd: 3638.0, prev_usd: 3655.0, chg_1d: -0.47, chg_1w: -1.15, chg_1m: -4.2,
      chg_3m: -8.6, chg_6m: -14.8, chg_1y: -6.4, high_52w: 5255.0, low_52w: 3510.0, dd_52w: -30.8,
      sma50: 3860.0, sma200: 4180.0, ema50: 3840.0, ema200: 4140.0, rsi14: 37.8, adx14: 26.4,
      atr_pct: 1.55, volatility_30d: 17.6,
      signal: { s: "S", bs: 2, ss: 3, ns: "", ts: "2026-12-26" },
      etf: { ticker: "GOLDBEES.NS", price: 103.5, chg_1d: -0.35, s: "N", bs: 2, ss: 2, rsi14: 40.2 },
      history: [
        ["2026-01-15", 4680], ["2026-01-29", 5255], ["2026-02-20", 4940], ["2026-03-18", 4720],
        ["2026-04-15", 4580], ["2026-05-15", 4420], ["2026-06-15", 4270], ["2026-07-15", 4180],
        ["2026-08-18", 4040], ["2026-09-15", 3960], ["2026-10-15", 3840], ["2026-11-15", 3745],
        ["2026-12-05", 3690], ["2026-12-27", 3638],
      ],
    },
    macro: {
      dxy: { label: "US Dollar Index (DXY)", ticker: "DX-Y.NYB", price: 106.09, chg_1d: 0.14, chg_1m: 1.85, chg_3m: 3.4, unit: "" },
      us10y: { label: "US 10Y Treasury Yield", ticker: "^TNX", price: 5.02, chg_1d: 0.03, chg_1m: 0.28, chg_3m: 0.54, unit: "%" },
      qar: { label: "USD / QAR (Peg)", ticker: "QAR=X", price: QAR_PEG, chg_1d: 0, chg_1m: 0, chg_3m: 0, unit: "QAR" },
      inr: { label: "USD / INR", ticker: "INR=X", price: 92.88, chg_1d: 0.12, chg_1m: 0.85, chg_3m: 1.65, unit: "₹" },
      crude: { label: "WTI Crude Oil", ticker: "CL=F", price: 74.2, chg_1d: 0.45, chg_1m: 2.1, chg_3m: 4.0, unit: "$" },
      spx: { label: "S&P 500", ticker: "^GSPC", price: 7430.93, chg_1d: 0.28, chg_1m: 2.3, chg_3m: 5.8, unit: "" },
      vix: { label: "CBOE VIX (Fear)", ticker: "^VIX", price: 14.82, chg_1d: -1.4, chg_1m: -6.5, chg_3m: -11.2, unit: "" },
      nifty: { label: "NIFTY 50", ticker: "^NSEI", price: 24180.0, chg_1d: 0.22, chg_1m: -1.1, chg_3m: 1.4, unit: "" },
      copper: { label: "COMEX Copper", ticker: "HG=F", price: 4.42, chg_1d: -0.35, chg_1m: -2.4, chg_3m: -4.2, unit: "$/lb" },
    },
    news: {
      gold: [
        { title: "Higher-for-Longer Fed Policy Pressures Non-Yielding Bullion", source: "Macro Briefing", date: "2026-12-27", cat: "Fed & Rates", sentiment: "bearish", summary: "", url: "", is_fallback: true },
        { title: "US Dollar Index Near Multi-Month Highs (~106) Weighs on Spot Gold", source: "Macro Briefing", date: "2026-12-26", cat: "USD & Yields", sentiment: "bearish", summary: "", url: "", is_fallback: true },
        { title: "Emerging-Market Central Banks Continue Sovereign Gold Accumulation", source: "World Gold Council", date: "2026-12-22", cat: "Central Banks", sentiment: "bullish", summary: "", url: "", is_fallback: true },
        { title: "Qatar Charges 0% VAT on Gold Bullion vs India's Landed Tax Markup", source: "GCC Policy", date: "2026-12-20", cat: "Policy / Tax", sentiment: "bullish", summary: "", url: "", is_fallback: true },
      ],
    },
  };

  function getMetalsData() {
    const live = D.metals;
    if (live && live.gold) return live;
    return DEFAULT_METALS;
  }

  function calcGoldRates(priceUsd, usdQar, usdInr, spreadPct, purityKey, mode, customRateQar, indiaDutyPct, indiaGstPct) {
    const pInfo = GOLD_PURITY[purityKey] || GOLD_PURITY["22k"];
    const pf = pInfo.factor;
    const fxQar = usdQar > 0 ? usdQar : QAR_PEG;
    const fxInr = usdInr > 0 ? usdInr : 92.88;
    const qarInr = fxInr / fxQar;
    const spread = Math.max(0, Number(spreadPct) || 0);
    const duty = Math.max(0, Number(indiaDutyPct) || 0);
    const gst = Math.max(0, Number(indiaGstPct) || 0);

    const spot24Usd = priceUsd > 0 ? priceUsd / TROY_OZ_G : 0;
    const rawUsd = spot24Usd * pf;
    const rawQar = rawUsd * fxQar;
    const rawInr = rawUsd * fxInr;
    const qatarRetailQar = rawQar * (1 + spread / 100);
    const customQar = Number(customRateQar) || 0;

    const effQar = mode === "spot" ? rawQar : (mode === "custom" && customQar > 0 ? customQar : qatarRetailQar);
    const effUsd = effQar / fxQar;
    const effInr = effQar * qarInr;

    const indiaLandedInr = rawInr * (1 + duty / 100) * (1 + gst / 100);
    const indiaLandedQar = indiaLandedInr / qarInr;
    const savingsInr = indiaLandedInr - effInr;
    const savingsPct = indiaLandedInr > 0 ? (savingsInr / indiaLandedInr) * 100 : 0;

    const purityRatesQar = {};
    for (const [k, info] of Object.entries(GOLD_PURITY)) {
      const kRaw = spot24Usd * info.factor * fxQar;
      purityRatesQar[k] = mode === "spot" ? kRaw : (mode === "custom" && customQar > 0 ? customQar * (info.factor / pf) : kRaw * (1 + spread / 100));
    }
    return {
      effQar, effUsd, effInr,
      rawQar, rawUsd, rawInr,
      qatarRetailQar,
      indiaLandedInr, indiaLandedQar,
      savingsInr, savingsPct,
      qarInr, fxQar, fxInr,
      purityKey: pInfo.label.toLowerCase(), purityLabel: pInfo.label, purityFull: pInfo.full, purityFactor: pf,
      purityRatesQar,
      spreadPct: spread,
      indiaMarkupPct: ((1 + duty / 100) * (1 + gst / 100) - 1) * 100,
    };
  }

  function computeAccumulationScore(_metal, m, gsr, macro) {
    const factors = [];
    const dd = m.dd_52w ?? 0;
    const ddScore = dd <= -35 ? 92 : dd <= -20 ? 80 : dd <= -10 ? 66 : dd <= -4 ? 50 : 28;
    factors.push({ name: "52W Drawdown", reading: `${dd.toFixed(1)}% vs High`, score: ddScore, weight: 0.22, note: dd <= -15 ? "Deep discount" : (dd <= -5 ? "Pullback zone" : "Near highs") });

    const rsi = m.rsi14 ?? 50;
    const rsiScore = rsi <= 30 ? 95 : rsi <= 40 ? 80 : rsi <= 50 ? 62 : rsi <= 65 ? 45 : 22;
    factors.push({ name: "RSI (14)", reading: `${rsi.toFixed(1)}`, score: rsiScore, weight: 0.16, note: rsi <= 35 ? "Oversold" : (rsi >= 65 ? "Overbought" : "Neutral") });

    const sma200 = m.sma200, sma50 = m.sma50, px = m.price_usd || 0;
    let trScore = 50, trRead = "N/A", trNote = "Waiting for MAs";
    if (sma200 && sma50) {
      const dist200 = ((px / sma200) - 1) * 100;
      if (px >= sma50 && sma50 >= sma200) { trScore = 68; trRead = "Above 50 & 200 SMA"; trNote = "Uptrend"; }
      else if (px < sma200 && dist200 < -15) { trScore = 58; trRead = `${dist200.toFixed(1)}% vs 200D`; trNote = "Stretched — stagger"; }
      else if (px < sma200) { trScore = 44; trRead = `${dist200.toFixed(1)}% vs 200D`; trNote = "Corrective"; }
      else { trScore = 60; trRead = "Above 200 SMA"; trNote = "Constructive"; }
    }
    factors.push({ name: "Trend (50/200)", reading: trRead, score: trScore, weight: 0.14, note: trNote });

    const g = gsr.current ?? 70;
    const gsrScore = g <= 55 ? 88 : g <= 65 ? 72 : g <= 80 ? 54 : 38;
    const gsrNote = g <= 60 ? "Gold cheap" : (g >= 80 ? "High ratio" : "Balanced");
    factors.push({ name: "Gold : Silver", reading: `${g.toFixed(1)}×`, score: gsrScore, weight: 0.18, note: gsrNote });

    const dxy = (macro.dxy && macro.dxy.price) || 100;
    const dxyChg = (macro.dxy && macro.dxy.chg_1m) ?? 0;
    const dxyScore = (dxy >= 106 ? 30 : dxy >= 102 ? 46 : dxy <= 98 ? 78 : 62) + (dxyChg < -1 ? 10 : dxyChg > 1.5 ? -8 : 0);
    factors.push({ name: "DXY (USD)", reading: `${dxy.toFixed(2)} (${pct(dxyChg, 1)})`, score: Math.max(10, Math.min(95, dxyScore)), weight: 0.10, note: dxy >= 104 ? "Headwind" : "Tailwind" });

    const y10 = (macro.us10y && macro.us10y.price) || 4.0;
    const y10Chg = (macro.us10y && macro.us10y.chg_1m) ?? 0;
    const yScore = (y10 >= 4.8 ? 28 : y10 >= 4.2 ? 46 : y10 <= 3.5 ? 80 : 62) + (y10Chg < -0.2 ? 12 : y10Chg > 0.2 ? -8 : 0);
    factors.push({ name: "US 10Y Yield", reading: `${y10.toFixed(2)}% (${y10Chg >= 0 ? "+" : ""}${y10Chg.toFixed(2)})`, score: Math.max(10, Math.min(95, yScore)), weight: 0.10, note: y10 >= 4.5 ? "High opp. cost" : "Supportive" });

    const vix = (macro.vix && macro.vix.price) || 16;
    const vScore = vix >= 25 ? 82 : vix >= 18 ? 64 : 46;
    factors.push({ name: "VIX Haven", reading: `${vix.toFixed(2)}`, score: vScore, weight: 0.10, note: vix >= 22 ? "Fear bid" : "Calm (SIP)" });

    const total = Math.round(factors.reduce((a, f) => a + f.score * f.weight, 0));
    let verdict, cls, tranchePct, summary;
    if (total >= 72) {
      verdict = "STRONG ACCUMULATE"; cls = "strong-buy"; tranchePct = 25;
      summary = `Favorable value + sentiment setup (${total}/100). Consider ~25% of remaining budget while keeping cash for dips.`;
    } else if (total >= 58) {
      verdict = "ACCUMULATE"; cls = "buy"; tranchePct = 15;
      summary = `Constructive zone (${total}/100). Stagger ~15% tranche or run stepped SIP.`;
    } else if (total >= 45) {
      verdict = "NEUTRAL · SIP"; cls = "neutral"; tranchePct = 8;
      summary = `Mixed signals (${total}/100). Stick to regular SIP (~8% tranche).`;
    } else {
      verdict = "WAIT"; cls = "wait"; tranchePct = 4;
      summary = `Weak risk-reward (${total}/100). Keep buys minimal until RSI < 40 or yields/USD ease.`;
    }
    return { total, verdict, cls, tranchePct, summary, factors };
  }

  function buildMetalPriceSvg(hist, sma50, sma200, colorHex, label) {
    if (!hist || hist.length < 2) return `<div class="muted" style="padding:18px;text-align:center;">Insufficient history</div>`;
    const w = 640, h = 145, padL = 48, padR = 12, padT = 10, padB = 20;
    const vals = hist.map(p => p[1]);
    const refs = [sma50, sma200].filter(v => v != null && !isNaN(v));
    let minV = Math.min(...vals, ...refs) * 0.985;
    let maxV = Math.max(...vals, ...refs) * 1.015;
    if (maxV <= minV) { maxV += 1; minV -= 1; }
    const x = i => padL + (i / Math.max(1, hist.length - 1)) * (w - padL - padR);
    const y = v => padT + (1 - (v - minV) / (maxV - minV)) * (h - padT - padB);
    const linePts = hist.map((p, i) => `${x(i).toFixed(1)},${y(p[1]).toFixed(1)}`).join(" ");
    const areaPts = `${x(0).toFixed(1)},${(h - padB).toFixed(1)} ${linePts} ${x(hist.length - 1).toFixed(1)},${(h - padB).toFixed(1)}`;
    const yTicks = [0, 0.5, 1].map(t => {
      const v = minV + t * (maxV - minV), yy = y(v).toFixed(1);
      return `<line x1="${padL}" y1="${yy}" x2="${w - padR}" y2="${yy}" stroke="rgba(148,163,184,.12)"/><text x="${padL - 5}" y="${Number(yy) + 3}" fill="#64748b" font-size="9.5" text-anchor="end" font-family="ui-monospace,monospace">${v >= 100 ? Math.round(v) : v.toFixed(1)}</text>`;
    }).join("");
    const refLine = (v, col, lbl) => (v != null && v >= minV && v <= maxV)
      ? `<line x1="${padL}" y1="${y(v).toFixed(1)}" x2="${w - padR}" y2="${y(v).toFixed(1)}" stroke="${col}" stroke-width="1.2" stroke-dasharray="5 4"/><text x="${w - padR - 2}" y="${(y(v) - 3).toFixed(1)}" fill="${col}" font-size="9" text-anchor="end">${lbl}</text>`
      : "";
    const last = hist[hist.length - 1];
    return `<svg viewBox="0 0 ${w} ${h}" preserveAspectRatio="xMidYMid meet">
      ${yTicks}
      ${refLine(sma200, "#a855f7", "SMA200: " + (sma200 >= 100 ? Math.round(sma200) : sma200?.toFixed(2)))}
      ${refLine(sma50, "#38bdf8", "SMA50: " + (sma50 >= 100 ? Math.round(sma50) : sma50?.toFixed(2)))}
      <polygon points="${areaPts}" fill="${colorHex}22"/>
      <polyline points="${linePts}" fill="none" stroke="${colorHex}" stroke-width="2.2"/>
      <circle cx="${x(hist.length - 1).toFixed(1)}" cy="${y(last[1]).toFixed(1)}" r="3.5" fill="${colorHex}" stroke="#fff" stroke-width="1.2"/>
      <text x="${padL}" y="${h - 5}" fill="#64748b" font-size="9">${esc(hist[0][0])}</text>
      <text x="${w / 2}" y="${h - 5}" fill="#64748b" font-size="9" text-anchor="middle">${esc(label)}</text>
      <text x="${w - padR}" y="${h - 5}" fill="#64748b" font-size="9" text-anchor="end">${esc(last[0])}</text>
    </svg>`;
  }

  function buildGsrSvg(gsr) {
    const hist = (gsr && gsr.history) || [];
    if (hist.length < 2) return `<div class="muted" style="padding:18px;text-align:center;">Insufficient GSR history</div>`;
    const w = 640, h = 145, padL = 40, padR = 12, padT = 10, padB = 20;
    const vals = hist.map(p => p[1]);
    let minV = Math.min(...vals, 52) - 2, maxV = Math.max(...vals, 85) + 2;
    const x = i => padL + (i / Math.max(1, hist.length - 1)) * (w - padL - padR);
    const y = v => padT + (1 - (v - minV) / (maxV - minV)) * (h - padT - padB);
    const linePts = hist.map((p, i) => `${x(i).toFixed(1)},${y(p[1]).toFixed(1)}`).join(" ");
    const zoneTop = Math.max(padT, y(80)), zoneBot = Math.min(h - padB, y(60));
    const last = hist[hist.length - 1];
    return `<svg viewBox="0 0 ${w} ${h}" preserveAspectRatio="xMidYMid meet">
      <rect x="${padL}" y="${padT}" width="${w - padL - padR}" height="${Math.max(0, zoneTop - padT).toFixed(1)}" fill="rgba(16,185,129,0.08)"/>
      <rect x="${padL}" y="${zoneBot.toFixed(1)}" width="${w - padL - padR}" height="${Math.max(0, h - padB - zoneBot).toFixed(1)}" fill="rgba(245,158,11,0.08)"/>
      <line x1="${padL}" y1="${y(80).toFixed(1)}" x2="${w - padR}" y2="${y(80).toFixed(1)}" stroke="#10b981" stroke-dasharray="4 4" stroke-width="1"/>
      <text x="${w - padR - 3}" y="${(y(80) - 3).toFixed(1)}" fill="#10b981" font-size="9" text-anchor="end">80× High</text>
      <line x1="${padL}" y1="${y(60).toFixed(1)}" x2="${w - padR}" y2="${y(60).toFixed(1)}" stroke="#f59e0b" stroke-dasharray="4 4" stroke-width="1"/>
      <text x="${w - padR - 3}" y="${(y(60) + 10).toFixed(1)}" fill="#fbbf24" font-size="9" text-anchor="end">60× Gold Cheap</text>
      <text x="${padL - 5}" y="${y(maxV - 2).toFixed(1)}" fill="#64748b" font-size="9.5" text-anchor="end" font-family="ui-monospace,monospace">${Math.round(maxV)}</text>
      <text x="${padL - 5}" y="${y(70).toFixed(1)}" fill="#64748b" font-size="9.5" text-anchor="end" font-family="ui-monospace,monospace">70</text>
      <text x="${padL - 5}" y="${y(minV + 2).toFixed(1)}" fill="#64748b" font-size="9.5" text-anchor="end" font-family="ui-monospace,monospace">${Math.round(minV)}</text>
      <polyline points="${linePts}" fill="none" stroke="#38bdf8" stroke-width="2.2"/>
      <circle cx="${x(hist.length - 1).toFixed(1)}" cy="${y(last[1]).toFixed(1)}" r="3.5" fill="#38bdf8" stroke="#fff" stroke-width="1.2"/>
      <text x="${padL}" y="${h - 5}" fill="#64748b" font-size="9">${esc(hist[0][0])}</text>
      <text x="${w / 2}" y="${h - 5}" fill="#64748b" font-size="9" text-anchor="middle">Gold / Silver Ratio (1Y)</text>
      <text x="${w - padR}" y="${h - 5}" fill="#64748b" font-size="9" text-anchor="end">${esc(last[0])}</text>
    </svg>`;
  }

  function renderMetalPage() {
    renderHealthHeader();
    const root = document.getElementById("metal-root-gold");
    if (!root) return;
    const cfg = state.metalsCfg.gold;
    const presets = [100, 250, 500, 1000, 2000];

    if (!state.metalsMounted.gold) {
      root.innerHTML = `
        <div id="m-hero-gold"></div>
        <div class="kpi-grid" id="m-kpis-gold"></div>

        <div class="metal-split">
          <div class="panel">
            <h3>Planner · Qatar <span class="muted" style="font-weight:400;">localStorage · 0% VAT · <span id="m-planner-purity">22K</span></span></h3>
            <div class="trade-form-grid" style="grid-template-columns:repeat(2,minmax(0,1fr));gap:7px;align-items:start;">
              <div class="field">
                <label>Target (g)</label>
                <input type="number" min="1" step="10" class="mono" data-m-in="gold|targetG" value="${esc(cfg.targetG)}">
                <div class="preset-row">${presets.map(g => `<button type="button" class="tile" data-m-preset="gold|${g}">${g >= 1000 ? (g/1000)+"kg" : g+"g"}</button>`).join("")}</div>
              </div>
              <div class="field">
                <label>Held (g)</label>
                <input type="number" min="0" step="1" class="mono" data-m-in="gold|currentG" value="${esc(cfg.currentG)}">
              </div>
              <div class="field">
                <label>Avg Buy (QAR/g)</label>
                <input type="number" min="0" step="0.5" class="mono" placeholder="Optional" data-m-in="gold|avgBuyQar" value="${esc(cfg.avgBuyQar)}">
              </div>
              <div class="field">
                <label>Monthly SIP (QAR)</label>
                <input type="number" min="100" step="250" class="mono" data-m-in="gold|sipQar" value="${esc(cfg.sipQar)}">
              </div>
            </div>
            <details class="gold-fold">
              <summary><span>Basis, Purity &amp; India Ref</span><span class="mono" id="m-basis-lbl"></span></summary>
              <div class="gold-fold-body">
                <div class="trade-form-grid" style="grid-template-columns:repeat(2,minmax(0,1fr));gap:7px;">
                  <div class="field">
                    <label>Price Basis</label>
                    <select data-m-in="gold|priceMode">
                      <option value="qatar" ${cfg.priceMode === "qatar" ? "selected" : ""}>Qatar Retail (Spot+Spread)</option>
                      <option value="spot" ${cfg.priceMode === "spot" ? "selected" : ""}>Raw Spot (0% spread)</option>
                      <option value="custom" ${cfg.priceMode === "custom" ? "selected" : ""}>Custom Dealer (QAR/g)</option>
                    </select>
                  </div>
                  <div class="field">
                    <label>Purity (Doha Souq)</label>
                    <select data-m-in="gold|purity">
                      <option value="22k" ${cfg.purity === "22k" ? "selected" : ""}>22K (916 — India Carry)</option>
                      <option value="24k" ${cfg.purity === "24k" ? "selected" : ""}>24K (999 Bullion)</option>
                      <option value="21k" ${cfg.purity === "21k" ? "selected" : ""}>21K (875 Gulf Std)</option>
                      <option value="18k" ${cfg.purity === "18k" ? "selected" : ""}>18K (750)</option>
                    </select>
                  </div>
                  <div class="field">
                    <label>Spread / Making (%)</label>
                    <input type="number" min="0" max="35" step="0.25" class="mono" data-m-in="gold|spreadPct" value="${esc(cfg.spreadPct)}">
                  </div>
                  <div class="field">
                    <label>Custom Rate (QAR/g)</label>
                    <input type="number" min="0" step="0.5" class="mono" placeholder="If Custom" data-m-in="gold|customRateQar" value="${esc(cfg.customRateQar)}">
                  </div>
                  <div class="field">
                    <label>India Duty Ref (%)</label>
                    <input type="number" min="0" max="50" step="0.5" class="mono" data-m-in="gold|indiaDutyPct" value="${esc(cfg.indiaDutyPct)}">
                  </div>
                  <div class="field">
                    <label>India GST Ref (%)</label>
                    <input type="number" min="0" max="28" step="0.5" class="mono" data-m-in="gold|indiaGstPct" value="${esc(cfg.indiaGstPct)}">
                  </div>
                </div>
              </div>
            </details>
          </div>
          <div class="panel" id="m-answer-gold"></div>
        </div>

        <div id="m-dynamic-gold"></div>`;
      state.metalsMounted.gold = true;
    }
    updateMetalDynamic("gold");
  }

  function updateMetalDynamic() {
    const accent = "#fbbf24";
    const data = getMetalsData();
    const m = data.gold || {};
    const gsr = data.gsr || {};
    const macro = data.macro || {};
    const fxQarRaw = (data.usd_qar && data.usd_qar.price) || (macro.qar && macro.qar.price) || QAR_PEG;
    const fxInrRaw = (data.usd_inr && data.usd_inr.price) || (macro.inr && macro.inr.price) || 92.88;
    const cfg = state.metalsCfg.gold;

    const r = calcGoldRates(
      m.price_usd || 0, fxQarRaw, fxInrRaw,
      cfg.spreadPct, cfg.purity, cfg.priceMode, cfg.customRateQar,
      cfg.indiaDutyPct, cfg.indiaGstPct
    );
    const effQar = r.effQar, effUsd = r.effUsd, effInr = r.effInr;
    const targetG = Math.max(0, Number(cfg.targetG) || 0);
    const currentG = Math.max(0, Number(cfg.currentG) || 0);
    const remG = Math.max(0, targetG - currentG);
    const progPct = targetG > 0 ? Math.min(100, (currentG / targetG) * 100) : 0;
    const avgBuyQar = Number(cfg.avgBuyQar) > 0 ? Number(cfg.avgBuyQar) : 0;
    const sipQar = Math.max(0, Number(cfg.sipQar) || 0);

    const curValQar = currentG * effQar;
    const curValUsd = currentG * effUsd;
    const curValInr = currentG * effInr;
    const remCostQar = remG * effQar;
    const remCostUsd = remG * effUsd;
    const remCostInr = remG * effInr;
    const unrlQar = (currentG > 0 && avgBuyQar > 0) ? (curValQar - currentG * avgBuyQar) : null;
    const unrlUsd = unrlQar != null ? unrlQar / r.fxQar : null;
    const unrlInr = unrlQar != null ? unrlQar * r.qarInr : null;

    const acc = computeAccumulationScore("gold", m, gsr, macro);
    const recTrancheG = remG > 0 ? Math.max(1, Math.round(remG * (acc.tranchePct / 100))) : 0;
    const recTrancheQar = recTrancheG * effQar;
    const recTrancheUsd = recTrancheG * effUsd;
    const recTrancheInr = recTrancheG * effInr;
    const sipGramsMo = effQar > 0 ? sipQar / effQar : 0;
    const sipUsdMo = sipQar / r.fxQar;
    const sipInrMo = sipQar * r.qarInr;
    const sipMonths = (remG > 0 && sipGramsMo > 0) ? Math.ceil(remG / sipGramsMo) : 0;
    const newBlendedAvgQar = (currentG > 0 && avgBuyQar > 0 && recTrancheG > 0)
      ? ((currentG * avgBuyQar + recTrancheG * effQar) / (currentG + recTrancheG))
      : effQar;

    const isLive = data.source === "live";
    const srcBadge = `<span class="metal-src-pill ${isLive ? "live" : "snap"}">${isLive ? "● LIVE" : "SNAPSHOT"}</span>`;
    const priceModeLbl = cfg.priceMode === "spot"
      ? "Spot"
      : (cfg.priceMode === "custom" && Number(cfg.customRateQar) > 0 ? "Custom" : `Spot+${r.spreadPct}%`);
    const basisEl = document.getElementById("m-basis-lbl");
    if (basisEl) basisEl.textContent = `${priceModeLbl} · ${r.purityLabel}`;
    const planPurEl = document.getElementById("m-planner-purity");
    if (planPurEl) planPurEl.textContent = r.purityLabel;
    const sig = m.signal || {};
    const etf = m.etf || {};

    // 1. Compact Header Strip
    document.getElementById("m-hero-gold").innerHTML = `
      <div class="metal-hero">
        <h2><span class="metal-dot gold" style="width:9px;height:9px;"></span>Gold · Qatar · ${esc(r.purityLabel)} ${srcBadge} <span class="mono dim" style="font-size:11.5px;font-weight:500;">${qar(effQar, false, 2)}/g · ${usd(effUsd, 2)}/g · ${inr(effInr, false, 0)}/g (${esc(priceModeLbl)}) · Spot 24K ${usd(m.price_usd, 2)}/oz (${pct(m.chg_1d)}) · ${esc(data.updated_ist || "—")} IST</span></h2>
        <div class="verdict-box">
          <span class="verdict-pill ${acc.cls}" title="${esc(acc.summary)}">${esc(acc.verdict)} · ${acc.total}/100</span>
        </div>
      </div>`;

    // 2. Compact 6-KPI Strip (Qatar rate, Spot, India comparison, 52W, RSI/Signal, Goal+FX)
    const gsrVal = gsr.current ?? 0;
    const saveCls = r.savingsPct >= 0 ? "pos" : "neg";
    const saveWord = r.savingsPct >= 0 ? "Save" : "Markup";
    document.getElementById("m-kpis-gold").innerHTML = `
      <div class="kpi"><div class="kpi-label">Qatar ${esc(r.purityLabel)} (${esc(priceModeLbl)})</div><div class="kpi-val" style="color:${accent};">${qar(effQar, false, 2)}<span class="muted" style="font-size:11px;font-weight:500;">/g</span></div><div class="kpi-sub">${usd(effUsd, 2)}/g · ${inr(effInr, false, 0)}/g · <span style="white-space:nowrap;">10g ${qar(effQar * 10, false, 0)}</span></div></div>
      <div class="kpi"><div class="kpi-label">Spot (GC=F · 24K Ref)</div><div class="kpi-val">${usd(m.price_usd, 2)}</div><div class="kpi-sub"><span style="white-space:nowrap;">1D <span class="${clsPnL(m.chg_1d)}">${pct(m.chg_1d)}</span></span> · <span style="white-space:nowrap;">1M <span class="${clsPnL(m.chg_1m)}">${pct(m.chg_1m)}</span></span> · <span style="white-space:nowrap;">1Y <span class="${clsPnL(m.chg_1y)}">${pct(m.chg_1y, 1)}</span></span></div></div>
      <div class="kpi"><div class="kpi-label">vs India Landed (${esc(r.purityLabel)})</div><div class="kpi-val ${saveCls}">${saveWord} ${Math.abs(r.savingsPct).toFixed(1)}%</div><div class="kpi-sub">IN ${inr(r.indiaLandedInr, false, 0)}/g · <span style="white-space:nowrap;">Δ ${inr(r.savingsInr, true, 0)}/g</span> · <span style="white-space:nowrap;">0% QA VAT</span></div></div>
      <div class="kpi"><div class="kpi-label">vs 52W High</div><div class="kpi-val ${clsPnL(m.dd_52w)}">${pct(m.dd_52w, 1)}</div><div class="kpi-sub">${usd(m.low_52w, 0)} – ${usd(m.high_52w, 0)} / oz</div></div>
      <div class="kpi"><div class="kpi-label">RSI(14) &amp; Signal</div><div class="kpi-val">${m.rsi14 != null ? m.rsi14.toFixed(1) : "—"} <span class="sig-pill ${sigClass(sig.s)}" style="vertical-align:middle;">${esc(sigText(sig.s))}</span></div><div class="kpi-sub">${esc(etf.ticker || "GOLDBEES")}: ${inr(etf.price, false, 2)} (${esc(sigText(etf.s))})</div></div>
      <div class="kpi"><div class="kpi-label">Goal (${currentG.toLocaleString("en-US")}/${targetG.toLocaleString("en-US")}g)</div><div class="kpi-val" style="color:${accent};">${progPct.toFixed(1)}%</div><div class="metal-prog-track"><div class="metal-prog-fill gold" style="width:${progPct.toFixed(1)}%;"></div></div><div class="kpi-sub" style="margin-top:3px;">1$=${num(r.fxQar, 2)} QAR · 1 QAR=₹${num(r.qarInr, 2)}</div></div>`;

    // 3. Action Snapshot (QAR primary + USD & INR sub-lines)
    const pr = r.purityRatesQar;
    const purityOrder = [["22k", "22K"], ["24k", "24K"], ["21k", "21K"], ["18k", "18K"]];
    document.getElementById("m-answer-gold").innerHTML = `
      <h3>Snapshot · ${esc(r.purityFull)} <span class="muted" style="font-weight:400;">${remG.toLocaleString("en-US")} g left · 0% QA VAT vs ~${r.indiaMarkupPct.toFixed(1)}% IN tax</span></h3>
      <div class="metal-ans-grid">
        <div class="metal-ans-card">
          <div class="l">Holding Value (${esc(r.purityLabel)})</div>
          <div class="v">${qar(curValQar, false, 0)}</div>
          <div class="s tri-ccy">${usd(curValUsd, 0)} · ${inr(curValInr, false, 0)}</div>
          <div class="s">${unrlQar != null ? `P&amp;L <b class="${clsPnL(unrlQar)}">${qar(unrlQar, true, 0)}</b> <span class="dim">(${usd(unrlUsd, 0, true)} · ${inr(unrlInr, true, 0)})</span>` : (currentG === 0 ? "0 g held" : "Set avg buy (QAR/g)")}</div>
        </div>
        <div class="metal-ans-card">
          <div class="l">Cost Remaining (${esc(r.purityLabel)})</div>
          <div class="v" style="color:${accent};">${qar(remCostQar, false, 0)}</div>
          <div class="s tri-ccy">${usd(remCostUsd, 0)} · ${inr(remCostInr, false, 0)}</div>
          <div class="s">${remG.toLocaleString("en-US")} g @ ${qar(effQar, false, 2)}/g</div>
        </div>
        <div class="metal-ans-card">
          <div class="l">Tranche (${acc.tranchePct}%)</div>
          <div class="v pos">${qar(recTrancheQar, false, 0)}</div>
          <div class="s tri-ccy">${usd(recTrancheUsd, 0)} · ${inr(recTrancheInr, false, 0)}</div>
          <div class="s">${recTrancheG.toLocaleString("en-US")} g · Avg ${qar(newBlendedAvgQar, false, 1)}/g</div>
        </div>
        <div class="metal-ans-card">
          <div class="l">SIP (${qar(sipQar, false, 0)}/mo)</div>
          <div class="v">${num(sipGramsMo, 2)} g/mo</div>
          <div class="s tri-ccy">${usd(sipUsdMo, 0)}/mo · ${inr(sipInrMo, false, 0)}/mo</div>
          <div class="s">${remG > 0 && sipMonths > 0 ? `~${sipMonths} mo (${(sipMonths/12).toFixed(1)}y)` : (remG === 0 ? "Goal hit" : "—")}</div>
        </div>
        <div class="metal-ans-card">
          <div class="l">Dip Ladder (${esc(r.purityLabel)} QAR/g)</div>
          <div class="v" style="font-size:12px;">${num(effQar, 1)} / ${num(effQar*0.95, 1)} / ${num(effQar*0.9, 1)}</div>
          <div class="s tri-ccy">24K $/oz: ${num(m.price_usd, 0)} / ${num((m.price_usd||0)*0.95, 0)} / ${num((m.price_usd||0)*0.9, 0)}</div>
          <div class="s">40% Now · 30% −5% · 30% −10%</div>
        </div>
        <div class="metal-ans-card">
          <div class="l">Doha Purity (QAR/g)</div>
          <div class="purity-row mono">
            ${purityOrder.map(([k, lbl]) => `<span class="${r.purityKey === k ? "active-purity" : ""}"><b>${lbl}</b> ${num(pr[k], 1)}</span>`).join("")}
          </div>
          <div class="s">Vol ${m.volatility_30d != null ? m.volatility_30d.toFixed(1) + "%" : "—"} · ATR ${m.atr_pct != null ? m.atr_pct.toFixed(2) + "%" : "—"} · ADX ${m.adx14 ?? "—"} · 3M <b class="${clsPnL(m.chg_3m)}">${pct(m.chg_3m, 1)}</b></div>
        </div>
      </div>`;

    const scenG = remG > 0 ? remG : targetG || 1000;
    const scenCostQar = scenG * effQar;
    const highUpsidePct = (m.high_52w && m.price_usd > 0) ? ((m.high_52w / m.price_usd) - 1) * 100 : 30;
    const scenarios = [
      { lbl: "Bear (−15%)", chg: -15 },
      { lbl: "Flat (0%)", chg: 0 },
      { lbl: "Base (+20%)", chg: 20 },
      { lbl: "Bull (+40%)", chg: 40 },
      { lbl: `52W High (${pct(highUpsidePct, 0)})`, chg: highUpsidePct },
    ];
    const lotSizes = [
      { g: 1, lbl: "1g" },
      { g: 8, lbl: "8g Sov." },
      { g: 10, lbl: "10g" },
      { g: 11.664, lbl: "1 Tola" },
      { g: 100, lbl: "100g" },
      { g: 1000, lbl: "1kg" },
    ];

    const driverRow = (key, corr, inv) => {
      const d = macro[key];
      if (!d) return "";
      const c1m = d.chg_1m ?? 0;
      let imp = "neutral", impLbl = key === "qar" ? "PEG" : "FLAT";
      if (key !== "qar" && Math.abs(c1m) >= 0.4) {
        const upIsGood = !inv;
        imp = (c1m > 0 ? upIsGood : !upIsGood) ? "tailwind" : "headwind";
        impLbl = imp === "tailwind" ? "BULL" : "BEAR";
      }
      const hl = (key === "dxy" || key === "us10y" || key === "qar") ? "highlight" : "";
      const valStr = d.price != null
        ? (d.unit === "QAR" ? "QAR " + num(d.price, 3)
          : d.unit === "₹" ? "₹" + num(d.price, 2)
          : d.unit === "$" ? "$" + num(d.price, 2)
          : d.unit === "%" ? num(d.price, 2) + "%"
          : d.unit === "$/lb" ? "$" + num(d.price, 2)
          : num(d.price, 2))
        : "—";
      const subHtml = key === "qar"
        ? `<span>Official QCB peg</span><span>${esc(corr)}</span>`
        : `<span>1D <b class="${clsPnL(d.chg_1d)}">${pct(d.chg_1d, 2)}</b> · 1M <b class="${clsPnL(d.chg_1m)}">${pct(d.chg_1m, 1)}</b></span><span>${esc(corr)}</span>`;
      return `<div class="macro-card ${hl}">
        <div class="macro-head"><span>${esc(d.label)}</span><span class="imp-badge ${imp}">${impLbl}</span></div>
        <div class="macro-val">${valStr}</div>
        <div class="macro-sub">${subHtml}</div>
      </div>`;
    };
    const macroCardsHtml = [
      driverRow("qar", "USD Peg", false),
      driverRow("inr", "QAR/INR ₹" + num(r.qarInr, 2), false),
      driverRow("dxy", "Inverse", true),
      driverRow("us10y", "Inverse", true),
      driverRow("crude", "Inflation", false),
      driverRow("vix", "Haven", false),
      driverRow("spx", "Alt risk", true),
      driverRow("nifty", "Alt eq.", true),
    ].join("");

    const gsrPinPct = Math.max(2, Math.min(98, ((gsrVal - 40) / (100 - 40)) * 100));

    const factorsHtml = acc.factors.map(f => {
      const col = f.score >= 68 ? "var(--buy)" : f.score >= 48 ? "var(--warn)" : "var(--sell)";
      return `<div class="factor-row">
        <div><b>${esc(f.name)}</b> <span class="muted" style="font-size:9.5px;">${Math.round(f.weight*100)}%</span></div>
        <div><div class="factor-bar-bg"><div class="factor-bar-fill" style="width:${f.score}%;background:${col};"></div></div></div>
        <div class="mono dim" style="text-align:right;font-size:10px;" title="${esc(f.note)}">${esc(f.reading)}</div>
        <div class="mono" style="text-align:right;font-weight:800;color:${col};">${f.score}</div>
      </div>`;
    }).join("");

    const allNews = (data.news && data.news.gold) || [];
    const newsIsFallback = Boolean((data.news_is_fallback && data.news_is_fallback.gold) || allNews.some(n => n.is_fallback));
    const newsCats = ["All", ...new Set(allNews.map(n => n.cat).filter(Boolean))];
    const activeCat = state.metalsNewsCat.gold || "All";
    const filtNews = activeCat === "All" ? allNews : allNews.filter(n => n.cat === activeCat);
    const newsTilesHtml = newsCats.map(c => `<button type="button" class="tile ${activeCat === c ? "active" : ""}" data-m-newscat="gold|${esc(c)}">${esc(c)}</button>`).join("");
    const newsRowsHtml = filtNews.map(n => {
      const href = safeUrl(n.url);
      const titleHtml = href ? `<a href="${esc(href)}" target="_blank" rel="noopener noreferrer" style="color:var(--text);font-weight:600;">${esc(n.title)} ↗</a>` : `<span>${esc(n.title)}</span>`;
      return `<div class="gold-news-row">
        <div class="gold-news-main">
          <span class="imp-badge ${esc(n.sentiment || "neutral")}">${esc((n.sentiment || "neutral").toUpperCase())}</span>
          ${titleHtml}
        </div>
        <div class="gold-news-meta">${esc(n.source || "News")} · <span class="mono">${esc(n.date || "")}</span></div>
      </div>`;
    }).join("");

    document.getElementById("m-dynamic-gold").innerHTML = `
      <div class="guide-grid">
        <div class="panel">
          <h3>1Y Spot (GC=F · 24K USD/oz) <span class="muted" style="font-weight:400;">6M <b class="${clsPnL(m.chg_6m)}">${pct(m.chg_6m, 1)}</b> · SMA50/200</span></h3>
          <div class="chart-box" style="margin:0;">${buildMetalPriceSvg(m.history, m.sma50, m.sma200, accent, "Gold GC=F (24K ref)")}</div>
        </div>
        <div class="panel">
          <h3>Gold : Silver Ratio <span class="mono" style="color:${gsrVal >= 80 ? "var(--buy)" : gsrVal <= 60 ? "#fbbf24" : "var(--text-dim)"};">${gsrVal > 0 ? gsrVal.toFixed(2) + "×" : "—"}</span> <span class="muted" style="font-weight:400;font-size:10px;">1Y avg ${gsr.avg_1y != null ? gsr.avg_1y.toFixed(1) + "×" : "—"}</span></h3>
          <div class="chart-box" style="margin:0;">${buildGsrSvg(gsr)}</div>
          <div class="gsr-zone-bar">
            <div class="gsr-z-gold" title="Gold cheap (<60×)"></div>
            <div class="gsr-z-mid" title="Balanced (60–80×)"></div>
            <div class="gsr-z-high" title="High ratio (>80×)"></div>
            <div class="gsr-pin" style="left:${gsrPinPct.toFixed(1)}%;"></div>
          </div>
          <div style="display:flex;justify-content:space-between;font-size:9.5px;" class="muted">
            <span style="color:#fbbf24;">&lt;60× Gold Cheap</span><span>60–80× Balanced</span><span class="pos">&gt;80× High</span>
          </div>
        </div>
      </div>

      <div class="guide-grid">
        <div class="panel">
          <h3>Verdict Breakdown <span class="mono">${acc.total}/100</span></h3>
          ${factorsHtml}
        </div>
        <div class="panel">
          <h3>Scenarios (${scenG.toLocaleString("en-US")} g · ${esc(r.purityLabel)} @ ${qar(effQar, false, 1)}/g)</h3>
          <div class="table-wrap" style="border:none;">
            <table class="ind-grid-table">
              <thead><tr><th class="left">Case</th><th class="right">QAR/g</th><th class="right">Value (QAR)</th><th class="right">USD</th><th class="right">INR</th><th class="right">P&amp;L (QAR)</th></tr></thead>
              <tbody>
                ${scenarios.map(sc => {
                  const pQar = effQar * (1 + sc.chg / 100);
                  const vQar = scenG * pQar;
                  const vUsd = vQar / r.fxQar;
                  const vInr = vQar * r.qarInr;
                  const glQar = vQar - scenCostQar;
                  return `<tr><td class="left"><b>${esc(sc.lbl)}</b></td><td class="right mono">${num(pQar, 1)}</td><td class="right mono"><b>${qar(vQar, false, 0)}</b></td><td class="right mono dim">${usd(vUsd, 0)}</td><td class="right mono dim">${inr(vInr, false, 0)}</td><td class="right mono ${clsPnL(glQar)}">${qar(glQar, true, 0)}</td></tr>`;
                }).join("")}
              </tbody>
            </table>
          </div>
          <div class="lot-grid">
            ${lotSizes.map(l => {
              const lQ = l.g * effQar, lU = l.g * effUsd, lI = l.g * effInr;
              return `<div class="lot-chip"><div class="lot-lbl">${esc(l.lbl)} · ${esc(r.purityLabel)}</div><div class="lot-qar mono">${qar(lQ, false, l.g >= 100 ? 0 : 1)}</div><div class="lot-sub mono">${usd(lU, l.g >= 100 ? 0 : 1)} · ${inr(lI, false, 0)}</div></div>`;
            }).join("")}
          </div>
        </div>
      </div>

      <div class="panel" style="margin-bottom:8px;">
        <h3>Macro Drivers <span class="muted" style="font-weight:400;">USD/QAR Peg · QAR/INR Cross · Global Bullion</span></h3>
        <div class="macro-grid">${macroCardsHtml}</div>
      </div>

      <div class="panel" style="margin-bottom:8px;">
        <h3>News <span class="muted" style="font-weight:400;">${allNews.length}</span>${newsIsFallback ? ` <span class="imp-badge mixed" title="Live RSS feed unavailable — showing static reference headlines">STATIC FALLBACK</span>` : ""}</h3>
        <div class="tile-scroll" style="margin-bottom:6px;">${newsTilesHtml}</div>
        <div class="gold-news-list">${newsRowsHtml || `<div class="muted">No stories in this category.</div>`}</div>
      </div>

      <details class="gold-fold">
        <summary><span><b>Buying Gold in Qatar — 22K Carry, Vehicles &amp; Rules</b> · 0% VAT · CBIC 2026</span><span class="muted">5 options</span></summary>
        <div class="gold-fold-body">
          <div class="gold-tips">
            <span class="gold-tip"><b>22K Carry:</b> India 2026 duty-free (&gt;1yr abroad) = 40g F / 20g others <b>jewellery</b> (916)</span>
            <span class="gold-tip"><b>0% Tax:</b> No VAT / bullion duty in Qatar</span>
            <span class="gold-tip"><b>Peg:</b> 1 USD = ${num(r.fxQar, 2)} QAR (1 QAR = ₹${num(r.qarInr, 2)})</span>
            <span class="gold-tip"><b>Proof:</b> Keep hallmark invoice &amp; purity card for resale/customs</span>
            <span class="gold-tip"><b>Making:</b> Adjust <i>Spread / Making (%)</i> to match your jeweller quote</span>
            <span class="gold-tip"><b>Ref:</b> GOLDBEES.NS ${esc(sigText(etf.s))} (B:${etf.bs ?? "—"}/S:${etf.ss ?? "—"})</span>
          </div>
          <div class="table-wrap" style="border:none;">
            <table class="ind-grid-table">
              <thead><tr><th class="left">Vehicle</th><th>Purity</th><th>Fees / Spread</th><th>Venue / Liquidity</th><th>Storage</th><th class="left">Best For</th></tr></thead>
              <tbody>
                <tr><td class="left"><b>22K (916) Jewellery</b></td><td>91.6%</td><td class="warn">Making · 0% VAT</td><td class="pos">Doha Gold Souq</td><td class="dim">Wearable</td><td class="left">India carry-eligible (CBIC 2026)*</td></tr>
                <tr><td class="left"><b>24K LBMA / PAMP Bars</b></td><td>99.99%</td><td class="pos">~1–2.5% · 0% VAT</td><td class="pos">Souq Waqif / Gold Souq</td><td class="warn">Safe / locker</td><td class="left">Qatar-held bullion (0g duty-free IN)</td></tr>
                <tr><td class="left"><b>US / UCITS ETF (GLDM/IGLN)</b></td><td>Backed</td><td class="pos">~0.10–0.12% ER</td><td class="pos">Int'l broker (USD)</td><td class="pos">Brokerage</td><td class="left">Core liquid hold, zero carry limits</td></tr>
                <tr><td class="left"><b>Qatari Bank / Local Coins</b></td><td>999.9</td><td class="dim">~1.5–3% spread</td><td class="pos">Bank / Doha dealers</td><td class="dim">Acct / safe</td><td class="left">Small lots (8g Sov., 1 Tola)</td></tr>
                <tr><td class="left"><b>GOLDBEES.NS (NRI Demat)</b></td><td>99.5%</td><td class="dim">~0.8% ER</td><td class="pos">NSE (INR)</td><td class="pos">Demat</td><td class="left">INR exposure, no customs/travel</td></tr>
              </tbody>
            </table>
          </div>
          <div class="muted" style="font-size:10px;margin-top:6px;">*India CBIC Baggage Rules 2026 (eff. 2 Feb 2026): Residents/NRIs returning after &gt;1 year abroad get 40 g (female) / 20 g (other) duty-free <b>gold jewellery</b> (₹75,000 general allowance). Gold bars, coins, and bullion have <b>0 g duty-free allowance</b> and must be declared at the Red Channel (Form CBD-I). Verify current dealer quotes and customs rules before buying/traveling.</div>
        </div>
      </details>`;
  }

  // ---------------- PAGE 7: INDSTOCKS (INDMONEY) BROKER TERMINAL ----------------
  async function brokerFetch(path, opts = {}) {
    const res = await fetch(path, {
      ...opts,
      headers: {
        ...(opts.body ? { "Content-Type": "application/json" } : {}),
        ...(opts.headers || {}),
      },
    });
    let data = {};
    try { data = await res.json(); } catch {}
    if (!res.ok) {
      const msg = data.error || data.message || `HTTP ${res.status}`;
      const err = new Error(msg);
      err.status = res.status;
      err.data = data;
      throw err;
    }
    return data;
  }

  function syncBrokerChrome() {
    const b = state.broker;
    const dot = document.getElementById("tab-broker-dot");
    if (dot) {
      dot.className = "broker-dot" + (b.mode === "connected" ? (b.liveEnabled ? " live" : " connected") : "");
    }
    const ltBtn = document.getElementById("sc-ind-refresh");
    if (ltBtn) {
      ltBtn.style.display = (b.mode === "connected" && b.tokenConfigured) ? "" : "none";
      if (b.liveQuotesUpdated) {
        ltBtn.textContent = `⚡ Live LTP (${b.liveQuotesCount})`;
        ltBtn.title = `Last INDstocks quote overlay: ${b.liveQuotesUpdated}`;
      } else {
        ltBtn.textContent = "⚡ Live LTP";
      }
    }
  }

  async function probeBrokerServer() {
    const b = state.broker;
    if (!/^https?:$/i.test(location.protocol)) {
      b.mode = "static";
      syncBrokerChrome();
      if (state.page === "broker") renderBrokerPage();
      return;
    }
    try {
      const h = await brokerFetch("/api/health");
      if (h && h.server === "signal-indstocks") {
        b.tokenConfigured = Boolean(h.token_configured);
        b.tokenMask = h.token_mask || "";
        b.liveEnabled = Boolean(h.live_trading_enabled);
        b.maxOrderValue = Number(h.max_order_value) || 50000;
        b.bindHost = h.bind_host || "";
        b.order.dryRun = b.liveEnabled ? b.order.dryRun : true;
        b.mode = b.tokenConfigured ? "connected" : "offline";
        if (b.mode === "connected") {
          await refreshBrokerAll({ quiet: true });
        }
      } else {
        b.mode = "static";
      }
    } catch {
      b.mode = "static";
    }
    syncBrokerChrome();
    if (state.page === "broker") renderBrokerPage();
  }

  async function refreshBrokerAll(opts = {}) {
    const b = state.broker;
    try {
      const [prof, funds, hold, pos, ords, trds] = await Promise.allSettled([
        brokerFetch("/api/indstocks/profile"),
        brokerFetch("/api/indstocks/funds"),
        brokerFetch("/api/indstocks/holdings"),
        brokerFetch("/api/indstocks/positions"),
        brokerFetch("/api/indstocks/orders"),
        brokerFetch(`/api/indstocks/trades?segment=${encodeURIComponent(b.tradeSegment)}`),
      ]);
      if (prof.status === "fulfilled") b.profile = prof.value.data || null;
      else if (prof.reason && prof.reason.status === 403) {
        b.tokenConfigured = false;
        b.mode = "offline";
        b.msg = { kind: "err", text: "Access token expired or invalid (tokens reset daily at 07:00 IST). Please reconnect." };
      }
      if (funds.status === "fulfilled") b.funds = funds.value.data || null;
      if (hold.status === "fulfilled") b.holdings = Array.isArray(hold.value.data) ? hold.value.data : [];
      if (pos.status === "fulfilled") b.positions = Array.isArray(pos.value.data) ? pos.value.data : [];
      if (ords.status === "fulfilled") b.orders = Array.isArray(ords.value.data) ? ords.value.data : [];
      if (trds.status === "fulfilled") b.trades = Array.isArray(trds.value.data) ? trds.value.data : [];
      if (!opts.quiet && b.mode === "connected") {
        b.msg = { kind: "ok", text: `Account data synced at ${new Date().toLocaleTimeString("en-IN")}` };
      }
    } catch (err) {
      if (!opts.quiet) b.msg = { kind: "err", text: err.message };
    }
    syncBrokerChrome();
    if (state.page === "broker") renderBrokerPage();
  }

  async function refreshScreenerLiveQuotes() {
    const btn = document.getElementById("sc-ind-refresh");
    if (btn) { btn.disabled = true; btn.textContent = "⏳ Fetching…"; }
    try {
      const syms = (D.screener || []).map(r => r.t);
      const res = await brokerFetch("/api/indstocks/screener/refresh", {
        method: "POST",
        body: JSON.stringify({ symbols: syms }),
      });
      const qMap = res.quotes || {};
      let updated = 0;
      for (const r of (D.screener || [])) {
        const q = qMap[r.t];
        if (q && q.ltp != null) {
          r.c = Number(q.ltp);
          if (q.chg_pct != null) r.p = Number(q.chg_pct);
          r._liveInd = true;
          updated++;
        }
      }
      state.broker.liveQuotesCount = updated;
      state.broker.liveQuotesUpdated = res.updated_at || new Date().toLocaleTimeString("en-IN");
      renderScreener();
    } catch (err) {
      alert("INDstocks live quote refresh failed: " + err.message);
    } finally {
      if (btn) btn.disabled = false;
      syncBrokerChrome();
    }
  }

  function jumpToBroker(ticker, side = "BUY", tf = "1D") {
    const o = state.broker.order;
    const clean = String(ticker || "").trim().toUpperCase();
    o.symbol = clean;
    o.securityId = "";
    o.exchange = clean.endsWith(".BO") ? "BSE" : "NSE";
    o.segment = "EQUITY";
    o.txnType = side === "SELL" ? "SELL" : "BUY";
    const px = liveClose(clean);
    o.limitPrice = px != null ? String(Number(px.toFixed(2))) : "";
    const shortSym = clean.replace(/\.(NS|BO)$/i, "");
    o.remarks = `signal/${shortSym}/${tf}`.slice(0, 100);
    state.broker.quote = null;
    state.broker.quoteMeta = null;
    state.broker.margin = null;
    state.broker.searchHits = [];
    switchPage("broker");
    if (state.broker.mode === "connected" && clean) {
      fetchBrokerQuote(clean);
    }
  }

  async function fetchBrokerQuote(symbol) {
    const b = state.broker;
    const sym = String(symbol || b.order.symbol || "").trim();
    if (!sym) return;
    try {
      const res = await brokerFetch(`/api/indstocks/quotes?symbols=${encodeURIComponent(sym)}&mode=full`);
      const dataObj = res.data || {};
      const keys = Object.keys(dataObj);
      if (!keys.length) {
        const miss = (res.missing || []).join(", ") || sym;
        b.msg = { kind: "err", text: `No quote returned for ${miss}` };
      } else {
        const sc = keys[0];
        b.quote = { scrip_code: sc, ...dataObj[sc] };
        b.quoteMeta = (res.resolved && res.resolved[sc]) || null;
        if (b.quoteMeta) {
          b.order.securityId = String(b.quoteMeta.security_id || "");
          b.order.exchange = b.quoteMeta.exchange || b.order.exchange;
        }
        if ((!b.order.limitPrice || Number(b.order.limitPrice) <= 0) && b.quote.live_price != null) {
          b.order.limitPrice = String(Number(b.quote.live_price));
        }
        b.msg = { kind: "ok", text: `Live quote loaded: ${sc} @ ₹${num(b.quote.live_price, 2)}` };
      }
    } catch (err) {
      b.msg = { kind: "err", text: err.message };
    }
    if (state.page === "broker") renderBrokerPage();
  }

  async function checkBrokerMargin() {
    const b = state.broker;
    const o = b.order;
    if (!o.securityId && b.mode === "connected") {
      await fetchBrokerQuote(o.symbol);
    }
    if (!o.securityId) {
      b.msg = { kind: "err", text: "Resolve symbol first (click Quote / pick from search) to get numeric security_id." };
      renderBrokerPage();
      return;
    }
    try {
      const res = await brokerFetch("/api/indstocks/margin", {
        method: "POST",
        body: JSON.stringify({
          segment: o.segment,
          exchange: o.exchange,
          security_id: o.securityId,
          txn_type: o.txnType,
          qty: Number(o.qty) || 1,
          limit_price: o.orderType === "LIMIT" ? Number(o.limitPrice) || "" : "",
          product: o.product,
        }),
      });
      b.margin = res.data || null;
      b.msg = { kind: "info", text: `Margin calculated: required ${inr(b.margin && b.margin.total_margin)}` };
    } catch (err) {
      b.msg = { kind: "err", text: err.message };
    }
    renderBrokerPage();
  }

  function openBrokerConfirm(action) {
    const b = state.broker;
    b.pendingAction = action;
    const titleEl = document.getElementById("br-conf-title");
    const bodyEl = document.getElementById("br-conf-body");
    const submitEl = document.getElementById("br-conf-submit");
    const isDry = Boolean(action.payload.dry_run);
    titleEl.textContent = isDry ? `Preview (Dry-Run) — ${action.label}` : `REAL MONEY ORDER — ${action.label}`;
    const bannerCls = isDry ? "broker-msg info" : "broker-msg err";
    const bannerTxt = isDry
      ? "Dry-Run mode: server validates parameters and returns the exact payload without placing an exchange order."
      : "WARNING: This submits a real order to INDstocks / NSE-BSE using real funds (requires a whitelisted static IP).";
    bodyEl.innerHTML = `
      <div class="${bannerCls}">${esc(bannerTxt)}</div>
      ${action.summary ? `<div class="mono" style="margin-top:8px;font-size:12px;">${esc(action.summary)}</div>` : ""}
      <pre class="order-confirm-pre">${esc(JSON.stringify(action.payload, null, 2))}</pre>`;
    submitEl.textContent = isDry ? "Run Dry-Run Preview" : "Submit LIVE Order";
    submitEl.className = isDry ? "btn btn-primary" : "btn btn-sell";
    document.getElementById("broker-confirm-modal").classList.add("open");
  }

  function closeBrokerConfirm() {
    state.broker.pendingAction = null;
    document.getElementById("broker-confirm-modal").classList.remove("open");
  }

  async function executePendingBrokerAction() {
    const b = state.broker;
    const act = b.pendingAction;
    if (!act) return;
    const btn = document.getElementById("br-conf-submit");
    if (btn) btn.disabled = true;
    try {
      const payload = { ...act.payload, confirm: !act.payload.dry_run };
      const res = await brokerFetch(act.endpoint, {
        method: "POST",
        body: JSON.stringify(payload),
      });
      closeBrokerConfirm();
      if (res.dry_run) {
        b.msg = { kind: "info", text: `Dry-run validated OK: ${JSON.stringify(res.request_payload)}` };
      } else {
        const oid = res.data && res.data.order_id;
        const st = res.data && res.data.order_status;
        b.msg = { kind: "ok", text: `Order submitted: ${oid || "OK"} (${st || "INITIATED"})` };
        await refreshBrokerAll({ quiet: true });
      }
    } catch (err) {
      closeBrokerConfirm();
      b.msg = { kind: "err", text: err.message };
    } finally {
      if (btn) btn.disabled = false;
      renderBrokerPage();
    }
  }

  function renderBrokerDepthHtml() {
    const b = state.broker;
    if (!b.quote) {
      return `<div class="muted" style="font-size:11.5px;padding:10px 0;">Enter a symbol and click <b>Live Quote</b> to view LTP, day OHLC, circuits &amp; 5-level depth.</div>`;
    }
    const q = b.quote;
    const mdRoot = q.market_depth && q.market_depth[q.scrip_code];
    const agg = (mdRoot && mdRoot.aggregate) || {};
    const rows = (mdRoot && Array.isArray(mdRoot.depth)) ? mdRoot.depth : [];
    const buyPct = Number(agg.buy_percentage) || 50;
    const sellPct = Number(agg.sell_percentage) || (100 - buyPct);
    const meta = b.quoteMeta || {};
    return `
      <div style="display:flex;justify-content:space-between;align-items:baseline;gap:8px;flex-wrap:wrap;">
        <div>
          <b class="mono" style="font-size:13px;">${esc(meta.trading_symbol || q.scrip_code)}</b>
          <span class="muted mono" style="font-size:10.5px;">${esc(q.scrip_code)} · sec ${esc(meta.security_id || "")}</span>
        </div>
        <div class="mono" style="font-size:15px;font-weight:800;">${inr(q.live_price)} <span class="${clsPnL(q.day_change_percentage)}" style="font-size:11.5px;">${pct(q.day_change_percentage)}</span></div>
      </div>
      <div class="mono dim" style="font-size:10.5px;margin-top:4px;display:flex;gap:10px;flex-wrap:wrap;">
        <span>O ${num(q.day_open)}</span><span>H ${num(q.day_high)}</span><span>L ${num(q.day_low)}</span><span>PC ${num(q.prev_close)}</span>
        <span>Vol ${q.volume != null ? Number(q.volume).toLocaleString("en-IN") : "—"}</span>
        ${q.upper_circuit ? `<span>UC/LC ${num(q.upper_circuit)}/${num(q.lower_circuit)}</span>` : ""}
      </div>
      ${rows.length ? `
        <div class="depth-bar"><div class="b" style="width:${buyPct.toFixed(1)}%;"></div><div class="s" style="width:${sellPct.toFixed(1)}%;"></div></div>
        <div style="display:flex;justify-content:space-between;font-size:9.8px;margin-top:2px;" class="muted mono">
          <span class="pos">Bid ${esc(agg.total_buy || "")} (${buyPct.toFixed(1)}%)</span>
          <span class="neg">Ask ${esc(agg.total_sell || "")} (${sellPct.toFixed(1)}%)</span>
        </div>
        <table class="depth-table mono" style="margin-top:4px;">
          <thead><tr><th class="right pos">Bid Qty</th><th class="right pos">Bid ₹</th><th class="right neg">Ask ₹</th><th class="right neg">Ask Qty</th></tr></thead>
          <tbody>
            ${rows.map(d => `<tr><td class="right dim">${esc((d.buy && d.buy.quantity) || "—")}</td><td class="right pos">${esc((d.buy && d.buy.price) || "—")}</td><td class="right neg">${esc((d.sell && d.sell.price) || "—")}</td><td class="right dim">${esc((d.sell && d.sell.quantity) || "—")}</td></tr>`).join("")}
          </tbody>
        </table>` : `<div class="muted" style="font-size:10.5px;margin-top:5px;">No market depth returned.</div>`}`;
  }

  function renderBrokerAccountTableHtml() {
    const b = state.broker;
    if (b.subtab === "holdings") {
      if (!b.holdings.length) return `<div class="muted" style="padding:14px;">No Demat holdings returned (or account empty).</div>`;
      return `<div class="table-wrap" style="border:none;"><table class="ind-grid-table">
        <thead><tr><th class="left">Symbol</th><th>Sec ID</th><th class="right">Qty</th><th class="right">T1 / DP</th><th class="right">Avg Price</th><th class="right">Invested</th><th>Action</th></tr></thead>
        <tbody>${b.holdings.map(h => {
          const qty = Number(h.total_qty) || 0, avg = Number(h.avg_price) || 0;
          return `<tr><td class="left"><b>${esc(h.symbol || "")}</b></td><td class="mono dim">${esc(h.security_id || "")}</td><td class="right mono">${qty}</td><td class="right mono dim">${h.t1_qty ?? 0} / ${h.dp_qty ?? 0}</td><td class="right mono">${num(avg)}</td><td class="right mono">${inr(qty * avg, false, 0)}</td><td><button type="button" class="btn btn-sm btn-sell" data-br-prefill="${esc(h.symbol || "")}|${esc(h.security_id || "")}|SELL|NSE|${avg}">Sell</button></td></tr>`;
        }).join("")}</tbody></table></div>`;
    }
    if (b.subtab === "positions") {
      if (!b.positions.length) return `<div class="muted" style="padding:14px;">No open positions.</div>`;
      return `<div class="table-wrap" style="border:none;"><table class="ind-grid-table">
        <thead><tr><th class="left">Symbol</th><th>Seg / Prod</th><th class="right">Net Qty</th><th class="right">Avg</th><th class="right">Buy / Sell</th><th class="right">Realized P&amp;L</th></tr></thead>
        <tbody>${b.positions.map(p => `<tr><td class="left"><b>${esc(p.symbol || "")}</b></td><td class="mono dim">${esc(p.segment || "")} / ${esc(p.product || "")}</td><td class="right mono">${p.net_qty ?? 0}</td><td class="right mono">${num(p.avg_price)}</td><td class="right mono dim">${p.buy_qty ?? 0} / ${p.sell_qty ?? 0}</td><td class="right mono ${clsPnL(p.realized_profit)}">${inr(p.realized_profit, true)}</td></tr>`).join("")}</tbody></table></div>`;
    }
    if (b.subtab === "orders") {
      if (!b.orders.length) return `<div class="muted" style="padding:14px;">No orders today.</div>`;
      return `<div class="table-wrap" style="border:none;"><table class="ind-grid-table">
        <thead><tr><th class="left">Order ID</th><th class="left">Symbol</th><th>Side</th><th>Type / Prod</th><th class="right">Qty (Trd/Req)</th><th class="right">Price</th><th>Status</th><th>Action</th></tr></thead>
        <tbody>${b.orders.map(o => {
          const st = String(o.status || "").toUpperCase();
          const canAct = ["PENDING", "QUEUED", "O-PENDING", "PARTIALLY FILLED"].includes(st);
          const seg = o.segment || "EQUITY";
          return `<tr><td class="left mono" style="font-size:10.5px;">${esc(o.id || "")}${o.remarks ? `<div class="tk-sub">${esc(o.remarks)}</div>` : ""}</td><td class="left"><b>${esc(o.name || o.security_id || "")}</b></td><td><span class="sig-pill ${o.txn_type === "SELL" ? "sig-S" : "sig-B"}">${esc(o.txn_type || "")}</span></td><td class="mono dim" style="font-size:10.5px;">${esc(o.order_type || "")} / ${esc(o.product || "")}</td><td class="right mono">${o.traded_qty ?? 0} / ${o.requested_qty ?? 0}</td><td class="right mono">${esc(o.traded_price || o.requested_price || "—")}</td><td class="mono" style="font-size:10.5px;" title="${esc(o.extra_info || "")}">${esc(st)}</td><td>${canAct ? `<button type="button" class="btn btn-sm btn-sell" data-br-cancel="${esc(o.id || "")}|${esc(seg)}">Cancel</button>` : `<span class="muted">—</span>`}</td></tr>`;
        }).join("")}</tbody></table></div>`;
    }
    return `
      <div style="display:flex;gap:6px;align-items:center;margin-bottom:6px;">
        <span class="tile-lbl">Segment</span>
        ${["EQUITY", "DERIVATIVE", "COMMODITY"].map(seg => `<button type="button" class="tile ${b.tradeSegment === seg ? "active" : ""}" data-br-tradeseg="${seg}">${seg}</button>`).join("")}
      </div>
      ${b.trades.length ? `<div class="table-wrap" style="border:none;"><table class="ind-grid-table">
        <thead><tr><th class="left">Fill ID</th><th>Scrip</th><th class="right">Qty</th><th class="right">Price</th><th class="left">Time</th><th class="left">Remarks</th></tr></thead>
        <tbody>${b.trades.map(t => `<tr><td class="left mono">${esc(t.fill_id || "")}</td><td class="mono">${esc(t.scrip_code || "")}</td><td class="right mono">${t.quantity ?? 0}</td><td class="right mono">${num(t.price)}</td><td class="left mono dim" style="font-size:10.5px;">${esc(t.trade_date || "")}</td><td class="left dim" style="font-size:10.5px;">${esc(t.remarks || "")}</td></tr>`).join("")}</tbody></table></div>` : `<div class="muted" style="padding:14px;">No executed ${esc(b.tradeSegment)} trades today.</div>`}`;
  }

  function renderBrokerPage() {
    renderHealthHeader();
    syncBrokerChrome();
    const root = document.getElementById("broker-root");
    if (!root) return;
    const b = state.broker;

    if (b.mode === "static") {
      root.innerHTML = `
        <div class="broker-offline-card">
          <h2 style="margin:0 0 6px;display:flex;align-items:center;gap:8px;">INDstocks (INDmoney) Broker Bridge <span class="broker-mode-pill off">STATIC / GITHUB PAGES</span></h2>
          <p class="dim" style="font-size:12.5px;margin:0 0 10px;">
            All 7 analysis pages work directly on GitHub Pages. To fetch live INDstocks quotes/portfolio or place trades safely, run the included local bridge server — access tokens stay in server RAM and never enter static HTML or browser <code>localStorage</code>.
          </p>
          <div class="broker-code">cp .env.example .env<br>pip install -r requirements.txt<br>python server.py<br># Open http://127.0.0.1:8787/#broker</div>
          <div class="gold-tips" style="margin-top:8px;">
            <span class="gold-tip"><b>Static IP:</b> Required by INDstocks for live orders (NSE/INVG/67858); read-only quotes/portfolio work without it</span>
            <span class="gold-tip"><b>Token Expiry:</b> Daily at 07:00 IST (manual or TOTP)</span>
            <span class="gold-tip"><b>Safety Default:</b> <code>INDSTOCKS_LIVE_TRADING=0</code> (Dry-Run Preview only)</span>
          </div>
          <div style="margin-top:10px;"><a class="btn btn-sm" href="https://api-docs.indstocks.com/getting-started/" target="_blank" rel="noopener noreferrer">Official INDstocks API Docs ↗</a></div>
        </div>`;
      return;
    }

    const f = b.funds || {};
    const avl = f.detailed_avl_balance || {};
    const p = b.profile || {};
    const modePill = b.mode === "connected"
      ? (b.liveEnabled ? `<span class="broker-mode-pill live">● LIVE ENABLED</span>` : `<span class="broker-mode-pill dry">● CONNECTED · DRY-RUN</span>`)
      : `<span class="broker-mode-pill off">NOT CONNECTED</span>`;
    const o = b.order;
    const estVal = (Number(o.qty) || 0) * (Number(o.limitPrice) || (b.quote && Number(b.quote.live_price)) || 0);
    const liveSwitchDisabled = !b.liveEnabled ? "disabled" : "";
    const effectiveDry = !b.liveEnabled || o.dryRun;

    root.innerHTML = `
      <div class="broker-hero">
        <h2><span class="broker-dot ${b.mode === "connected" ? (b.liveEnabled ? "live" : "connected") : ""}"></span>INDstocks Broker ${modePill} <span class="mono dim" style="font-size:11.5px;font-weight:500;">${p.first_name ? `${esc(p.first_name)} ${esc(p.last_name || "")} (${esc(p.ucc || p.user_id || "")}) · ` : ""}Cap ₹${Math.round(b.maxOrderValue).toLocaleString("en-IN")} · ${b.tokenConfigured ? `Token ${esc(b.tokenMask)}` : "No active token"}</span></h2>
        <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;">
          ${b.mode === "connected" ? `<button type="button" class="btn btn-sm" id="br-refresh-all">↻ Refresh Account</button><button type="button" class="btn btn-sm" id="br-refresh-inst">↻ Instruments</button><button type="button" class="btn btn-sm btn-sell" id="br-disconnect">Disconnect</button>` : ""}
        </div>
      </div>

      ${b.msg ? `<div class="broker-msg ${esc(b.msg.kind)}" style="margin:0 0 8px;">${esc(b.msg.text)}</div>` : ""}

      <details class="gold-fold" style="margin:0 0 8px;" ${b.mode !== "connected" ? "open" : ""}>
        <summary><span><b>Session &amp; Auth</b> · Daily token expires 07:00 IST (held in server RAM only)</span><span class="mono">${b.tokenConfigured ? "CONNECTED" : "DISCONNECTED"}</span></summary>
        <div class="gold-fold-body">
          <div style="display:flex;gap:6px;margin-bottom:8px;">
            <button type="button" class="tile ${b.authTab === "token" ? "active" : ""}" data-br-authtab="token">Access Token</button>
            <button type="button" class="tile ${b.authTab === "totp" ? "active" : ""}" data-br-authtab="totp">TOTP Login (Client ID + MPIN)</button>
          </div>
          ${b.authTab === "token" ? `
            <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;">
              <input type="password" id="br-tok-in" class="search" style="flex:1;min-width:260px;" placeholder="Paste daily INDstocks access token (from indstocks.com/app/api-trading/access-tokens)">
              <button type="button" class="btn btn-primary btn-sm" id="br-tok-connect">Verify &amp; Connect</button>
            </div>` : `
            <div class="trade-form-grid" style="grid-template-columns:repeat(4,minmax(0,1fr));gap:7px;align-items:end;">
              <div class="field"><label>Client ID (x-api-key)</label><input id="br-totp-cid" autocomplete="off" placeholder="Client ID"></div>
              <div class="field"><label>MPIN</label><input id="br-totp-mpin" type="password" autocomplete="off" placeholder="MPIN"></div>
              <div class="field"><label>6-Digit TOTP</label><input id="br-totp-code" maxlength="6" class="mono" autocomplete="off" placeholder="123456"></div>
              <div class="field"><button type="button" class="btn btn-primary btn-sm" id="br-totp-connect">Generate Token</button></div>
            </div>
            <div class="muted" style="font-size:10.5px;margin-top:5px;">Rate limit: 1 call/60s. Never stored to disk.</div>`}
        </div>
      </details>

      ${b.mode === "connected" ? `
        <div class="kpi-grid">
          <div class="kpi"><div class="kpi-label">Available EQ CNC</div><div class="kpi-val pos">${inr(avl.eq_cnc)}</div><div class="kpi-sub">SOD ${inr(f.sod_balance, false, 0)}</div></div>
          <div class="kpi"><div class="kpi-label">Available EQ MIS</div><div class="kpi-val">${inr(avl.eq_mis)}</div><div class="kpi-sub">MTF ${inr(avl.eq_mtf, false, 0)}</div></div>
          <div class="kpi"><div class="kpi-label">Realized P&amp;L</div><div class="kpi-val ${clsPnL(f.realized_pnl)}">${inr(f.realized_pnl, true)}</div><div class="kpi-sub">Withdrawable ${inr(f.withdrawal_balance, false, 0)}</div></div>
          <div class="kpi"><div class="kpi-label">Unrealized P&amp;L</div><div class="kpi-val ${clsPnL(f.unrealized_pnl)}">${inr(f.unrealized_pnl, true)}</div><div class="kpi-sub">Pledge ${inr(f.pledge_remained, false, 0)}</div></div>
          <div class="kpi"><div class="kpi-label">Today Charges</div><div class="kpi-val warn">${inr((Number(f.brokerage)||0)+(Number(f.eq_charges)||0)+(Number(f.fno_charges)||0))}</div><div class="kpi-sub">Brok ${inr(f.brokerage, false, 0)} · EQ ${inr(f.eq_charges, false, 0)}</div></div>
          <div class="kpi"><div class="kpi-label">Portfolio</div><div class="kpi-val">${b.holdings.length} <span class="muted" style="font-size:11px;">hold</span> · ${b.positions.length} <span class="muted" style="font-size:11px;">pos</span></div><div class="kpi-sub">Orders today: ${b.orders.length}</div></div>
        </div>

        <div class="broker-split">
          <div class="panel">
            <h3>Order Ticket <span class="muted" style="font-weight:400;">${effectiveDry ? "DRY-RUN" : "LIVE"}</span></h3>
            <div class="broker-side-toggle">
              <button type="button" class="broker-side-btn ${o.txnType === "BUY" ? "active-buy" : ""}" data-br-side="BUY">BUY</button>
              <button type="button" class="broker-side-btn ${o.txnType === "SELL" ? "active-sell" : ""}" data-br-side="SELL">SELL</button>
            </div>
            <div class="field" style="margin-bottom:6px;">
              <label>Symbol (search cached INDstocks master or type RELIANCE.NS)</label>
              <div style="display:flex;gap:5px;">
                <input id="br-ord-sym" list="ticker-datalist" class="mono" style="flex:1;" value="${esc(o.symbol)}" placeholder="RELIANCE.NS">
                <button type="button" class="btn btn-sm" id="br-search-btn">Search</button>
                <button type="button" class="btn btn-sm" id="br-quote-btn">Quote</button>
              </div>
              ${b.searchHits.length ? `<div class="broker-search-list">${b.searchHits.map(h => `<div class="broker-search-item" data-br-pick="${esc(h.trading_symbol)}|${esc(h.security_id)}|${esc(h.exchange)}"><span><b>${esc(h.trading_symbol)}</b> <span class="muted">${esc(h.exchange)} · ${esc(h.series || "")}</span></span><span class="mono dim">${esc(h.security_id)}</span></div>`).join("")}</div>` : ""}
            </div>
            <div class="trade-form-grid" style="grid-template-columns:repeat(2,minmax(0,1fr));gap:7px;">
              <div class="field"><label>Exchange</label><select data-br-in="exchange"><option value="NSE" ${o.exchange === "NSE" ? "selected" : ""}>NSE</option><option value="BSE" ${o.exchange === "BSE" ? "selected" : ""}>BSE</option></select></div>
              <div class="field"><label>Security ID</label><input class="mono" data-br-in="securityId" value="${esc(o.securityId)}" placeholder="Auto from Quote"></div>
              <div class="field"><label>Product</label><select data-br-in="product"><option value="CNC" ${o.product === "CNC" ? "selected" : ""}>CNC (Delivery)</option><option value="INTRADAY" ${o.product === "INTRADAY" ? "selected" : ""}>INTRADAY</option></select></div>
              <div class="field"><label>Order Type</label><select data-br-in="orderType"><option value="LIMIT" ${o.orderType === "LIMIT" ? "selected" : ""}>LIMIT</option><option value="MARKET" ${o.orderType === "MARKET" ? "selected" : ""}>MARKET (→ prot. limit)</option></select></div>
              <div class="field"><label>Qty</label><input type="number" min="1" step="1" class="mono" data-br-in="qty" value="${esc(o.qty)}"></div>
              <div class="field"><label>Limit Price (₹)</label><input type="number" min="0" step="0.05" class="mono" ${o.orderType === "MARKET" ? "disabled placeholder='Market'" : ""} data-br-in="limitPrice" value="${esc(o.orderType === "MARKET" ? "" : o.limitPrice)}"></div>
              <div class="field" style="grid-column:span 2;"><label>Remarks (max 100 chars)</label><input data-br-in="remarks" maxlength="100" value="${esc(o.remarks)}" placeholder="e.g. signal/RELIANCE/1D"></div>
            </div>
            <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-top:8px;flex-wrap:wrap;">
              <label class="trade-toggle" style="font-size:11.5px;">
                <input type="checkbox" id="br-dry-toggle" ${effectiveDry ? "checked" : ""} ${liveSwitchDisabled}>
                <span>Dry-Run Preview ${!b.liveEnabled ? "(locked — server flag off)" : ""}</span>
              </label>
              <span class="mono dim" style="font-size:11px;">Est: <b>${estVal > 0 ? inr(estVal, false, 0) : "—"}</b></span>
            </div>
            <div style="display:flex;gap:6px;margin-top:8px;flex-wrap:wrap;">
              <button type="button" class="btn btn-sm" id="br-margin-btn">Check Margin</button>
              <button type="button" class="btn ${effectiveDry ? "btn-primary" : (o.txnType === "SELL" ? "btn-sell" : "btn-buy")}" id="br-place-btn" style="flex:1;">${effectiveDry ? "Preview Order (Dry-Run)" : `Place LIVE ${o.txnType} Order`}</button>
            </div>
            ${b.margin ? `<div class="broker-msg info mono" style="font-size:10.8px;">Margin req: <b>${inr(b.margin.total_margin)}</b> · Avl: ${inr(b.margin.available_balance)} · Charges: <b>${inr(b.margin.charges && b.margin.charges.total_charges)}</b> (Brok ${inr(b.margin.charges && b.margin.charges.brokerage)})</div>` : ""}
          </div>

          <div style="display:flex;flex-direction:column;gap:8px;">
            <div class="panel">
              <h3>Live Quote &amp; 5-Level Depth <span class="muted" style="font-weight:400;">INDstocks REST</span></h3>
              ${renderBrokerDepthHtml()}
            </div>
            <div class="panel">
              <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:6px;">
                <h3 style="margin:0;">Account</h3>
                <div class="broker-subtabs">
                  <button type="button" class="tile ${b.subtab === "holdings" ? "active" : ""}" data-br-subtab="holdings">Holdings (${b.holdings.length})</button>
                  <button type="button" class="tile ${b.subtab === "positions" ? "active" : ""}" data-br-subtab="positions">Positions (${b.positions.length})</button>
                  <button type="button" class="tile ${b.subtab === "orders" ? "active" : ""}" data-br-subtab="orders">Orders (${b.orders.length})</button>
                  <button type="button" class="tile ${b.subtab === "trades" ? "active" : ""}" data-br-subtab="trades">Trades</button>
                </div>
              </div>
              ${renderBrokerAccountTableHtml()}
            </div>
          </div>
        </div>` : `
        <div class="panel" style="color:var(--text-dim);font-size:12px;">
          Connect your daily INDstocks access token (or use TOTP) above to load live quotes, 5-level depth, funds, Demat holdings, positions, orders, and margin calculations.
        </div>`}`;
  }

  // ---------------- PAGE 8: UPDATES JOURNAL (HARDCODED TIMELINE ONLY) ----------------
  const REPO_CHANGELOG = [
    { date: "2026-12-30", cat: "feat", title: "INDstocks (INDmoney) Broker Interface & Local Bridge Server", body: "Added scanner/indstocks.py (official api-docs.indstocks.com client: token/TOTP auth, cached instruments CSV, live quotes/depth/historical, funds, holdings, positions, margin, dry-run/live orders with static-IP & risk guards), server.py (localhost CSRF-protected bridge preserving all existing pages), and a new Broker page (#broker) with optional Live LTP refresh and one-click Trade links from Live Screener rows.", files: "scanner/indstocks.py, server.py, .env.example, web/index.template.html, web/styles.css, web/app.js, tests/test_indstocks.py" },
    { date: "2026-12-30", cat: "feat", title: "Default Gold Page to 22K (916) for Qatar-to-India Carry", body: "Switched the Gold page default purity from 24K to 22K (916, factor 22/24) across QAR/USD/INR pricing, planner, snapshot, dip ladder, scenarios, Gulf lot chips, and India landed comparison, while keeping 24K/21K/18K selectable. Clearly labeled GC=F as 24K reference, highlighted the active purity in Doha Purity grid, renamed Dealer Spread to Spread / Making (%), bumped storage to signal_metals_v3 (migrating v2 values), and kept the USD/QAR peg badge fixed to PEG.", files: "web/app.js, web/styles.css, tests/test_metals_and_render.py, README.md" },
    { date: "2026-12-29", cat: "feat", title: "Qatar-Focused Gold Page (QAR, USD & INR)", body: "Added QAR=X (USD/QAR 3.64 peg) to scanner/metals.py and rebuilt the Gold terminal for buying gold in Qatar: 0% VAT basis, configurable Doha dealer spread, 24K/22K/21K/18K purity rates, QAR/USD/INR across KPIs, planner, snapshot, scenarios, and Gulf lot sizes (8g Sovereign, 1 Tola), live comparison vs India landed cost, and CBIC 2026 India baggage rules reference.", files: "scanner/metals.py, web/app.js, web/styles.css, tests/test_metals_and_render.py" },
    { date: "2026-12-29", cat: "feat", title: "Removed Silver Page & Minimalised Gold Page", body: "Removed the Silver tab, page section, styles, and SILVERBEES.NS/silver RSS fetches. Rebuilt the Gold page into a compact terminal layout (single-line header, collapsible basis/tax settings, tight KPIs & action snapshot, compact news list, collapsible vehicles table) while keeping every functional value, chart, factor score, scenario, and macro driver.", files: "web/index.template.html, web/styles.css, web/app.js, scanner/metals.py" },
    { date: "2026-12-27", cat: "feat", title: "Gold & Silver Macro Accumulation Pages + Timeline-Only Updates Journal", body: "Added dedicated Gold and Silver pages with live Yahoo Finance metals/macro fetcher (GC=F, SI=F, INR=X, DXY, US 10Y yield, Crude, S&P 500, VIX, NIFTY 50, Copper, GOLDBEES.NS, SILVERBEES.NS), Gold-to-Silver Ratio history chart, 7-factor accumulation verdict score, interactive target-goal planner (default 1,000 g target / 0 g held), scenario valuation & dip ladder, filterable macro news, and vehicle comparison guide. Converted Updates Journal into a read-only hardcoded timeline with zero manual inputs.", files: "main.py, index.html" },
    { date: "2026-12-24", cat: "perf", title: "Fast 30-Min Incremental Tail Fetch", body: "During intraday 30m scans (RUN_MODE=scan), 30m now fetches only period='1d' (today's closed bars) and merges into the parquet cache; 1h fetches '2d'; and 1d skips redundant Yahoo downloads mid-session until after 15:35 IST close.", files: "main.py, .github/workflows/scan_30min.yml" },
    { date: "2026-12-24", cat: "ops", title: "Backtest Backup Snapshots + 30-Day Artifact Archive", body: "Before Backtest_Scan.yml overwrites bt_summary.json / bt_trades, it saves timestamped copies of index.html & bt_summary.json into backups/ (retaining newest 5 in git) and uploads a 30-day GitHub Actions artifact.", files: ".github/workflows/Backtest_Scan.yml" },
    { date: "2026-12-24", cat: "feat", title: "Cost/Slippage %, ATR(14) & Supertrend Trailing Stops + Risk Sizing", body: "Added round-trip Cost/RT % deduction across Page 2 KPIs, TF strip, summary table, and trade viewer; added SL_ATR_MULT (e.g. 2x ATR) and SL_USE_SUPERTREND trailing stops to main.py; added 1% risk-based position size helper inside Page 1 trade panel.", files: "main.py, index.html, .github/workflows/Backtest_Scan.yml" },
    { date: "2026-12-24", cat: "ops", title: "NSE Market-Holiday Calendar & Watchlist / Multi-TF Telegram Rules", body: "Added nse_holidays.json (2026–2027) so scheduled scans skip cleanly on holidays (zero wasted Actions minutes or false overdue alerts). Added Page 1 ★ Watchlist (localStorage + Export watchlist.txt) and ALERT_RULE filtering (all | confluence | watchlist | best_tf) for Telegram.", files: "nse_holidays.json, main.py, index.html, .github/workflows/scan_30min.yml" },
    { date: "2026-12-24", cat: "feat", title: "Updates Journal Page Added", body: "Added dedicated changelog page inside the dashboard to document repository milestones, upgrades, fixes, and workflow changes.", files: "main.py, index.html" },
    { date: "2026-12-24", cat: "feat", title: "Tile-Based Filters, Uniform TF Cells, Live Score Steppers & How It Works Guide", body: "Removed top alert banners above data tables; replaced all filter dropdowns with clickable tile filters; unified all 7 timeframes to the compact pill+history format; added Min BUY/SELL score steppers with live recomputation; added Stop-Loss simulator + Page 5 SVG Guide.", files: "main.py, index.html, .github/workflows/Backtest_Scan.yml" },
    { date: "2026-12-24", cat: "fix", title: "Scan Schedule Buffer, Cache Retention & Health Diagnostics Modal", body: "Shifted scan_30min.yml close run from 15:30 to 15:40 IST (past drop_open_bar's 15:35 cutoff), added +2 min bar-publish buffer, kept 3 newest caches, added structured health telemetry + throttled Telegram error alerts, and built clickable Diagnostics modal.", files: "main.py, index.html, .github/workflows/scan_30min.yml, .github/workflows/Backtest_Scan.yml" },
    { date: "2026-12-22", cat: "feat", title: "Per-Trade Backtest Audit Files (bt_trades/<TICKER>.json) & Equity Curve", body: "Exported every individual backtest trade (timestamps, prices, scores, 8 entry/exit indicators, RSI/ADX, bars held) to lazy-loaded per-ticker JSON files with full-screen modal, indicator audit diff, SVG equity curve, and CSV export.", files: "main.py, index.html, bt_trades/, .github/workflows/Backtest_Scan.yml" },
    { date: "2026-12-21", cat: "feat", title: "Multi-Timeframe Static Dashboard & Backtest Engine", body: "Transformed single-table screener into a dark-mode GitHub Pages SPA covering 7 timeframes (30m–1M), 6-month virtual portfolio backtest, 500-stock universe browser, and localStorage trade journal with JSON export/import.", files: "main.py, index.html" },
  ];

  function renderChangelog() {
    renderHealthHeader();
    document.getElementById("cl-timeline").innerHTML = REPO_CHANGELOG.map(e => `
      <div class="cl-item">
        <div class="cl-date-col">${esc(e.date)}</div>
        <span class="cl-dot ${esc(e.cat)}"></span>
        <div class="cl-entry c-${esc(e.cat)}">
          <div class="cl-head">
            <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
              <span class="cl-badge ${esc(e.cat)}">${esc(e.cat)}</span>
              <b>${esc(e.title)}</b>
            </div>
          </div>
          <div class="dim" style="font-size:12px;">${esc(e.body)}</div>
          <div class="cl-files">Files: ${esc(e.files)}</div>
        </div>
      </div>`).join("");
  }

  // ---------------- PAGE 5: INTERACTIVE GUIDE SIMULATOR ----------------
  function renderGuideSim() {
    renderHealthHeader();
    const g = state.guideSim;
    let rawB = 0, rawS = 0;
    document.getElementById("guide-sim-inds").innerHTML = IND_NAMES.map((name, i) => {
      const st = g.inds[i];
      if (st === "B") rawB++; else if (st === "S") rawS++;
      const lbl = st === "B" ? "BUY +1" : st === "S" ? "SELL +1" : "NONE 0";
      return `<button type="button" class="sim-ind-btn s-${st}" data-gsim-idx="${i}"><b>${esc(name)}</b><span class="mono ${st === "B" ? "pos" : st === "S" ? "neg" : "muted"}" style="font-size:11px;font-weight:700;">${lbl}</span></button>`;
    }).join("");
    const bs = Math.min(5, rawB), ss = Math.min(5, rawS);
    const sig = (bs >= g.mb && bs > ss) ? "B" : (ss >= g.ms && ss > bs) ? "S" : "N";
    document.getElementById("gsim-mb-lbl").textContent = g.mb;
    document.getElementById("gsim-ms-lbl").textContent = g.ms;
    document.getElementById("guide-sim-out").innerHTML = `
      <div class="mono" style="font-size:12px;">BUY <b class="pos">${bs}</b> (raw ${rawB}) &nbsp;|&nbsp; SELL <b class="neg">${ss}</b> (raw ${rawS})</div>
      <div style="margin-top:4px;"><span class="sig-pill ${sigClass(sig)}" style="font-size:13px;padding:4px 12px;">${sigText(sig)}</span></div>`;
  }

  // ---------------- Modal ----------------
  function openTradeModal(tr, defaultTicker = "") {
    const isEdit = !!tr;
    document.getElementById("modal-title").textContent = isEdit ? `Edit Trade — ${tr.ticker}` : "Log Manual Trade";
    document.getElementById("m-id").value = isEdit ? tr.id : "";
    document.getElementById("m-ticker").value = isEdit ? tr.ticker : defaultTicker;
    document.getElementById("m-tf").value = isEdit ? (tr.tf || "1D") : (state.prefs.focusTf === "BEST" ? (defaultTicker && LIVE_MAP.has(defaultTicker) ? focusTfForRow(LIVE_MAP.get(defaultTicker), "BEST") : "1D") : state.prefs.focusTf);
    document.getElementById("m-side").value = isEdit ? (tr.side || "BUY") : "BUY";
    document.getElementById("m-edate").value = isEdit ? (tr.entryDate || todayStr()) : todayStr();
    const defPrice = isEdit ? tr.entryPrice : (defaultTicker ? (liveClose(defaultTicker) || "") : "");
    document.getElementById("m-eprice").value = defPrice;
    document.getElementById("m-qty").value = isEdit ? tr.qty : (defPrice ? Math.max(1, Math.floor(state.alloc / defPrice)) : 10);
    document.getElementById("m-sl").value = isEdit && tr.stopLoss != null ? tr.stopLoss : "";
    document.getElementById("m-tgt").value = isEdit && tr.targetPrice != null ? tr.targetPrice : "";
    document.getElementById("m-exited").checked = isEdit ? !!tr.isExited : false;
    document.getElementById("m-xsig").value = isEdit ? (tr.exitSignal || "SELL") : "SELL";
    document.getElementById("m-xdate").value = isEdit ? (tr.exitDate || todayStr()) : todayStr();
    document.getElementById("m-xprice").value = isEdit && tr.exitPrice != null ? tr.exitPrice : "";
    document.getElementById("m-charges").value = isEdit ? (tr.charges || 0) : 0;
    document.getElementById("m-notes").value = isEdit ? (tr.notes || "") : "";
    syncModalExitFields();
    document.getElementById("trade-modal").classList.add("open");
  }
  function syncModalExitFields() { const show = document.getElementById("m-exited").checked; document.querySelectorAll(".m-exit-field").forEach(el => el.style.opacity = show ? "1" : "0.4"); }
  function closeTradeModal() { document.getElementById("trade-modal").classList.remove("open"); }

  // ---------------- Event Wiring ----------------
  document.querySelectorAll("nav.tabs button").forEach(b => b.addEventListener("click", () => switchPage(b.dataset.page)));
  document.getElementById("sc-search").addEventListener("input", () => { state.sc.page = 1; renderScreener(); });
  document.getElementById("bt-search").addEventListener("input", () => { state.bt.page = 1; renderBacktest(); });
  document.getElementById("uni-search").addEventListener("input", () => { state.uni.page = 1; renderUniverse(); });
  document.getElementById("tr-search").addEventListener("input", renderTrades);
  document.getElementById("bt-alloc").addEventListener("input", e => { const v = parseFloat(e.target.value); if (!isNaN(v) && v > 0) { saveAlloc(v); renderBacktest(); } });

  // Live Score Threshold Steppers (Page 1)
  const bumpScore = (k, d) => { state.scoreCfg[k] = Math.min(5, Math.max(1, state.scoreCfg[k] + d)); saveScoreCfg(); state.sc.page = 1; renderScreener(); };
  document.getElementById("sc-buy-dec").addEventListener("click", () => bumpScore("minBuy", -1));
  document.getElementById("sc-buy-inc").addEventListener("click", () => bumpScore("minBuy", 1));
  document.getElementById("sc-sell-dec").addEventListener("click", () => bumpScore("minSell", -1));
  document.getElementById("sc-sell-inc").addEventListener("click", () => bumpScore("minSell", 1));
  document.getElementById("sc-score-reset").addEventListener("click", () => { state.scoreCfg = { minBuy: DEF_MIN_BUY, minSell: DEF_MIN_SELL }; saveScoreCfg(); renderScreener(); });

  // Guide Simulator sliders
  document.getElementById("gsim-mb").addEventListener("input", e => { state.guideSim.mb = parseInt(e.target.value, 10); renderGuideSim(); });
  document.getElementById("gsim-ms").addEventListener("input", e => { state.guideSim.ms = parseInt(e.target.value, 10); renderGuideSim(); });

  // Modals & Trade Journal actions
  document.getElementById("tr-add-btn").addEventListener("click", () => openTradeModal(null));
  document.getElementById("m-exited").addEventListener("change", syncModalExitFields);
  document.getElementById("m-cancel").addEventListener("click", closeTradeModal);
  document.getElementById("trade-modal").addEventListener("click", e => { if (e.target.id === "trade-modal") closeTradeModal(); });
  document.getElementById("bt-modal-close").addEventListener("click", () => { state.btModal = null; document.getElementById("bt-trades-modal").classList.remove("open"); });
  document.getElementById("bt-trades-modal").addEventListener("click", e => { if (e.target.id === "bt-trades-modal") { state.btModal = null; document.getElementById("bt-trades-modal").classList.remove("open"); } });
  document.getElementById("health-pill").addEventListener("click", openHealthModal);
  document.getElementById("health-modal-close").addEventListener("click", () => document.getElementById("health-modal").classList.remove("open"));
  document.getElementById("health-modal").addEventListener("click", e => { if (e.target.id === "health-modal") document.getElementById("health-modal").classList.remove("open"); });
  document.getElementById("health-copy-btn").addEventListener("click", () => {
    const h = computeHealthReport();
    const lines = [`Signal Diagnostics (${h.status.toUpperCase()})`, `Scan: ${META.updated_ist || "N/A"} IST | Market: ${h.market.label} | Backtest: ${META.bt_updated || "N/A"} IST`, ...h.issues.map(i => `- [${i.severity.toUpperCase()}] ${i.title}: ${i.detail} | Fix: ${i.fix}`)];
    if (navigator.clipboard) navigator.clipboard.writeText(lines.join("\n")).then(() => alert("Diagnostic report copied."));
  });
  document.getElementById("bt-edge-btn").addEventListener("click", () => { state.bt.edgeOnly = !state.bt.edgeOnly; state.bt.page = 1; renderBacktest(); });
  document.getElementById("sc-wl-export").addEventListener("click", () => {
    if (!state.watchlist.size) { alert("Star some stocks on Page 1 first!"); return; }
    const blob = new Blob([[...state.watchlist].sort().join("\n") + "\n"], { type: "text/plain" });
    const a = document.createElement("a"); a.href = URL.createObjectURL(blob); a.download = "watchlist.txt"; a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 500);
  });
  document.getElementById("sc-ind-refresh").addEventListener("click", refreshScreenerLiveQuotes);
  document.getElementById("br-conf-cancel").addEventListener("click", closeBrokerConfirm);
  document.getElementById("br-conf-submit").addEventListener("click", executePendingBrokerAction);
  document.getElementById("broker-confirm-modal").addEventListener("click", e => { if (e.target.id === "broker-confirm-modal") closeBrokerConfirm(); });

  // INDstocks Broker inputs (keep focus intact for text/number fields)
  document.addEventListener("input", e => {
    const inp = e.target.closest("[data-br-in]");
    if (!inp || inp.tagName === "SELECT") return;
    state.broker.order[inp.dataset.brIn] = inp.value;
    if (inp.dataset.brIn === "symbol") state.broker.order.securityId = "";
  });
  document.addEventListener("input", e => {
    if (e.target && e.target.id === "br-ord-sym") {
      state.broker.order.symbol = e.target.value;
      state.broker.order.securityId = "";
    }
  });
  document.addEventListener("change", e => {
    const sel = e.target.closest("select[data-br-in]");
    if (sel) {
      state.broker.order[sel.dataset.brIn] = sel.value;
      renderBrokerPage();
      return;
    }
    if (e.target && e.target.id === "br-dry-toggle") {
      state.broker.order.dryRun = !state.broker.liveEnabled || e.target.checked;
      renderBrokerPage();
    }
  });

  // Live Metal Planner inputs (no focus loss — updates dynamic containers only)
  document.addEventListener("input", e => {
    const inp = e.target.closest("[data-m-in]");
    if (!inp || inp.tagName === "SELECT") return;
    const [metal, field] = inp.dataset.mIn.split("|");
    state.metalsCfg[metal][field] = inp.value;
    saveMetalsCfg();
    updateMetalDynamic(metal);
  });
  document.addEventListener("change", e => {
    const sel = e.target.closest("select[data-m-in]");
    if (!sel) return;
    const [metal, field] = sel.dataset.mIn.split("|");
    state.metalsCfg[metal][field] = sel.value;
    saveMetalsCfg();
    updateMetalDynamic(metal);
  });

  document.getElementById("modal-form").addEventListener("submit", e => {
    e.preventDefault();
    const id = document.getElementById("m-id").value;
    let ticker = document.getElementById("m-ticker").value.trim().toUpperCase();
    if (ticker && !ticker.includes(".") && !ticker.startsWith("^")) ticker += ".NS";
    const exited = document.getElementById("m-exited").checked;
    const xpriceRaw = document.getElementById("m-xprice").value;
    const slRaw = document.getElementById("m-sl").value, tgtRaw = document.getElementById("m-tgt").value;
    const obj = {
      id: id || ("tr_" + Date.now().toString(36) + "_" + Math.random().toString(36).slice(2, 6)),
      ticker, tf: document.getElementById("m-tf").value,
      side: document.getElementById("m-side").value, entrySignal: document.getElementById("m-side").value,
      entryDate: document.getElementById("m-edate").value || todayStr(),
      entryPrice: Number(document.getElementById("m-eprice").value) || 0,
      qty: Math.max(1, parseInt(document.getElementById("m-qty").value, 10) || 1),
      stopLoss: slRaw !== "" ? Number(slRaw) : null,
      targetPrice: tgtRaw !== "" ? Number(tgtRaw) : null,
      isExited: exited, exitSignal: document.getElementById("m-xsig").value,
      exitDate: exited ? (document.getElementById("m-xdate").value || todayStr()) : "",
      exitPrice: exited ? (xpriceRaw !== "" ? Number(xpriceRaw) : (liveClose(ticker) || Number(document.getElementById("m-eprice").value))) : null,
      charges: Math.max(0, Number(document.getElementById("m-charges").value) || 0),
      notes: document.getElementById("m-notes").value.trim(), updatedAt: new Date().toISOString(),
    };
    const idx = state.trades.findIndex(t => t.id === obj.id);
    if (idx >= 0) { obj.createdAt = state.trades[idx].createdAt; state.trades[idx] = obj; }
    else { obj.createdAt = obj.updatedAt; state.trades.push(obj); }
    saveTrades(); closeTradeModal(); renderActivePage();
  });

  document.getElementById("tr-export-btn").addEventListener("click", () => {
    const payload = { version: 1, exportedAt: new Date().toISOString(), alloc: state.alloc, trades: state.trades };
    const blob = new Blob([JSON.stringify(payload, null, 2)], { type: "application/json" });
    const a = document.createElement("a"); a.href = URL.createObjectURL(blob); a.download = `signal-trades-${todayStr()}.json`; a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 500);
  });
  document.getElementById("tr-import-file").addEventListener("change", e => {
    const file = e.target.files && e.target.files[0]; if (!file) return;
    const reader = new FileReader();
    reader.onload = () => {
      try {
        const parsed = JSON.parse(String(reader.result));
        const incoming = Array.isArray(parsed) ? parsed : (Array.isArray(parsed.trades) ? parsed.trades : null);
        if (!incoming) throw new Error("Expected a trades JSON array or export file.");
        const merge = state.trades.length ? confirm("OK = MERGE with existing trades, Cancel = REPLACE all.") : false;
        if (merge) {
          const byId = new Map(state.trades.map(t => [t.id, t]));
          for (const t of incoming) { if (t && t.ticker) { const id = t.id || ("tr_" + Math.random().toString(36).slice(2)); byId.set(id, { ...t, id }); } }
          state.trades = [...byId.values()];
        } else state.trades = incoming.filter(t => t && t.ticker);
        if (parsed && parsed.alloc > 0) { saveAlloc(Number(parsed.alloc)); document.getElementById("bt-alloc").value = state.alloc; }
        saveTrades(); renderActivePage();
      } catch (err) { alert("Import failed: " + err.message); }
      e.target.value = "";
    };
    reader.readAsText(file);
  });
  document.getElementById("tr-clear-btn").addEventListener("click", () => {
    if (state.trades.length && confirm(`Delete all ${state.trades.length} logged trades?`)) { state.trades = []; saveTrades(); renderActivePage(); }
  });

  // Delegated clicks (all tile filters, cross-links, drilldowns, guide simulator)
  document.addEventListener("click", e => {
    const el = sel => e.target.closest(sel);
    let m;
    if ((m = el("[data-sc-cap]"))) { state.sc.cap = m.dataset.scCap; state.sc.page = 1; renderScreener(); return; }
    if ((m = el("[data-sc-tf]"))) { state.prefs.focusTf = m.dataset.scTf; savePrefs(); state.sc.page = 1; renderScreener(); return; }
    if ((m = el("[data-sc-sig]"))) { state.sc.sig = m.dataset.scSig; state.sc.page = 1; renderScreener(); return; }
    if ((m = el("[data-sc-chip]"))) { state.sc.sig = state.sc.sig === m.dataset.scChip ? "" : m.dataset.scChip; state.sc.page = 1; renderScreener(); return; }
    if ((m = el("[data-sc-view]"))) { state.prefs.viewMode = m.dataset.scView; savePrefs(); renderScreener(); return; }
    if ((m = el("[data-sc-size]"))) { state.sc.size = parseInt(m.dataset.scSize, 10) || 50; state.sc.page = 1; renderScreener(); return; }
    if ((m = el("[data-sc-sec]"))) { state.sc.sector = m.dataset.scSec; state.sc.page = 1; renderScreener(); return; }
    if ((m = el("[data-sc-breadth]"))) { state.prefs.focusTf = m.dataset.scBreadth; savePrefs(); state.sc.page = 1; renderScreener(); return; }

    if ((m = el("[data-wl-toggle]"))) { const tk = m.dataset.wlToggle; if (state.watchlist.has(tk)) state.watchlist.delete(tk); else state.watchlist.add(tk); saveWatchlist(); renderScreener(); return; }
    if ((m = el("[data-m-preset]"))) {
      const [metal, gStr] = m.dataset.mPreset.split("|");
      state.metalsCfg[metal].targetG = Number(gStr) || 1000;
      saveMetalsCfg();
      const inp = document.querySelector(`[data-m-in="${metal}|targetG"]`);
      if (inp) inp.value = state.metalsCfg[metal].targetG;
      updateMetalDynamic(metal);
      return;
    }
    if ((m = el("[data-m-newscat]"))) {
      const [metal, cat] = m.dataset.mNewscat.split("|");
      state.metalsNewsCat[metal] = cat;
      updateMetalDynamic(metal);
      return;
    }
    if ((m = el("[data-bt-cost]"))) { state.btSl.costPct = Number(m.dataset.btCost) || 0; saveBtSl(); renderBacktest(); return; }
    if ((m = el("[data-bt-sl]"))) { state.btSl.fixedSl = Number(m.dataset.btSl) || 0; saveBtSl(); renderBacktest(); return; }
    if ((m = el("[data-bt-hold]"))) { state.btSl.minHold = parseInt(m.dataset.btHold, 10) || 0; saveBtSl(); renderBacktest(); return; }
    if ((m = el("[data-bt-cd]"))) { state.btSl.cooldown = parseInt(m.dataset.btCd, 10) || 0; saveBtSl(); renderBacktest(); return; }
    if ((m = el("[data-bt-tf]"))) { state.bt.tf = m.dataset.btTf; state.bt.page = 1; renderBacktest(); return; }
    if ((m = el("[data-bt-cap]"))) { state.bt.cap = m.dataset.btCap; state.bt.page = 1; renderBacktest(); return; }
    if ((m = el("[data-bt-sort]"))) { state.bt.sort = m.dataset.btSort; state.bt.page = 1; renderBacktest(); return; }
    if ((m = el("[data-bt-size]"))) { state.bt.size = parseInt(m.dataset.btSize, 10) || 50; state.bt.page = 1; renderBacktest(); return; }
    if ((m = el("[data-bt-sec]"))) { state.bt.sector = state.bt.sector === m.dataset.btSec ? "" : m.dataset.btSec; state.bt.page = 1; renderBacktest(); return; }
    if ((m = el("[data-bt-card]"))) { state.bt.tf = state.bt.tf === m.dataset.btCard ? "BEST" : m.dataset.btCard; state.bt.page = 1; renderBacktest(); return; }

    if ((m = el("[data-uni-cap]"))) { state.uni.cap = m.dataset.uniCap; state.uni.page = 1; renderUniverse(); return; }
    if ((m = el("[data-uni-gate]"))) { state.uni.gate = m.dataset.uniGate; state.uni.page = 1; renderUniverse(); return; }
    if ((m = el("[data-uni-size]"))) { state.uni.size = parseInt(m.dataset.uniSize, 10) || 50; state.uni.page = 1; renderUniverse(); return; }
    if ((m = el("[data-uni-sec]"))) { state.uni.sector = m.dataset.uniSec; state.uni.page = 1; renderUniverse(); return; }

    if ((m = el("[data-tr-status]"))) { state.tr.status = m.dataset.trStatus; renderTrades(); return; }
    if ((m = el("[data-tr-tf]"))) { state.tr.tf = m.dataset.trTf; renderTrades(); return; }

    if ((m = el("[data-gsim-idx]"))) {
      const i = parseInt(m.dataset.gsimIdx, 10);
      const cur = state.guideSim.inds[i];
      state.guideSim.inds[i] = cur === "B" ? "N" : (cur === "N" ? "S" : "B");
      renderGuideSim(); return;
    }

    if ((m = el("[data-jump-broker]"))) {
      const [tk, side, tf] = m.dataset.jumpBroker.split("|");
      jumpToBroker(tk, side || "BUY", tf || "1D"); return;
    }
    if ((m = el("[data-br-authtab]"))) { state.broker.authTab = m.dataset.brAuthtab; renderBrokerPage(); return; }
    if ((m = el("[data-br-subtab]"))) {
      state.broker.subtab = m.dataset.brSubtab;
      renderBrokerPage(); return;
    }
    if ((m = el("[data-br-tradeseg]"))) {
      state.broker.tradeSegment = m.dataset.brTradeseg;
      brokerFetch(`/api/indstocks/trades?segment=${encodeURIComponent(state.broker.tradeSegment)}`)
        .then(r => { state.broker.trades = Array.isArray(r.data) ? r.data : []; renderBrokerPage(); })
        .catch(err => { state.broker.msg = { kind: "err", text: err.message }; renderBrokerPage(); });
      return;
    }
    if ((m = el("[data-br-side]"))) { state.broker.order.txnType = m.dataset.brSide; renderBrokerPage(); return; }
    if ((m = el("[data-br-pick]"))) {
      const [sym, secId, ex] = m.dataset.brPick.split("|");
      state.broker.order.symbol = sym;
      state.broker.order.securityId = secId;
      state.broker.order.exchange = ex || "NSE";
      state.broker.searchHits = [];
      fetchBrokerQuote(`${ex || "NSE"}_${secId}`);
      return;
    }
    if ((m = el("[data-br-prefill]"))) {
      const [sym, secId, side, ex, avg] = m.dataset.brPrefill.split("|");
      state.broker.order.symbol = sym;
      state.broker.order.securityId = secId;
      state.broker.order.txnType = side || "SELL";
      state.broker.order.exchange = ex || "NSE";
      state.broker.order.limitPrice = avg ? String(Number(Number(avg).toFixed(2))) : "";
      fetchBrokerQuote(`${ex || "NSE"}_${secId}`);
      return;
    }
    if ((m = el("[data-br-cancel]"))) {
      const [oid, seg] = m.dataset.brCancel.split("|");
      const dryRun = !state.broker.liveEnabled || state.broker.order.dryRun;
      openBrokerConfirm({
        label: `Cancel ${oid}`,
        endpoint: "/api/indstocks/order/cancel",
        summary: `Order ${oid} (${seg})`,
        payload: { order_id: oid, segment: seg, dry_run: dryRun },
      });
      return;
    }
    if (el("#br-tok-connect")) {
      const tokEl = document.getElementById("br-tok-in");
      const tok = tokEl ? tokEl.value.trim() : "";
      if (!tok) { state.broker.msg = { kind: "err", text: "Paste your daily INDstocks access token first." }; renderBrokerPage(); return; }
      brokerFetch("/api/indstocks/session", { method: "POST", body: JSON.stringify({ access_token: tok }) })
        .then(res => {
          state.broker.tokenConfigured = true;
          state.broker.tokenMask = res.token_mask || "";
          state.broker.profile = res.profile || null;
          state.broker.mode = "connected";
          state.broker.msg = { kind: "ok", text: "Connected to INDstocks (token stored in server RAM only)." };
          return refreshBrokerAll({ quiet: true });
        })
        .catch(err => { state.broker.msg = { kind: "err", text: err.message }; renderBrokerPage(); });
      return;
    }
    if (el("#br-totp-connect")) {
      const cid = (document.getElementById("br-totp-cid") || {}).value || "";
      const mpin = (document.getElementById("br-totp-mpin") || {}).value || "";
      const totp = (document.getElementById("br-totp-code") || {}).value || "";
      brokerFetch("/api/indstocks/token/totp", { method: "POST", body: JSON.stringify({ client_id: cid, mpin, totp }) })
        .then(res => {
          state.broker.tokenConfigured = true;
          state.broker.tokenMask = res.token_mask || "";
          state.broker.profile = res.profile || null;
          state.broker.mode = "connected";
          state.broker.msg = { kind: "ok", text: "Daily token generated via TOTP & connected." };
          return refreshBrokerAll({ quiet: true });
        })
        .catch(err => { state.broker.msg = { kind: "err", text: err.message }; renderBrokerPage(); });
      return;
    }
    if (el("#br-disconnect")) {
      brokerFetch("/api/indstocks/session", { method: "DELETE" })
        .then(() => {
          state.broker.tokenConfigured = false;
          state.broker.tokenMask = "";
          state.broker.mode = "offline";
          state.broker.profile = null;
          state.broker.funds = null;
          state.broker.holdings = [];
          state.broker.positions = [];
          state.broker.orders = [];
          state.broker.trades = [];
          state.broker.msg = { kind: "info", text: "Disconnected — token cleared from server RAM." };
          syncBrokerChrome();
          renderBrokerPage();
        });
      return;
    }
    if (el("#br-refresh-all")) { refreshBrokerAll({ quiet: false }); return; }
    if (el("#br-refresh-inst")) {
      state.broker.msg = { kind: "info", text: "Refreshing equity instruments CSV…" };
      renderBrokerPage();
      brokerFetch("/api/indstocks/instruments/refresh", { method: "POST", body: JSON.stringify({ source: "equity" }) })
        .then(r => { state.broker.msg = { kind: "ok", text: `Cached ${r.count} equity instruments.` }; renderBrokerPage(); })
        .catch(err => { state.broker.msg = { kind: "err", text: err.message }; renderBrokerPage(); });
      return;
    }
    if (el("#br-search-btn")) {
      const q = (document.getElementById("br-ord-sym") || {}).value || state.broker.order.symbol;
      state.broker.order.symbol = q;
      brokerFetch(`/api/indstocks/instruments/search?q=${encodeURIComponent(q)}&limit=15`)
        .then(r => { state.broker.searchHits = r.data || []; renderBrokerPage(); })
        .catch(err => { state.broker.msg = { kind: "err", text: err.message }; renderBrokerPage(); });
      return;
    }
    if (el("#br-quote-btn")) {
      const q = (document.getElementById("br-ord-sym") || {}).value || state.broker.order.symbol;
      state.broker.order.symbol = q;
      fetchBrokerQuote(q); return;
    }
    if (el("#br-margin-btn")) { checkBrokerMargin(); return; }
    if (el("#br-place-btn")) {
      const o = state.broker.order;
      const dryRun = !state.broker.liveEnabled || o.dryRun;
      const qty = Math.max(1, parseInt(o.qty, 10) || 0);
      const refPx = (state.broker.quote && Number(state.broker.quote.live_price)) || liveClose(o.symbol) || null;
      const payload = {
        txn_type: o.txnType,
        exchange: o.exchange,
        segment: o.segment,
        product: o.product,
        order_type: o.orderType,
        security_id: String(o.securityId || "").trim(),
        qty,
        remarks: o.remarks || "",
        dry_run: dryRun,
      };
      if (o.orderType === "LIMIT") payload.limit_price = Number(o.limitPrice) || 0;
      else if (refPx) payload.ref_price = refPx;
      openBrokerConfirm({
        label: `${o.txnType} ${qty} ${o.symbol || o.securityId}`,
        endpoint: "/api/indstocks/order",
        summary: `${o.txnType} ${qty} × ${o.symbol} (${o.exchange}/${o.product}/${o.orderType}${o.orderType === "LIMIT" ? " @ ₹" + num(payload.limit_price) : ""})`,
        payload,
      });
      return;
    }
    if ((m = el("[data-jump-bt]"))) {
      const [tk, tf] = m.dataset.jumpBt.split("|");
      document.getElementById("bt-search").value = tk;
      state.bt.sector = ""; state.bt.cap = ""; state.bt.edgeOnly = false;
      state.bt.tf = tf || "BEST"; state.bt.page = 1;
      switchPage("backtest"); return;
    }
    if ((m = el("[data-jump-sc]"))) {
      document.getElementById("sc-search").value = m.dataset.jumpSc;
      state.sc.sig = ""; state.sc.sector = ""; state.sc.cap = ""; state.sc.page = 1;
      state.expandedSc.add(m.dataset.jumpSc);
      switchPage("screener"); return;
    }
    if ((m = el("[data-pg]")) && !m.disabled) {
      const k = m.dataset.pg; state[k].page = parseInt(m.dataset.val, 10);
      if (k === "sc") renderScreener(); else if (k === "bt") renderBacktest(); else if (k === "uni") renderUniverse();
      return;
    }
    if ((m = el("[data-sc-sort]"))) {
      const k = m.dataset.scSort;
      state.sc.dir = state.sc.sort === k ? (state.sc.dir === "a" ? "d" : "a") : (k === "t" || k === "sig" ? "a" : "d");
      state.sc.sort = k; renderScreener(); return;
    }
    if ((m = el("[data-uni-sort]"))) {
      const k = m.dataset.uniSort;
      state.uni.dir = state.uni.sort === k ? (state.uni.dir === "a" ? "d" : "a") : (k === "t" || k === "n" || k === "sec" ? "a" : "d");
      state.uni.sort = k; renderUniverse(); return;
    }
    if ((m = el("[data-exp-sc]"))) { const t = m.dataset.expSc; if (state.expandedSc.has(t)) state.expandedSc.delete(t); else state.expandedSc.add(t); renderScreener(); return; }
    if ((m = el("[data-exp-bt]"))) { const k = m.dataset.expBt; if (state.expandedBt.has(k)) state.expandedBt.delete(k); else { state.expandedBt.add(k); ensureBtTradesLoaded(k.split("|")[0]); } renderBacktest(); return; }
    if ((m = el("[data-open-bt-tf]"))) { const p = m.dataset.openBtTf.split("|"); state.expandedBt.add(p.slice(2).join("|")); state.selectedBtTf[p.slice(2).join("|")] = p[1]; ensureBtTradesLoaded(p[0]); renderBacktest(); return; }
    if ((m = el("[data-select-bt-tf]"))) { const p = m.dataset.selectBtTf.split("|"), tfId = p.pop(), rk = p.join("|"); state.selectedBtTf[rk] = state.selectedBtTf[rk] === tfId ? null : tfId; if (state.selectedBtTf[rk]) ensureBtTradesLoaded(rk.split("|")[0]); renderBacktest(); return; }
    if ((m = el("[data-bttr-filter]"))) { const [tk, tf, f] = m.dataset.bttrFilter.split("|"); const ui = getBtTradeUi(tk, tf); ui.filter = f; ui.page = 1; renderBacktest(); return; }
    if ((m = el("[data-bttr-size]"))) { const [tk, tf, sz] = m.dataset.bttrSize.split("|"); const ui = getBtTradeUi(tk, tf); ui.size = parseInt(sz, 10) || 50; ui.page = 1; renderBacktest(); return; }
    if ((m = el("[data-bttr-sort]"))) { const [tk, tf, c] = m.dataset.bttrSort.split("|"); const ui = getBtTradeUi(tk, tf); ui.dir = ui.sort === c ? (ui.dir === "a" ? "d" : "a") : (c === "idx" || c === "inTs" || c === "outTs" ? "a" : "d"); ui.sort = c; renderBacktest(); return; }
    if ((m = el("[data-bttr-pg]")) && !m.disabled) { const [tk, tf, p] = m.dataset.bttrPg.split("|"); getBtTradeUi(tk, tf).page = parseInt(p, 10) || 1; renderBacktest(); return; }
    if ((m = el("[data-bttr-modal]"))) { const [tk, tf] = m.dataset.bttrModal.split("|"); state.btModal = { ticker: tk, tf }; document.getElementById("bt-modal-title").textContent = `Full Backtest Trade Log — ${tk} (${tf})`; document.getElementById("bt-modal-body").innerHTML = renderBtTradesPanel(tk, tf, true); document.getElementById("bt-trades-modal").classList.add("open"); return; }
    if ((m = el("[data-bttr-csv]"))) { const [tk, tf] = m.dataset.bttrCsv.split("|"); exportBtTradesCsv(tk, tf); return; }
    if ((m = el("[data-bttr-exp]"))) { const [tk, tf, i] = m.dataset.bttrExp.split("|"); const ui = getBtTradeUi(tk, tf), idx = parseInt(i, 10); if (ui.expRows.has(idx)) ui.expRows.delete(idx); else ui.expRows.add(idx); renderBacktest(); return; }
    if ((m = el("[data-new-trade]"))) { const tk = m.dataset.newTrade; const r = LIVE_MAP.get(tk); state.trades.push(newTradeObj(tk, r ? focusTfForRow(r, state.prefs.focusTf) : "1D", liveClose(tk))); state.expandedSc.add(tk); saveTrades(); renderScreener(); return; }
    if ((m = el("[data-edit-trade]"))) { const tr = state.trades.find(t => t.id === m.dataset.editTrade); if (tr) openTradeModal(tr); return; }
    if ((m = el("[data-del-trade]"))) { const tr = state.trades.find(t => t.id === m.dataset.delTrade); if (tr && confirm(`Delete trade for ${tr.ticker}?`)) { state.trades = state.trades.filter(t => t.id !== tr.id); saveTrades(); renderActivePage(); } return; }
  });

  document.addEventListener("change", e => {
    const tgl = e.target.closest("[data-tr-toggle]");
    if (tgl) {
      const tk = tgl.dataset.trToggle;
      if (tgl.checked) { const r = LIVE_MAP.get(tk); state.trades.push(newTradeObj(tk, r ? focusTfForRow(r, state.prefs.focusTf) : "1D", liveClose(tk))); state.expandedSc.add(tk); saveTrades(); }
      else {
        const active = state.trades.find(t => t.ticker === tk && !t.isExited);
        if (active && confirm(`Close active trade on ${tk} @ ₹${num(liveClose(tk))}?`)) {
          active.isExited = true; active.exitPrice = Number((liveClose(tk) ?? active.entryPrice).toFixed(2));
          active.exitDate = todayStr(); active.updatedAt = new Date().toISOString(); saveTrades();
        }
      }
      renderScreener(); return;
    }
    const fld = e.target.closest("[data-tf-id]");
    if (fld) {
      const tr = state.trades.find(t => t.id === fld.dataset.tfId); if (!tr) return;
      const k = fld.dataset.field;
      if (k === "isExited") { tr.isExited = fld.checked; if (tr.isExited && (tr.exitPrice == null || tr.exitPrice === "")) { tr.exitPrice = Number((liveClose(tr.ticker) ?? tr.entryPrice).toFixed(2)); tr.exitDate = tr.exitDate || todayStr(); } }
      else if (k === "_cap") { const v = Math.max(0, Number(fld.value) || 0); if (tr.entryPrice > 0) tr.qty = Math.max(1, Math.round(v / tr.entryPrice)); }
      else if (k === "stopLoss" || k === "targetPrice") tr[k] = fld.value !== "" ? Math.max(0, Number(fld.value) || 0) : null;
      else if (k === "entryPrice" || k === "exitPrice" || k === "charges") tr[k] = Math.max(0, Number(fld.value) || 0);
      else if (k === "qty") tr.qty = Math.max(1, parseInt(fld.value, 10) || 1);
      else tr[k] = fld.value;
      tr.updatedAt = new Date().toISOString(); saveTrades(); renderScreener();
    }
  });

  // Lazy-load bt_summary.json
  function loadBtSummary() {
    if (Object.keys(D.backtest || {}).length || !META.bt_summary_file) return;
    BT_SUMMARY_STATE.status = "loading";
    fetch(`${META.bt_summary_file}?_=${Date.now()}`)
      .then(res => { if (!res.ok) throw new Error(`HTTP ${res.status}`); return res.json(); })
      .then(j => { D.backtest = (j && j.backtest) || {}; META.bt_updated = (j && j.updated_ist) || ""; META.bt_health = (j && j.health) || null; BT_SUMMARY_STATE.status = "ok"; renderHealthHeader(); renderActivePage(); })
      .catch(err => { BT_SUMMARY_STATE.status = "error"; BT_SUMMARY_STATE.err = err.message || String(err); renderHealthHeader(); renderActivePage(); });
  }

  initSelectors();
  renderHealthHeader();
  loadBtSummary();
  probeBrokerServer();
  const h = (location.hash || "").replace("#", "");
  switchPage(["screener","backtest","universe","gold","broker","trades","guide","changelog"].includes(h) ? h : "screener");
})();
