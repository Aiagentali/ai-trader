'use strict';

function formatBytes(value) { return value == null ? '—' : `${Math.round(value / 1048576)} MiB`; }
function toModelIds(data) { return [...new Set((Array.isArray(data.models) ? data.models : []).map(m => typeof m === 'string' ? m : m.id).filter(m => typeof m === 'string'))]; }

const LOG_RANK = {DEBUG: 0, INFO: 1, WARN: 2, WARNING: 2, ERROR: 3, CRITICAL: 4};

function filterLogs(lines, mode) {
  if (!Array.isArray(lines)) return [];
  if (!mode || mode === 'all') return lines.slice();
  const min = LOG_RANK[String(mode).toUpperCase()];
  if (min === undefined) return lines.slice();
  return lines.filter(line => {
    const m = /"level"\s*:\s*"([A-Z]+)"/.exec(String(line));
    return m ? (LOG_RANK[m[1]] ?? 0) >= min : true;
  });
}

function renderSvgCurve(svgId, areaId, lineId, points, initialBalance = 0) {
  const svg = document.getElementById(svgId);
  const area = document.getElementById(areaId);
  const line = document.getElementById(lineId);
  if (!svg || !line || !points || points.length < 2) return false;

  const vals = points.map(p => typeof p === 'object' ? (p.balance ?? p.pnl ?? 0) : p);
  const min = Math.min(...vals);
  const max = Math.max(...vals);
  const range = (max - min) || 1.0;

  const vb = svg.getAttribute('viewBox') || '0 0 600 160';
  const vbParts = vb.split(/\s+/).map(Number);
  const W = vbParts[2] || 600, H = (vbParts[3] || 160) - 16, padY = 16;
  const stepX = (W - 16) / (vals.length - 1);

  const coords = vals.map((v, i) => {
    const x = Math.round(8 + i * stepX);
    const y = Math.round(H - padY - ((v - min) / range) * (H - 2 * padY));
    return [x, y];
  });

  const lineD = coords.reduce((acc, [x, y], i) => (i === 0 ? `M${x},${y}` : `${acc} L${x},${y}`), '');
  line.setAttribute('d', lineD);

  if (area) {
    const lastX = coords[coords.length - 1][0];
    const firstX = coords[0][0];
    area.setAttribute('d', `${lineD} L${lastX},${H} L${firstX},${H} Z`);
  }

  const finalVal = vals[vals.length - 1];
  const startVal = initialBalance > 0 ? initialBalance : vals[0];
  line.setAttribute('stroke', finalVal >= startVal ? '#4cc38a' : '#e5484d');
  return true;
}

function summariseDiagnostics(diag) {
  if (!diag || typeof diag !== 'object') return [];
  const rows = [];
  (diag.ai_by_model || []).forEach(m => {
    const failed = m.failed || 0;
    const calls = m.calls || 0;
    const pct = calls ? Math.round((failed / calls) * 100) : 0;
    rows.push({
      label: `مدل ${m.model}`,
      value: `${calls} فراخوانی · ${failed} خطا (${pct}٪)`,
      bad: failed > 0
    });
  });
  if (diag.ai_by_status) {
    const err = diag.ai_by_status.error || 0;
    rows.push({
      label: 'وضعیت درخواست‌ها',
      value: `موفق: ${diag.ai_by_status.ok || 0} · خطا: ${err}`,
      bad: err > 0
    });
  }
  if (diag.recovered) {
    rows.push({
      label: 'پوزیشن‌های بازیابی‌شده',
      value: `${diag.recovered.length} مورد`,
      bad: false
    });
  }
  if (diag.decisions_by_kind) {
    for (const [kind, count] of Object.entries(diag.decisions_by_kind)) {
      rows.push({
        label: `تصمیم ${kind}`,
        value: `${count} بار`,
        bad: kind === 'PARSE_ERROR'
      });
    }
  }
  return rows;
}

if (typeof module !== 'undefined') module.exports = {formatBytes, toModelIds, filterLogs, renderSvgCurve, summariseDiagnostics};

if (typeof document !== 'undefined') document.addEventListener('DOMContentLoaded', () => {
  const $ = id => document.getElementById(id);
  const setTxt = (id, val) => { const el = $(id); if (el && val !== undefined && val !== null) el.textContent = val; };
  const setCls = (id, cls) => { const el = $(id); if (el && cls !== undefined && cls !== null) el.className = cls; };
  let csrf = '', activeTab = 'monitor';
  let consecutiveNetErrors = 0;
  let cachedEquityPoints = [];
  let chartMode = 'pnl'; // 'pnl' | 'dd'
  let hoverIndex = -1;
  let cachedTheses = {};
  let selectedSymbol = null;
  let lastAlertedAiTs = null;
  let aiAlertMuted = false;

  function playAiAlertSound() {
    if (aiAlertMuted) return;
    try {
      const AudioCtx = window.AudioContext || window.webkitAudioContext;
      if (!AudioCtx) return;
      const ctx = new AudioCtx();
      [660, 880, 660].forEach((freq, idx) => {
        const osc = ctx.createOscillator();
        const gain = ctx.createGain();
        osc.type = 'sine';
        osc.frequency.value = freq;
        const start = ctx.currentTime + idx * 0.16;
        gain.gain.setValueAtTime(0.001, start);
        gain.gain.exponentialRampToValueAtTime(0.18, start + 0.02);
        gain.gain.exponentialRampToValueAtTime(0.001, start + 0.14);
        osc.connect(gain);
        gain.connect(ctx.destination);
        osc.start(start);
        osc.stop(start + 0.15);
      });
    } catch (_) {
      // Browser autoplay policy may require user interaction first
    }
  }

  const titles = {
    monitor: 'میز معاملات',
    settings: 'تنظیمات و هوش مصنوعی',
    backtest: 'بک‌تست و آموزش',
    debug: 'لاگ و عیب‌یابی'
  };

  function notice(text, error = false) {
    const n = $('notice');
    if (!n) return;
    n.hidden = !text;
    n.textContent = text;
    n.className = error ? 'error' : '';
  }

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = text;
    return node;
  }

  function bdi(text, cls) {
    const node = document.createElement('bdi');
    node.dir = 'ltr';
    if (cls) node.className = cls;
    node.textContent = text;
    return node;
  }

  async function api(path, body) {
    const headers = {};
    if (body !== undefined) {
      headers['Content-Type'] = 'application/json';
      if (csrf) headers['X-CSRF-Token'] = csrf;
    }
    const res = await fetch(path, {
      method: body === undefined ? 'GET' : 'POST',
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
      signal: AbortSignal.timeout(95000)
    });
    let data;
    try { data = await res.json(); } catch { throw new Error(`پاسخ سرور نامعتبر است (HTTP ${res.status})`); }
    if (!res.ok || data.ok === false) {
      throw new Error(data.error || data.message || `HTTP ${res.status}`);
    }
    return data;
  }

  // --- HiDPI Financial Canvas Chart ---
  function drawFinancialCanvas() {
    const canvas = $('equity-canvas');
    const wrap = $('equity-chart-wrap');
    const emptyMsg = $('chart-empty-msg');
    if (!canvas || !wrap) return false;

    const points = cachedEquityPoints;
    if (!Array.isArray(points) || points.length < 2) {
      if (emptyMsg) emptyMsg.hidden = false;
      const ctx = canvas.getContext('2d');
      if (ctx) ctx.clearRect(0, 0, canvas.width, canvas.height);
      return false;
    }
    if (emptyMsg) emptyMsg.hidden = true;

    const dpr = window.devicePixelRatio || 1;
    const rect = wrap.getBoundingClientRect();
    const W = Math.max(300, Math.round(rect.width));
    const H = Math.max(200, Math.round(rect.height));
    if (canvas.width !== W * dpr || canvas.height !== H * dpr) {
      canvas.width = W * dpr;
      canvas.height = H * dpr;
    }

    const ctx = canvas.getContext('2d');
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, W, H);

    const vals = points.map(p => {
      if (typeof p !== 'object') return Number(p || 0);
      return chartMode === 'dd' ? -Math.abs(Number(p.dd || 0)) : Number(p.balance ?? p.pnl ?? 0);
    });
    const minVal = Math.min(0, ...vals);
    const maxVal = Math.max(0, ...vals);
    const span = (maxVal - minVal) || 1.0;
    const padVal = span * 0.14;
    const yMin = minVal - padVal;
    const yMax = maxVal + padVal;
    const yRange = yMax - yMin;

    const padL = 16, padR = 64, padT = 18, padB = 26;
    const plotW = W - padL - padR;
    const plotH = H - padT - padB;
    const toY = v => padT + (1 - (v - yMin) / yRange) * plotH;
    const stepX = plotW / (vals.length - 1);
    const coords = vals.map((v, i) => [padL + i * stepX, toY(v)]);

    // Gridlines + Right Y-Axis ticks
    ctx.font = '11px "IBM Plex Mono", monospace';
    ctx.textAlign = 'left';
    ctx.textBaseline = 'middle';
    for (let i = 0; i <= 4; i++) {
      const val = yMin + (yRange * i) / 4;
      const y = Math.round(toY(val)) + 0.5;
      ctx.strokeStyle = 'rgba(237, 237, 237, 0.06)';
      ctx.lineWidth = 1;
      ctx.setLineDash([2, 3]);
      ctx.beginPath();
      ctx.moveTo(padL, y);
      ctx.lineTo(W - padR, y);
      ctx.stroke();
      ctx.setLineDash([]);

      ctx.fillStyle = '#85858b';
      ctx.fillText(`${val >= 0 ? '+' : ''}${val.toFixed(2)}`, W - padR + 8, y);
    }

    // Zero baseline
    const zy = Math.round(toY(0)) + 0.5;
    ctx.strokeStyle = 'rgba(237, 237, 237, 0.18)';
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(padL, zy);
    ctx.lineTo(W - padR, zy);
    ctx.stroke();

    // X-Axis time labels
    ctx.textAlign = 'center';
    ctx.fillStyle = '#85858b';
    const xTicks = [0, Math.floor((vals.length - 1) / 2), vals.length - 1];
    xTicks.forEach((idx, k) => {
      if (k === 1 && (idx === 0 || idx === vals.length - 1)) return;
      const pt = points[idx];
      const lbl = (typeof pt === 'object' && pt.ts) ? pt.ts.slice(5, 16) : `#${idx}`;
      ctx.textAlign = idx === 0 ? 'left' : (idx === vals.length - 1 ? 'right' : 'center');
      ctx.fillText(lbl, coords[idx][0], H - 10);
    });

    const finalVal = vals[vals.length - 1];
    const isGood = chartMode === 'pnl' && finalVal >= 0;
    const strokeCol = chartMode === 'dd' ? '#e5a93c' : (isGood ? '#4cc38a' : '#e5484d');
    const fillTop = chartMode === 'dd' ? 'rgba(229, 169, 60, 0.18)' : (isGood ? 'rgba(76, 195, 138, 0.18)' : 'rgba(229, 72, 77, 0.18)');
    const fillBot = 'rgba(15, 15, 16, 0.0)';

    // Area fill
    const grad = ctx.createLinearGradient(0, padT, 0, padT + plotH);
    grad.addColorStop(0, fillTop);
    grad.addColorStop(1, fillBot);
    ctx.fillStyle = grad;
    ctx.beginPath();
    ctx.moveTo(coords[0][0], zy);
    coords.forEach(([x, y]) => ctx.lineTo(x, y));
    ctx.lineTo(coords[coords.length - 1][0], zy);
    ctx.closePath();
    ctx.fill();

    // Main curve
    ctx.strokeStyle = strokeCol;
    ctx.lineWidth = 2;
    ctx.lineJoin = 'round';
    ctx.beginPath();
    coords.forEach(([x, y], i) => (i === 0 ? ctx.moveTo(x, y) : ctx.lineTo(x, y)));
    ctx.stroke();

    // Latest Value Pill on Right Y-Axis (TradingView style)
    const lastY = coords[coords.length - 1][1];
    const pillH = 20;
    ctx.fillStyle = strokeCol;
    ctx.beginPath();
    ctx.roundRect(W - padR + 4, lastY - pillH / 2, padR - 8, pillH, 4);
    ctx.fill();
    ctx.fillStyle = '#0f0f10';
    ctx.font = '600 11px "IBM Plex Mono", monospace';
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    ctx.fillText(`${finalVal >= 0 ? '+' : ''}${finalVal.toFixed(2)}`, W - padR / 2, lastY);

    // Data points
    if (coords.length <= 45) {
      coords.forEach(([x, y], idx) => {
        if (idx === 0) return;
        const pt = points[idx];
        const p = typeof pt === 'object' ? Number(pt.pnl || 0) : 0;
        ctx.fillStyle = chartMode === 'dd' ? '#e5a93c' : (p >= 0 ? '#4cc38a' : '#e5484d');
        ctx.beginPath();
        ctx.arc(x, y, idx === hoverIndex ? 4.5 : 2.5, 0, Math.PI * 2);
        ctx.fill();
      });
    }

    // Hover crosshair
    if (hoverIndex >= 0 && hoverIndex < coords.length) {
      const [hx, hy] = coords[hoverIndex];
      ctx.strokeStyle = 'rgba(237, 237, 237, 0.35)';
      ctx.lineWidth = 1;
      ctx.setLineDash([3, 3]);
      ctx.beginPath();
      ctx.moveTo(hx, padT);
      ctx.lineTo(hx, padT + plotH);
      ctx.moveTo(padL, hy);
      ctx.lineTo(W - padR, hy);
      ctx.stroke();
      ctx.setLineDash([]);
    }
    return true;
  }

  const chartWrap = $('equity-chart-wrap');
  chartWrap?.addEventListener('mousemove', evt => {
    const readout = $('chart-readout');
    if (!cachedEquityPoints.length || cachedEquityPoints.length < 2) return;
    const rect = chartWrap.getBoundingClientRect();
    const padL = 16, padR = 64;
    const plotW = Math.max(1, rect.width - padL - padR);
    const relX = Math.max(0, Math.min(plotW, evt.clientX - rect.left - padL));
    const idx = Math.round((relX / plotW) * (cachedEquityPoints.length - 1));
    hoverIndex = Math.max(0, Math.min(cachedEquityPoints.length - 1, idx));
    drawFinancialCanvas();

    if (readout) {
      const pt = cachedEquityPoints[hoverIndex];
      readout.hidden = false;
      if (typeof pt === 'object') {
        const balStr = `${pt.balance >= 0 ? '+' : ''}${Number(pt.balance || 0).toFixed(2)}$`;
        const pnlStr = `${pt.pnl >= 0 ? '+' : ''}${Number(pt.pnl || 0).toFixed(2)}$`;
        readout.textContent = pt.idx === 0
          ? 'Start: $0.00'
          : `#${pt.idx} ${pt.symbol} (${pt.direction}) | PnL: ${pnlStr} | Equity: ${balStr} | DD: -$${Number(pt.dd || 0).toFixed(2)}`;
      }
    }
  });
  chartWrap?.addEventListener('mouseleave', () => {
    hoverIndex = -1;
    const readout = $('chart-readout');
    if (readout) readout.hidden = true;
    drawFinancialCanvas();
  });
  window.addEventListener('resize', drawFinancialCanvas);

  $('chart-mode-pnl')?.addEventListener('click', () => {
    chartMode = 'pnl';
    $('chart-mode-pnl').classList.add('active');
    $('chart-mode-dd').classList.remove('active');
    drawFinancialCanvas();
  });
  $('chart-mode-dd')?.addEventListener('click', () => {
    chartMode = 'dd';
    $('chart-mode-dd').classList.add('active');
    $('chart-mode-pnl').classList.remove('active');
    drawFinancialCanvas();
  });

  // --- Navigation & Keyboard Shortcuts (1..4) ---
  function switchMainTab(tabId) {
    document.querySelectorAll('.nav-item').forEach(b => b.classList.toggle('active', b.dataset.tab === tabId));
    document.querySelectorAll('section.tab-pane').forEach(s => { s.hidden = (s.id !== tabId); });
    activeTab = tabId;
    const pageTitle = $('page-title');
    if (pageTitle) pageTitle.textContent = titles[tabId] || 'میز معاملات';
    if (tabId === 'monitor') {
      refresh();
      requestAnimationFrame(drawFinancialCanvas);
    }
    if (tabId === 'settings') loadSettings();
  }

  document.querySelectorAll('.nav-item').forEach(btn => {
    btn.addEventListener('click', () => switchMainTab(btn.dataset.tab));
  });

  document.addEventListener('keydown', evt => {
    if (['INPUT', 'SELECT', 'TEXTAREA'].includes(document.activeElement?.tagName)) return;
    if (evt.key === '1') switchMainTab('monitor');
    if (evt.key === '2') switchMainTab('settings');
    if (evt.key === '3') switchMainTab('backtest');
    if (evt.key === '4') switchMainTab('debug');
  });

  function switchDock(dockId) {
    document.querySelectorAll('.dock-tab').forEach(b => b.classList.toggle('active', b.dataset.dock === dockId));
    document.querySelectorAll('.dock-pane').forEach(p => { p.hidden = (p.id !== dockId); });
    const fBar = $('trades-filter-bar');
    if (fBar) fBar.hidden = (dockId !== 'dock-trades');
  }
  document.querySelectorAll('.dock-tab').forEach(btn => {
    btn.addEventListener('click', () => switchDock(btn.dataset.dock));
  });

  async function loadWeeklyReport(openDock = false) {
    try {
      const res = await api('/api/reports/weekly');
      setTxt('weekly-path-label', res.path || res.filename || 'reports/weekly.md');
      setTxt('weekly-md-preview', res.markdown || 'گزارش خالی است');
      if (openDock) {
        switchMainTab('monitor');
        switchDock('dock-weekly');
        notice(`گزارش هفتگی در ${res.filename} ذخیره و باز شد.`);
      }
    } catch (e) {
      notice(`خطا در تولید گزارش هفتگی: ${e.message}`, true);
    }
  }
  $('export-weekly-btn')?.addEventListener('click', () => loadWeeklyReport(true));
  $('refresh-weekly-btn')?.addEventListener('click', () => loadWeeklyReport(true));

  async function loadSettings() {
    try {
      const cfg = await api('/api/config/full');
      const trading = cfg.trading || {};
      const ai = cfg.decision_ai || {};
      const risk = cfg.risk || {};

      if ($('cfg-engine')) $('cfg-engine').value = trading.engine || 'quant';
      if ($('cfg-tf-mode')) $('cfg-tf-mode').value = trading.timeframe_mode || 'standard_m15';
      if ($('cfg-exec-type')) $('cfg-exec-type').value = trading.execution_type || 'market';
      if ($('cfg-use-mw')) $('cfg-use-mw').checked = trading.use_market_watch ?? true;
      if ($('cfg-crypto-enabled')) $('cfg-crypto-enabled').checked = trading.crypto_trading_enabled ?? true;
      if ($('cfg-vol-filter')) $('cfg-vol-filter').checked = trading.volume_filter?.enabled ?? true;
      if ($('cfg-session-filter')) $('cfg-session-filter').checked = trading.session_filter?.enabled ?? false;
      if ($('cfg-order-book')) $('cfg-order-book').checked = trading.check_order_book ?? true;

      if ($('cfg-min-rr')) $('cfg-min-rr').value = risk.min_rr ?? trading.min_rr ?? 1.5;
      if ($('cfg-adx-min')) $('cfg-adx-min').value = trading.adx_min ?? 18.0;
      if ($('cfg-risk-pct')) $('cfg-risk-pct').value = ((risk.max_risk_per_trade ?? 0.005) * 100).toFixed(2);
      if ($('cfg-micro-risk-pct')) $('cfg-micro-risk-pct').value = ((risk.max_small_account_risk_pct ?? 0.08) * 100).toFixed(1);
      if ($('cfg-max-open')) $('cfg-max-open').value = risk.max_open_positions ?? 5;
      if ($('cfg-max-corr')) $('cfg-max-corr').value = risk.max_correlated_exposure ?? 2;
      if ($('cfg-max-cons-loss')) $('cfg-max-cons-loss').value = risk.max_consecutive_losses ?? 3;
      if ($('cfg-max-dd')) $('cfg-max-dd').value = ((risk.max_drawdown ?? 0.10) * 100).toFixed(1);
      if ($('cfg-dd-baseline')) $('cfg-dd-baseline').value = risk.drawdown_baseline_equity ?? '';
      if ($('cfg-min-bal')) $('cfg-min-bal').value = risk.min_trading_balance ?? 12.0;

      if ($('cfg-ai-enabled')) $('cfg-ai-enabled').checked = ai.enabled ?? true;
      if ($('cfg-ai-model')) $('cfg-ai-model').value = ai.model || 'gemini-decision-1';
      if ($('cfg-ai-confidence')) $('cfg-ai-confidence').value = ai.min_confidence || 65;
    } catch (e) {
      console.error('Failed to load settings:', e);
    }
  }

  $('cfg-crypto-enabled')?.addEventListener('change', async () => {
    const enabled = $('cfg-crypto-enabled').checked;
    try {
      await api('/api/config/full', { trading: { crypto_trading_enabled: enabled } });
      notice(enabled ? 'ترید رمز ارزها (Crypto) روشن شد.' : 'ترید رمز ارزها (Crypto) خاموش شد.');
    } catch (e) {
      notice(e.message, true);
    }
  });

  function applyPreset(preset) {
    if ($('cfg-tf-mode')) $('cfg-tf-mode').value = preset.tf;
    if ($('cfg-min-rr')) $('cfg-min-rr').value = preset.min_rr;
    if ($('cfg-adx-min')) $('cfg-adx-min').value = preset.adx_min;
    if ($('cfg-risk-pct')) $('cfg-risk-pct').value = preset.risk_pct;
    if ($('cfg-micro-risk-pct')) $('cfg-micro-risk-pct').value = preset.micro_risk_pct;
    if ($('cfg-max-open')) $('cfg-max-open').value = preset.max_open;
    if ($('cfg-max-cons-loss')) $('cfg-max-cons-loss').value = preset.max_cons_loss;
    notice('پریست روی فرم اعمال شد — برای ثبت نهایی دکمه ذخیره را بزنید.');
  }

  $('preset-recommended-btn')?.addEventListener('click', () => applyPreset({
    tf: 'standard_m15', min_rr: 1.6, adx_min: 18, risk_pct: 0.5, micro_risk_pct: 8, max_open: 5, max_cons_loss: 3
  }));
  $('preset-small-btn')?.addEventListener('click', () => applyPreset({
    tf: 'standard_m15', min_rr: 1.5, adx_min: 17, risk_pct: 0.5, micro_risk_pct: 10, max_open: 4, max_cons_loss: 3
  }));
  $('preset-conservative-btn')?.addEventListener('click', () => applyPreset({
    tf: 'standard_m15', min_rr: 2.0, adx_min: 22, risk_pct: 0.5, micro_risk_pct: 6, max_open: 3, max_cons_loss: 2
  }));

  $('save-strategy-btn')?.addEventListener('click', async () => {
    const btn = $('save-strategy-btn');
    btn.disabled = true;
    notice('');
    try {
      const ddBaseRaw = $('cfg-dd-baseline')?.value?.trim();
      const ddBase = ddBaseRaw ? parseFloat(ddBaseRaw) : null;
      const minRr = parseFloat($('cfg-min-rr')?.value) || 1.5;
      const payload = {
        trading: {
          engine: $('cfg-engine').value,
          timeframe_mode: $('cfg-tf-mode')?.value || 'standard_m15',
          execution_type: $('cfg-exec-type').value,
          min_rr: minRr,
          adx_min: parseFloat($('cfg-adx-min')?.value) || 18.0,
          use_market_watch: $('cfg-use-mw').checked,
          crypto_trading_enabled: $('cfg-crypto-enabled')?.checked ?? true,
          check_order_book: $('cfg-order-book').checked,
          volume_filter: { enabled: $('cfg-vol-filter').checked, min_volume_ratio: 0.85 },
          session_filter: { enabled: $('cfg-session-filter').checked, allowed_sessions: ['london', 'new_york'], block_rollover: true }
        },
        risk: {
          min_rr: minRr,
          max_risk_per_trade: (parseFloat($('cfg-risk-pct')?.value) || 0.5) / 100.0,
          max_small_account_risk_pct: (parseFloat($('cfg-micro-risk-pct')?.value) || 8.0) / 100.0,
          max_open_positions: parseInt($('cfg-max-open')?.value, 10) || 5,
          max_correlated_exposure: parseInt($('cfg-max-corr')?.value, 10) || 2,
          max_consecutive_losses: parseInt($('cfg-max-cons-loss')?.value, 10) || 3,
          max_drawdown: (parseFloat($('cfg-max-dd')?.value) || 10.0) / 100.0,
          drawdown_baseline_equity: ddBase,
          min_trading_balance: parseFloat($('cfg-min-bal')?.value) || 12.0
        }
      };
      await api('/api/config/full', payload);
      notice('تنظیمات استراتژی و مدیریت ریسک ذخیره شد (بدون نیاز به ریستارت اعمال می‌شود).');
    } catch (e) {
      notice(e.message, true);
    } finally {
      btn.disabled = false;
    }
  });

  $('save-ai-btn')?.addEventListener('click', async () => {
    const btn = $('save-ai-btn');
    btn.disabled = true;
    notice('');
    try {
      const apiKey = $('cfg-api-key').value.trim();
      const payload = {
        decision_ai: {
          enabled: $('cfg-ai-enabled').checked,
          model: $('cfg-ai-model').value,
          min_confidence: parseInt($('cfg-ai-confidence').value, 10) || 65,
          fallback_on_error: false
        }
      };
      await api('/api/config/full', payload);
      if (apiKey) {
        await api('/api/settings', { api_key: apiKey });
      }
      notice('تنظیمات هوش مصنوعی ذخیره شد.');
      $('decision-ai-badge').textContent = $('cfg-ai-enabled').checked ? 'فعال' : 'غیرفعال';
    } catch (e) {
      notice(e.message, true);
    } finally {
      btn.disabled = false;
    }
  });

  const testAiBtn = $('test-ai');
  testAiBtn?.addEventListener('click', async () => {
    const out = $('ai-test-result');
    testAiBtn.disabled = true;
    out.textContent = 'در حال ارسال درخواست آزمایشی به سرور گوگل...';
    try {
      const res = await api('/api/ai/test', { model: $('cfg-ai-model').value });
      out.textContent = `پاسخ موفق دریافت شد (${res.latency_ms}ms)\n${res.content || JSON.stringify(res, null, 2)}`;
    } catch (e) {
      out.textContent = `خطا در برقراری ارتباط: ${e.message}`;
    } finally {
      testAiBtn.disabled = false;
    }
  });

  async function toggleTrader(action) {
    notice('');
    const btn = action === 'start' ? startBtn : stopBtn;
    if (btn) btn.disabled = true;
    try {
      if (action === 'start') {
        await api('/api/process/start', { mode: 'mt5' });
        notice('فرآیند تریدر روی متاتریدر ۵ شروع شد.');
      } else {
        await api('/api/process/stop', {});
        notice('فرآیند تریدر متوقف شد.');
      }
      await refresh();
    } catch (e) {
      const msg = e.message || '';
      if (msg.includes('not reachable') || msg.includes('terminal')) {
        notice('ترمینال MetaTrader 5 باز نیست. نرم‌افزار را باز کرده و وارد حساب شوید.', true);
      } else if (msg.includes('NOT a demo')) {
        notice('اکانت متاتریدر دمو نیست. ربات تنها روی حساب آزمایشی اجرا می‌شود.', true);
      } else {
        notice(`خطا در اجرای تریدر: ${msg}`, true);
      }
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  const startBtn = $('start-agent');
  const stopBtn = $('stop-agent');
  startBtn?.addEventListener('click', () => toggleTrader('start'));
  stopBtn?.addEventListener('click', () => toggleTrader('stop'));

  function getAssetLabel(sym, rawClass) {
    if (rawClass === 'crypto') return { label: 'CRYPTO', cls: 'crypto' };
    if (rawClass === 'metals') return { label: 'METAL', cls: 'metals' };
    if (rawClass === 'commodities') return { label: 'OIL', cls: 'commodities' };
    if (rawClass === 'indices') return { label: 'INDEX', cls: 'indices' };
    const s = (sym || '').toUpperCase();
    if (s.includes('BTC') || s.includes('ETH') || s.includes('SOL') || s.includes('BNB') || s.includes('XRP') || s.includes('CRYPTO')) {
      return { label: 'CRYPTO', cls: 'crypto' };
    }
    if (s.includes('XAU') || s.includes('GOLD')) return { label: 'GOLD', cls: 'metals' };
    if (s.includes('BRENT') || s.includes('OIL')) return { label: 'OIL', cls: 'commodities' };
    if (s.includes('US30') || s.includes('DJ')) return { label: 'INDEX', cls: 'indices' };
    return { label: 'FX', cls: 'forex' };
  }

  function formatFreshness(isoTs, marketOpen) {
    if (!marketOpen) return { text: 'تعطیلات', cls: 'closed' };
    if (!isoTs) return { text: 'بدون اسکن', cls: 'stale' };
    const dt = new Date(isoTs);
    if (Number.isNaN(dt.getTime())) return { text: 'نامشخص', cls: 'stale' };
    const diffMin = Math.max(0, Math.round((Date.now() - dt.getTime()) / 60000));
    if (diffMin <= 2) return { text: 'تازه', cls: 'fresh' };
    if (diffMin <= 20) return { text: `${diffMin} دقیقه پیش`, cls: 'fresh' };
    if (diffMin < 120) return { text: `${diffMin} دقیقه پیش`, cls: 'stale' };
    return { text: `${Math.round(diffMin / 60)} ساعت پیش`, cls: 'stale' };
  }

  function renderSymbolInspector(sym) {
    const box = $('symbol-inspector');
    if (!box) return;
    box.replaceChildren();
    const info = cachedTheses[sym];
    if (!info) {
      box.appendChild(el('div', 'inspector-placeholder', 'برای مشاهده وضعیت کندل، مراحل فیلتر و دلیل ورود روی یک نماد کلیک کنید'));
      return;
    }

    const head = el('div', 'inspector-head');
    const title = el('strong');
    title.appendChild(bdi(`${sym} (${info.entry_tf || 'M15'})`));
    const candleStr = info.candle_time ? info.candle_time.replace('T', ' ').slice(5, 16) : 'N/A';
    const fresh = formatFreshness(info.analyzed_at || info.ts, info.market_open !== false);
    const meta = el('span', `freshness-pill ${fresh.cls}`, `کندل ${candleStr} (${fresh.text})`);
    head.append(title, meta);
    box.appendChild(head);

    const wrap = el('div', 'stage-pills');
    const stages = Array.isArray(info.pipeline_stages) ? info.pipeline_stages : [];
    stages.forEach(st => {
      const icon = st.status === 'pass' ? '✓' : (st.status === 'fail' ? '✗' : (st.status === 'wait' ? '◷' : '·'));
      wrap.appendChild(el('span', `stage-pill ${st.status || ''}`, `${st.label} ${icon}${st.detail ? ' ' + st.detail : ''}`));
    });
    box.appendChild(wrap);

    const reason = el('div', '', info.persian_desc || info.thesis || 'در حال پایش');
    reason.style.marginTop = '8px';
    box.appendChild(reason);
  }

  function renderPipelineAudit(theses) {
    cachedTheses = theses || {};
    const root = $('pipeline-audit-table');
    if (!root) return;
    root.replaceChildren();
    const entries = Object.entries(cachedTheses);
    if (!entries.length) {
      root.appendChild(el('div', 'empty', 'هنوز نمادی اسکن نشده است'));
      return;
    }

    if (!selectedSymbol || !cachedTheses[selectedSymbol]) {
      selectedSymbol = entries[0][0];
    }

    const t = document.createElement('table');
    const thead = document.createElement('thead');
    const htr = document.createElement('tr');
    ['نماد', 'تازگی کندل', 'وضعیت فیلتر'].forEach(h => {
      const th = document.createElement('th');
      th.textContent = h;
      htr.appendChild(th);
    });
    thead.appendChild(htr);
    t.appendChild(thead);

    const tbody = document.createElement('tbody');
    for (const [sym, info] of entries) {
      const tr = document.createElement('tr');
      tr.className = 'watchlist-row' + (sym === selectedSymbol ? ' selected' : '');
      tr.addEventListener('click', () => {
        selectedSymbol = sym;
        renderPipelineAudit(cachedTheses);
      });

      const tdSym = el('td');
      const asset = getAssetLabel(sym, info.is_crypto ? 'crypto' : '');
      tdSym.appendChild(el('span', `asset-pill ${asset.cls}`, asset.label));
      const symStrong = el('strong');
      symStrong.appendChild(bdi(sym));
      tdSym.appendChild(symStrong);
      tr.appendChild(tdSym);

      const tdTime = el('td');
      const fresh = formatFreshness(info.analyzed_at || info.ts, info.market_open !== false);
      const candleShort = info.candle_time ? info.candle_time.slice(11, 16) : '';
      tdTime.appendChild(el('span', `freshness-pill ${fresh.cls}`, `${fresh.text}${candleShort ? ' ' + candleShort : ''}`));
      tr.appendChild(tdTime);

      const tdCat = el('td');
      const stages = Array.isArray(info.pipeline_stages) ? info.pipeline_stages : [];
      const failed = stages.find(s => s.status === 'fail');
      const wait = stages.find(s => s.status === 'wait');
      let summaryBadge = info.persian_category || 'پایش';
      let cls = 'stage-pill';
      if (info.bias === 'BUY' || info.bias === 'SELL') {
        summaryBadge = `${info.bias} ✓`;
        cls += ' pass';
      } else if (failed) {
        summaryBadge = `${failed.label} ✗`;
        cls += ' fail';
      } else if (wait) {
        summaryBadge = `${wait.label} ◷`;
        cls += ' wait';
      }
      tdCat.appendChild(el('span', cls, summaryBadge));
      tr.appendChild(tdCat);

      tbody.appendChild(tr);
    }
    t.appendChild(tbody);
    root.appendChild(t);
    renderSymbolInspector(selectedSymbol);
  }

  function renderPositions(rows) {
    const root = $('positions');
    if (!root) return;
    root.replaceChildren();
    const countBadge = $('pos-count-badge');
    if (countBadge) countBadge.textContent = String((rows || []).length);
    if (!rows || !rows.length) {
      root.appendChild(el('div', 'empty', 'هیچ پوزیشن بازی وجود ندارد'));
      return;
    }
    const t = document.createElement('table');
    const thead = document.createElement('thead');
    const headerTr = document.createElement('tr');
    ['تیکت', 'نماد', 'جهت', 'حجم', 'ورود', 'حد ضرر / سود', 'سود / زیان'].forEach(h => {
      const th = document.createElement('th');
      th.textContent = h;
      headerTr.appendChild(th);
    });
    thead.appendChild(headerTr);
    t.appendChild(thead);

    const b = document.createElement('tbody');
    rows.forEach(r => {
      const tr = document.createElement('tr');
      tr.appendChild(el('td', 'num', String(r.ticket || 'N/A')));
      const tdSym = el('td');
      tdSym.appendChild(bdi(r.symbol));
      tr.appendChild(tdSym);
      const tdDir = el('td');
      tdDir.appendChild(el('span', r.direction === 'BUY' ? 'pill-buy' : 'pill-sell', r.direction || 'N/A'));
      tr.appendChild(tdDir);
      tr.appendChild(el('td', 'num', String(r.volume)));
      tr.appendChild(el('td', 'num', String(r.entry_price || 'N/A')));
      tr.appendChild(el('td', 'num', `${r.stop_loss || 'N/A'} / ${r.take_profit || 'N/A'}`));
      const pnl = Number(r.profit_loss || 0);
      const isOpenTrade = r.status === 'open' || r.profit_loss == null;
      const tdPnl = el('td', isOpenTrade ? 'num' : (pnl >= 0 ? 'pill-win num' : 'pill-loss num'));
      tdPnl.appendChild(isOpenTrade ? el('span', 'meta-text', 'جاری') : bdi(`${pnl >= 0 ? '+' : ''}$${pnl.toFixed(2)}`));
      tr.appendChild(tdPnl);
      b.appendChild(tr);
    });
    t.appendChild(b);
    root.appendChild(t);
  }

  function updateBacktestSymbols(symbols) {
    const sel = $('bt-symbol');
    if (!sel || !Array.isArray(symbols) || !symbols.length) return;
    const existing = Array.from(sel.options).map(o => o.value);
    const isSame = existing.length === symbols.length && existing.every((v, i) => v === symbols[i]);
    if (isSame) return;
    const curVal = sel.value;
    sel.replaceChildren();
    symbols.forEach(s => {
      const opt = document.createElement('option');
      opt.value = s;
      opt.textContent = s;
      sel.appendChild(opt);
    });
    if (symbols.includes(curVal)) sel.value = curVal;
  }

  function renderBacktestTrades(trades) {
    const card = $('bt-trades-card');
    const view = $('bt-trades-view');
    const badge = $('bt-trades-badge');
    if (!card || !view) return;
    card.hidden = false;
    if (!trades || !trades.length) {
      if (badge) badge.textContent = '0';
      view.replaceChildren(el('div', 'empty', 'در این بازه تاریخی معامله‌ای صادر نشد'));
      return;
    }
    if (badge) badge.textContent = `${trades.length} معامله`;
    view.replaceChildren();

    const t = document.createElement('table');
    const thead = document.createElement('thead');
    const headerTr = document.createElement('tr');
    ['#', 'جهت', 'ورود', 'خروج', 'قیمت ورود', 'قیمت خروج', 'حجم', 'سود / زیان', 'نتیجه'].forEach(h => {
      const th = document.createElement('th');
      th.textContent = h;
      headerTr.appendChild(th);
    });
    thead.appendChild(headerTr);
    t.appendChild(thead);

    const b = document.createElement('tbody');
    trades.slice().reverse().forEach((trData, idx) => {
      const tr = document.createElement('tr');
      tr.appendChild(el('td', 'num', String(trades.length - idx)));
      const tdDir = el('td');
      tdDir.appendChild(el('span', trData.direction === 'BUY' ? 'pill-buy' : 'pill-sell', trData.direction));
      tr.appendChild(tdDir);
      tr.appendChild(el('td', 'num', (trData.entry_time || '').replace('T', ' ').substring(5, 16)));
      tr.appendChild(el('td', 'num', (trData.exit_time || '').replace('T', ' ').substring(5, 16)));
      tr.appendChild(el('td', 'num', String(trData.entry_price)));
      tr.appendChild(el('td', 'num', String(trData.exit_price)));
      tr.appendChild(el('td', 'num', String(trData.lots)));
      const pnl = Number(trData.pnl || 0);
      const isOpenTrade = r.status === 'open' || r.profit_loss == null;
      const tdPnl = el('td', isOpenTrade ? 'num' : (pnl >= 0 ? 'pill-win num' : 'pill-loss num'));
      tdPnl.appendChild(isOpenTrade ? el('span', 'meta-text', 'جاری') : bdi(`${pnl >= 0 ? '+' : ''}$${pnl.toFixed(2)}`));
      tr.appendChild(tdPnl);
      const tdOutcome = el('td');
      tdOutcome.appendChild(el('span', trData.outcome === 'WIN' ? 'pill-win' : 'pill-loss', trData.outcome === 'WIN' ? 'برد' : 'باخت'));
      tr.appendChild(tdOutcome);
      b.appendChild(tr);
    });
    t.appendChild(b);
    view.appendChild(t);
  }

  let activeTradeFilter = 'all';
  let cachedTrades = [];

  function setTradeFilter(filter) {
    activeTradeFilter = filter;
    document.querySelectorAll('.trade-tab-btn').forEach(btn => {
      btn.classList.toggle('active', btn.dataset.filter === filter);
    });
    renderTrades(cachedTrades);
  }

  $('filter-all-btn')?.addEventListener('click', () => setTradeFilter('all'));
  $('filter-crypto-btn')?.addEventListener('click', () => setTradeFilter('crypto'));
  $('filter-tradfi-btn')?.addEventListener('click', () => setTradeFilter('tradfi'));

  function renderTrades(rows) {
    cachedTrades = rows || [];
    const root = $('trades');
    if (!root) return;

    const cryptoTrades = cachedTrades.filter(r => (r.asset_class === 'crypto' || /BTC|ETH|SOL|BNB|LTC|XRP/i.test(r.symbol || '')));
    const tradfiTrades = cachedTrades.filter(r => !(r.asset_class === 'crypto' || /BTC|ETH|SOL|BNB|LTC|XRP/i.test(r.symbol || '')));

    if ($('count-all')) $('count-all').textContent = String(cachedTrades.length);
    if ($('count-crypto')) $('count-crypto').textContent = String(cryptoTrades.length);
    if ($('count-tradfi')) $('count-tradfi').textContent = String(tradfiTrades.length);

    let displayRows = cachedTrades;
    if (activeTradeFilter === 'crypto') displayRows = cryptoTrades;
    else if (activeTradeFilter === 'tradfi') displayRows = tradfiTrades;

    root.replaceChildren();
    if (!displayRows || !displayRows.length) {
      const msg = activeTradeFilter === 'crypto'
        ? 'هنوز معامله‌ای در بازار کریپتو ثبت نشده است'
        : 'معامله‌ای در این دسته‌بندی وجود ندارد';
      root.appendChild(el('div', 'empty', msg));
      return;
    }

    const t = document.createElement('table');
    const thead = document.createElement('thead');
    const headerTr = document.createElement('tr');
    ['نماد', 'جهت / حجم', 'ورود / خروج', 'Quant / Gemini', 'سود / زیان', 'دلیل ورود و تحلیل'].forEach(h => {
      const th = document.createElement('th');
      th.textContent = h;
      headerTr.appendChild(th);
    });
    thead.appendChild(headerTr);
    t.appendChild(thead);

    const b = document.createElement('tbody');
    displayRows.slice(0, 40).forEach(r => {
      const pnl = Number(r.profit_loss || 0);
      const tr = document.createElement('tr');

      const tdSym = el('td');
      const asset = getAssetLabel(r.symbol, r.asset_class);
      tdSym.appendChild(el('span', `asset-pill ${asset.cls}`, asset.label));
      const symBdi = bdi(r.symbol);
      symBdi.style.fontWeight = '500';
      tdSym.appendChild(symBdi);
      tr.appendChild(tdSym);

      const tdDir = el('td');
      tdDir.appendChild(el('span', r.direction === 'BUY' ? 'pill-buy' : 'pill-sell', r.direction || 'N/A'));
      tdDir.appendChild(el('span', 'num', ` ${r.position_size || 0.01}`));
      tr.appendChild(tdDir);

      const entryVal = r.entry != null ? String(r.entry) : (r.entry_price != null ? String(r.entry_price) : 'N/A');
      const exitVal = r.exit_price != null ? String(r.exit_price) : 'باز';
      const tdPrices = el('td', 'num');
      tdPrices.appendChild(bdi(`${entryVal} / ${exitVal}`));
      tr.appendChild(tdPrices);

      const qConf = r.ai_confidence != null ? `${r.ai_confidence}%` : '-';
      const gProb = r.gemini_prob != null ? `${r.gemini_prob}%` : '-';
      tr.appendChild(el('td', 'num', `${qConf} / ${gProb}`));

      const isOpenTrade = r.status === 'open' || r.profit_loss == null;
      const tdPnl = el('td', isOpenTrade ? 'num' : (pnl >= 0 ? 'pill-win num' : 'pill-loss num'));
      tdPnl.appendChild(isOpenTrade ? el('span', 'meta-text', 'جاری') : bdi(`${pnl >= 0 ? '+' : ''}$${pnl.toFixed(2)}`));
      tr.appendChild(tdPnl);

      const tdReason = el('td', 'reason-cell');
      const reasonTxt = r.setup || r.thesis || 'Quant Setup';
      tdReason.appendChild(el('div', '', reasonTxt.slice(0, 90)));
      if (pnl < 0 && r.review_text) {
        tdReason.appendChild(el('span', 'loss-reason-note', r.review_text));
      }
      tr.appendChild(tdReason);

      b.appendChild(tr);
    });
    t.appendChild(b);
    root.appendChild(t);
  }

  function renderLossAudits(lossAudits, learnedProfiles) {
    const root = $('loss-audits-view');
    const badge = $('loss-audit-badge');
    if (!root) return;
    root.replaceChildren();
    const audits = Array.isArray(lossAudits) ? lossAudits : [];
    const learnedEntries = Object.entries(learnedProfiles || {}).filter(([, v]) => v && v.last_lesson);

    if (badge) badge.textContent = String(audits.length);
    if (!audits.length && !learnedEntries.length) {
      root.appendChild(el('div', 'empty', 'تاکنون معامله زیان‌دهی ثبت نشده است'));
      return;
    }

    const t = document.createElement('table');
    const thead = document.createElement('thead');
    const htr = document.createElement('tr');
    ['نماد', 'زمان خروج', 'زیان', 'دسته‌بندی', 'کالبدشکافی و درس آموخته'].forEach(h => {
      const th = document.createElement('th');
      th.textContent = h;
      htr.appendChild(th);
    });
    thead.appendChild(htr);
    t.appendChild(thead);

    const tbody = document.createElement('tbody');
    audits.forEach(a => {
      const tr = document.createElement('tr');
      const tdSym = el('td');
      tdSym.appendChild(bdi(a.symbol || 'N/A'));
      tr.appendChild(tdSym);
      tr.appendChild(el('td', 'num', (a.exit_ts || '').replace('T', ' ').slice(5, 16) || 'N/A'));
      const tdLoss = el('td', 'pill-loss num');
      tdLoss.appendChild(bdi(`$${Number(a.profit_loss || 0).toFixed(2)}`));
      tr.appendChild(tdLoss);
      tr.appendChild(el('td', 'num', a.classification || 'LOSS_CLOSED'));
      tr.appendChild(el('td', 'reason-cell', a.review || 'بررسی خودکار ثبت نشده؛ در حال پایش الگوی بعدی'));
      tbody.appendChild(tr);
    });

    learnedEntries.forEach(([sym, prof]) => {
      const tr = document.createElement('tr');
      tr.appendChild(el('td', 'num', sym));
      tr.appendChild(el('td', '', 'تنظیم تطبیقی'));
      tr.appendChild(el('td', 'num', `ADX>=${prof.params?.adx_min || 18}`));
      tr.appendChild(el('td', 'num', 'SELF_LEARNED'));
      tr.appendChild(el('td', 'reason-cell', prof.last_lesson));
      tbody.appendChild(tr);
    });

    t.appendChild(tbody);
    root.appendChild(t);
  }

  async function refresh() {
    try {
      if (!csrf) {
        const sess = await api('/api/session');
        csrf = sess.csrf_token;
      }

      const [overview, proc, perf, pos, trades, theses] = await Promise.all([
        api('/api/overview').catch(() => ({})),
        api('/api/process').catch(() => ({ state: 'UNKNOWN' })),
        api('/api/performance').catch(() => ({})),
        api('/api/positions').catch(() => []),
        api('/api/trades').catch(() => []),
        api('/api/thesis').catch(() => ({}))
      ]);

      consecutiveNetErrors = 0;

      const isRunning = Boolean(proc.running || proc.state === 'RUNNING');
      setTxt('process-state', isRunning ? 'فعال' : 'متوقف');
      setCls('process-state', `stat-val ${isRunning ? 'good' : 'bad'}`);
      const dot = $('terminal-dot');
      if (dot) dot.className = `status-dot ${isRunning ? 'online' : ''}`;
      const startEl = $('start-agent');
      const stopEl = $('stop-agent');
      if (startEl) startEl.disabled = isRunning;
      if (stopEl) stopEl.disabled = !isRunning;
      setTxt('connection', isRunning ? 'متصل' : 'آماده');
      setCls('connection', `meta-status ${isRunning ? 'good' : ''}`);

      const dbAlert = $('db-alert');
      if (dbAlert) {
        if (overview.database_broken) {
          dbAlert.hidden = false;
          dbAlert.textContent = 'پایگاه داده قفل یا معیوب است. برای بازیابی اجرا کنید: python recover_db.py';
        } else {
          dbAlert.hidden = true;
        }
      }

      const aiAlert = $('ai-alert');
      const aiSt = overview.ai_status;
      if (aiAlert) {
        if (aiSt && aiSt.healthy === false) {
          aiAlert.hidden = false;
          aiAlert.replaceChildren();
          const msg = el('strong', '', `هشدار فوری Gemini AI (${aiSt.model || 'decision-1'}): ارتباط با هوش مصنوعی قطع یا با خطا مواجه شده و باز شدن معامله جدید متوقف است. `);
          const btnTest = el('button', 'btn btn-sm btn-ghost', 'بررسی در تنظیمات AI');
          btnTest.type = 'button';
          btnTest.addEventListener('click', () => switchMainTab('settings'));
          const btnMute = el('button', 'btn btn-sm btn-ghost', aiAlertMuted ? 'صدا خاموش' : 'بی‌صدا');
          btnMute.type = 'button';
          btnMute.addEventListener('click', () => { aiAlertMuted = !aiAlertMuted; btnMute.textContent = aiAlertMuted ? 'صدا خاموش' : 'بی‌صدا'; });
          aiAlert.append(msg, btnTest, ' ', btnMute);
          if (aiSt.last_error_ts && aiSt.last_error_ts !== lastAlertedAiTs) {
            lastAlertedAiTs = aiSt.last_error_ts;
            playAiAlertSound();
          }
        } else {
          aiAlert.hidden = true;
        }
      }

      const acc = overview.account || {};
      const bal = Number(acc.balance ?? 30.0);
      if (acc.balance != null) {
        setTxt('live-balance', `$${acc.balance.toFixed(2)}`);
        setTxt('live-equity', `Eq: $${acc.equity?.toFixed(2) || acc.balance.toFixed(2)}`);
        setTxt('sidebar-account-desc', `سرور ${acc.server || 'MT5'} · لاگین ${acc.login || 'N/A'}`);
        setTxt('mt5-status', 'متصل');
      } else {
        setTxt('live-balance', `$${bal.toFixed(2)}`);
        setTxt('live-equity', `Eq: $${bal.toFixed(2)}`);
      }

      const todayPnl = Number(overview.today_pnl != null ? overview.today_pnl : 0);
      const todayPct = Number(overview.today_pnl_percent != null ? overview.today_pnl_percent : (bal > 0 ? (todayPnl / bal * 100) : 0));
      setTxt('today-pnl', `${todayPnl >= 0 ? '+' : '-'}$${Math.abs(todayPnl).toFixed(2)}`);
      setCls('today-pnl', todayPnl >= 0 ? 'good' : 'bad');
      setTxt('today-pnl-pct', `${todayPct >= 0 ? '+' : ''}${todayPct.toFixed(2)}%`);
      setCls('today-pnl-pct', todayPnl >= 0 ? 'good' : 'bad');

      const totalPnl = Number(overview.total_pnl != null ? overview.total_pnl : 0);
      const totalPct = Number(overview.total_pnl_percent != null ? overview.total_pnl_percent : (totalPnl / 30.0 * 100));
      setTxt('total-pnl', `${totalPnl >= 0 ? '+' : '-'}$${Math.abs(totalPnl).toFixed(2)}`);
      setCls('total-pnl', totalPnl >= 0 ? 'good' : 'bad');
      setTxt('total-pnl-pct', `${totalPct >= 0 ? '+' : ''}${totalPct.toFixed(1)}%`);
      setCls('total-pnl-pct', totalPnl >= 0 ? 'good' : 'bad');

      setTxt('open-pos', String((pos || []).length));

      const sum = perf.summary || {};
      const totalTrades = Number(sum.total_trades || (trades || []).length);
      const winRate = Number(sum.win_rate || 0);
      setTxt('kpi-winrate', totalTrades ? `${winRate.toFixed(1)}%` : 'N/A');
      setTxt('winrate-badge', `نرخ برد: ${totalTrades ? winRate.toFixed(0) + '%' : '0%'}`);
      setTxt('kpi-pf', totalTrades && sum.profit_factor != null ? (sum.profit_factor >= 99 ? 'Max' : Number(sum.profit_factor).toFixed(2)) : 'N/A');
      setTxt('kpi-sharpe', totalTrades >= 2 && sum.sharpe_ratio != null ? Number(sum.sharpe_ratio).toFixed(2) : 'N/A');
      setTxt('kpi-exp', totalTrades && sum.expectancy != null ? `${sum.expectancy >= 0 ? '+' : '-'}$${Math.abs(Number(sum.expectancy)).toFixed(2)}` : '$0.00');
      setTxt('kpi-dd', totalTrades && sum.max_drawdown != null ? `$${Number(sum.max_drawdown).toFixed(2)} (${sum.max_drawdown_pct || 0}%)` : '$0.00');

      const cStats = sum.crypto_stats || {};
      const tStats = sum.tradfi_stats || {};
      const cPnl = Number(cStats.total_pnl || 0);
      const tPnl = Number(tStats.total_pnl != null ? tStats.total_pnl : totalPnl);

      setTxt('crypto-pnl', `${cPnl >= 0 ? '+' : '-'}$${Math.abs(cPnl).toFixed(2)}`);
      setCls('crypto-pnl', cPnl > 0 ? 'good' : (cPnl < 0 ? 'bad' : ''));
      setTxt('crypto-meta', `${cStats.trades || 0} معامله · ${cStats.trades ? cStats.win_rate + '%' : 'N/A'}`);

      setTxt('tradfi-pnl', `${tPnl >= 0 ? '+' : '-'}$${Math.abs(tPnl).toFixed(2)}`);
      setCls('tradfi-pnl', tPnl >= 0 ? 'good' : 'bad');
      setTxt('tradfi-meta', `${tStats.trades != null ? tStats.trades : totalTrades} معامله · ${tStats.trades ? tStats.win_rate + '%' : (totalTrades ? winRate.toFixed(1) + '%' : 'N/A')}`);

      if (theses && Object.keys(theses).length > 0) {
        updateBacktestSymbols(Object.keys(theses));
      }

      cachedEquityPoints = (sum.equity_points && sum.equity_points.length >= 2) ? sum.equity_points : (sum.equity_curve || []);
      drawFinancialCanvas();

      renderPipelineAudit(theses);
      renderPositions(pos);
      renderTrades(trades);
      renderLossAudits(perf.loss_audits || [], perf.learned_profiles || {});

      const rejections = overview.recent_rejections || [];
      setTxt('rejections-count-badge', `${rejections.length} وتو`);
      const rejBanner = $('rejections-banner');
      if (rejBanner) {
        if (rejections.length > 0) {
          rejBanner.hidden = false;
          rejBanner.replaceChildren();
          const strong = document.createElement('strong');
          strong.textContent = 'آخرین وتو: ';
          rejBanner.appendChild(strong);
          const r0 = rejections[0];
          const timeStr = r0.ts ? r0.ts.substring(11, 16) : '';
          rejBanner.appendChild(document.createTextNode(`${r0.symbol} (${r0.decision}) ${timeStr}: ${r0.persian_reason || ''}`));
        } else {
          rejBanner.hidden = true;
        }
      }

      const logsEl = $('process-logs');
      if (logsEl) {
        const rawLogs = (proc && Array.isArray(proc.logs) && proc.logs.length) ? proc.logs : [];
        const lines = filterLogs(rawLogs, $('log-filter')?.value);
        if (lines.length) {
          const isAtBottom = logsEl.scrollHeight - logsEl.clientHeight <= logsEl.scrollTop + 50;
          logsEl.textContent = lines.join('\n');
          if (isAtBottom) logsEl.scrollTop = logsEl.scrollHeight;
        } else if (isRunning) {
          logsEl.textContent = 'فرآیند تریدر فعال است و در حال اتصال و اجرای چرخه معاملاتی می‌باشد...';
        } else {
          logsEl.textContent = 'فرآیند تریدر متوقف است. برای شروع دکمه «شروع تریدر» را بزنید.';
        }
      }

      setTxt('last-update', `به‌روزرسانی ${new Date().toLocaleTimeString('fa-IR')}`);
    } catch (e) {
      console.error('Refresh loop error:', e);
      consecutiveNetErrors++;
      if (consecutiveNetErrors >= 3) {
        setTxt('connection', 'خطا در شبکه');
        setCls('connection', 'meta-status bad');
      }
    }
  }

  $('run-backtest-btn')?.addEventListener('click', async () => {
    const btn = $('run-backtest-btn');
    btn.disabled = true;
    notice('');
    $('bt-summary-title').textContent = 'در حال اجرای بک‌تست...';
    try {
      const payload = {
        symbol: $('bt-symbol').value,
        count: parseInt($('bt-count').value, 10),
        balance: parseFloat($('bt-balance').value) || 30.0
      };
      const res = await api('/api/backtest/run', payload);
      $('bt-final-bal').textContent = `$${res.final_balance.toFixed(2)}`;
      $('bt-net-pnl').textContent = `${res.net_profit >= 0 ? '+' : '-'}$${Math.abs(res.net_profit).toFixed(2)} (${res.return_percent}%)`;
      $('bt-net-pnl').className = res.net_profit >= 0 ? 'good' : 'bad';
      $('bt-winrate').textContent = `${res.win_rate}% (${res.wins}/${res.losses})`;
      $('bt-trades-count').textContent = String(res.total_trades);
      $('bt-pf-badge').textContent = `PF: ${res.profit_factor}`;
      $('bt-summary-title').textContent = `بک‌تست ${res.symbol} روی ${res.candles_analyzed} کندل (${res.total_trades} معامله)`;

      renderSvgCurve('bt-equity-svg', 'bt-area', 'bt-line', res.equity_curve || [], payload.balance);
      renderBacktestTrades(res.trades || []);
    } catch (e) {
      notice(e.message, true);
      $('bt-summary-title').textContent = `خطا در بک‌تست: ${e.message}`;
    } finally {
      btn.disabled = false;
    }
  });

  $('run-train-btn')?.addEventListener('click', async () => {
    const btn = $('run-train-btn');
    btn.disabled = true;
    notice('');
    $('bt-summary-title').textContent = 'در حال بهینه‌سازی پارامترها...';
    try {
      const payload = {
        symbol: $('bt-symbol').value,
        count: parseInt($('bt-count').value, 10),
        balance: parseFloat($('bt-balance').value) || 30.0
      };
      const res = await api('/api/train/run', payload);
      const finBal = (payload.balance + Number(res.net_profit || 0));
      $('bt-final-bal').textContent = `$${finBal.toFixed(2)}`;
      const retP = ((Number(res.net_profit || 0) / payload.balance) * 100).toFixed(1);
      $('bt-net-pnl').textContent = `${Number(res.net_profit || 0) >= 0 ? '+' : '-'}$${Math.abs(Number(res.net_profit || 0)).toFixed(2)} (${retP}%)`;
      $('bt-net-pnl').className = Number(res.net_profit || 0) >= 0 ? 'good' : 'bad';
      $('bt-winrate').textContent = `${res.win_rate}%`;
      $('bt-trades-count').textContent = String(res.total_trades);
      $('bt-pf-badge').textContent = `PF: ${res.optimized_profit_factor}`;
      $('bt-summary-title').textContent = `آموزش ${res.symbol} پایان یافت (PF=${res.optimized_profit_factor})`;

      const lBox = $('bt-lessons-box');
      const lList = $('bt-lessons-list');
      if (lBox && lList) {
        lBox.hidden = false;
        lList.replaceChildren();
        (res.lessons || []).forEach(l => {
          const li = document.createElement('li');
          li.textContent = l;
          lList.appendChild(li);
        });
      }

      renderSvgCurve('bt-equity-svg', 'bt-area', 'bt-line', res.equity_curve || [], payload.balance);
      renderBacktestTrades(res.trades || []);
      notice('پارامترهای بهینه‌شده ذخیره شدند.');
    } catch (e) {
      notice(e.message, true);
      $('bt-summary-title').textContent = `خطا در بهینه‌سازی: ${e.message}`;
    } finally {
      btn.disabled = false;
    }
  });

  async function refreshShadow() {
    if (!$('shadow-compare-grid')) return;
    try {
      const data = await api('/api/shadow');
      const sh = data.shadow || {};
      const mn = data.main || {};
      const cfg = data.config || {};
      if ($('cfg-shadow-enabled') && document.activeElement !== $('cfg-shadow-enabled')) {
        $('cfg-shadow-enabled').checked = cfg.enabled ?? true;
      }
      if ($('cfg-shadow-balance') && document.activeElement !== $('cfg-shadow-balance')) {
        $('cfg-shadow-balance').value = cfg.initial_balance ?? 30;
      }

      const grid = $('shadow-compare-grid');
      grid.replaceChildren();
      const cards = [
        { k: 'سود بات اصلی (نرمال)', v: `${mn.net_pnl >= 0 ? '+' : '-'}$${Math.abs(mn.net_pnl || 0).toFixed(2)}`, sub: `برد ${mn.win_rate || 0}% | PF ${mn.profit_factor || 0} | ${mn.total_trades || 0} معامله` },
        { k: 'سود بات Train شده (مجازی)', v: `${sh.net_pnl >= 0 ? '+' : '-'}$${Math.abs(sh.net_pnl || 0).toFixed(2)}`, sub: `موجودی $${(sh.current_balance || 0).toFixed(2)} | برد ${sh.win_rate || 0}% | PF ${sh.profit_factor || 0}` },
        { k: 'تعداد معاملات Train شده', v: String(sh.total_trades || 0), sub: `برد: ${sh.wins || 0} / باخت: ${sh.losses || 0} | باز: ${(sh.open_positions || []).length}` },
        { k: 'برنده مقایسه تا این لحظه', v: (sh.net_pnl || 0) > (mn.net_pnl || 0) ? 'بات Train شده' : ((sh.net_pnl || 0) < (mn.net_pnl || 0) ? 'بات اصلی' : 'مساوی'), sub: 'مقایسه خالص سود/زیان' },
      ];
      cards.forEach(c => {
        const div = document.createElement('div');
        div.className = 'kpi-card';
        const lbl = document.createElement('span');
        lbl.className = 'kpi-label';
        lbl.textContent = c.k;
        const val = document.createElement('strong');
        val.className = 'kpi-val num';
        val.textContent = c.v;
        const sub = document.createElement('small');
        sub.className = 'meta-text';
        sub.textContent = c.sub;
        div.append(lbl, val, sub);
        grid.appendChild(div);
      });

      const mkTbl = (headers, rows) => {
        const tbl = document.createElement('table');
        tbl.className = 'data-table';
        const thead = document.createElement('thead');
        const trH = document.createElement('tr');
        headers.forEach(h => {
          const th = document.createElement('th');
          th.textContent = h;
          trH.appendChild(th);
        });
        thead.appendChild(trH);
        const tbody = document.createElement('tbody');
        if (!rows.length) {
          const tr = document.createElement('tr');
          const td = document.createElement('td');
          td.colSpan = headers.length;
          td.textContent = 'موردی ثبت نشده است.';
          tr.appendChild(td);
          tbody.appendChild(tr);
        } else {
          rows.forEach(r => {
            const tr = document.createElement('tr');
            r.forEach(cell => {
              const td = document.createElement('td');
              td.textContent = cell == null ? '' : String(cell);
              tr.appendChild(td);
            });
            tbody.appendChild(tr);
          });
        }
        tbl.append(thead, tbody);
        return tbl;
      };

      const openWrap = $('shadow-open');
      if (openWrap) {
        const openRows = (sh.open_positions || []).map(p => [p.symbol, p.direction, p.volume, p.entry_price, p.stop_loss, p.take_profit]);
        openWrap.replaceChildren(mkTbl(['نماد', 'جهت', 'حجم', 'ورود', 'SL', 'TP'], openRows));
      }

      const profWrap = $('shadow-profiles');
      if (profWrap) {
        const profs = data.learned_profiles || {};
        const pRows = Object.values(profs).map(pr => [
          pr.symbol,
          (pr.params || {}).adx_min ?? '-',
          (pr.params || {}).min_rr ?? '-',
          (pr.metrics || {}).profit_factor ?? '-',
          ((pr.ai_lessons || pr.lessons || []).slice(-1)[0] || '').slice(0, 80),
        ]);
        profWrap.replaceChildren(mkTbl(['نماد', 'ADX', 'R:R', 'OOS PF', 'آخرین درس AI'], pRows));
      }

      const trWrap = $('shadow-trades');
      if (trWrap) {
        const tRows = (sh.recent_trades || []).map(t => [
          t.symbol, t.direction, t.position_size, t.entry, t.exit_price,
          `${Number(t.profit_loss || 0) >= 0 ? '+' : ''}$${Number(t.profit_loss || 0).toFixed(2)}`,
          t.exit_reason || '',
        ]);
        trWrap.replaceChildren(mkTbl(['نماد', 'جهت', 'حجم', 'ورود', 'خروج', 'سود/زیان', 'علت'], tRows));
      }
    } catch (e) {
      console.error('Shadow refresh error:', e);
    }
  }

  $('save-shadow-btn')?.addEventListener('click', async () => {
    try {
      await api('/api/config/full', {
        shadow_bot: {
          enabled: $('cfg-shadow-enabled')?.checked ?? true,
          initial_balance: parseFloat($('cfg-shadow-balance')?.value) || 30.0,
        }
      });
      notice('تنظیمات بات Train شده ذخیره شد.');
      refreshShadow();
    } catch (e) {
      notice(e.message, true);
    }
  });

  $('reset-shadow-btn')?.addEventListener('click', async () => {
    try {
      await api('/api/shadow/reset', {});
      notice('تاریخچه بات Train شده برای هفته جدید ریست شد.');
      refreshShadow();
    } catch (e) {
      notice(e.message, true);
    }
  });

  $('log-copy')?.addEventListener('click', () => {
    const txt = $('process-logs').textContent;
    navigator.clipboard.writeText(txt).then(() => notice('لاگ‌ها کپی شدند.'));
  });
  $('log-clear')?.addEventListener('click', () => {
    $('process-logs').textContent = 'نمای لاگ پاک شد.';
  });
  $('refresh')?.addEventListener('click', refresh);

  refresh();
  refreshShadow();
  setInterval(() => { refresh(); refreshShadow(); }, 4000);
});
