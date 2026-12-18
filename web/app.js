/* 切图工坊 · DXF Converter — 交互脚本（原生 JS，无依赖） */
(() => {
  'use strict';

  /* ═══════════════ 常量与默认值 ═══════════════ */

  const DEFAULTS = Object.freeze({
    mode: 'centerline', threshold: 0, invert: false, denoise: 12, gap: 5,
    prune: 6, colors: 5, smooth: 2, tolerance: 1.2, arcs: true,
  });
  const PARAM_KEYS = ['mode', 'threshold', 'invert', 'denoise', 'gap', 'prune', 'colors', 'smooth', 'tolerance', 'arcs'];
  const MODE_LABELS = { centerline: '中心线', outline: '闭合轮廓', color: '彩色色块' };
  const PRESETS = {
    line: {
      label: '线稿中心线',
      desc: '适合钢笔线稿与工程图：去噪后细化为单线中心线。',
      params: { mode: 'centerline', threshold: 0, invert: false, denoise: 12, gap: 5, prune: 6, colors: 5, smooth: 2, tolerance: 1.2, arcs: true },
    },
    outline: {
      label: '轮廓',
      desc: '适合黑白剪影与填色图：沿色块边缘提取闭合轮廓。',
      params: { mode: 'outline', threshold: 0, invert: false, denoise: 3, gap: 0, prune: 2, colors: 5, smooth: 2, tolerance: 1.0, arcs: true },
    },
    color: {
      label: '彩色手绘',
      desc: '适合彩色手绘与色块图：按相近颜色分区并提取边界。',
      params: { mode: 'color', threshold: 0, invert: false, denoise: 3, gap: 0, prune: 2, colors: 5, smooth: 2, tolerance: 1.0, arcs: true },
    },
    fine: {
      label: '精细线稿',
      desc: '保留细小笔画，适合低分辨率截图和细节较多的线稿。',
      params: { mode: 'centerline', threshold: 0, invert: false, denoise: 0, gap: 8, prune: 2, colors: 5, smooth: 1, tolerance: 0.8, arcs: true },
    },
  };
  const PARAM_DEFS = [
    {
      key: 'threshold', label: '二值阈值', unit: '', group: 'prep', type: 'slider', min: 0, max: 254, step: 1, integer: true, autoZero: true,
      defaultLabel: '自动',
      help: '把灰度图转成黑白的阈值：数值越高越容易被判成线条。0 表示由软件自动估算最合适的阈值。',
    },
    {
      key: 'invert', label: '反相线稿', unit: '', group: 'prep', type: 'toggle', defaultLabel: '关闭',
      help: '把黑白关系对调，适合浅色线条画在深色底上的图片。',
    },
    {
      key: 'denoise', label: '去噪强度', unit: 'px²', group: 'prep', type: 'slider', min: 0, max: 5000, step: 1, integer: true,
      sliderMax: 1000, defaultLabel: '12 px²', toSlider: (v) => Math.round(1000 * Math.sqrt(Math.max(0, v) / 5000)), fromSlider: (s) => Math.round(5000 * Math.pow(s / 1000, 2)),
      help: '滤掉面积小于该值的黑色噪点、毛刺与孤立小斑块，单位为平方像素。数值越大画面越干净，但细小特征也更容易被抹掉。',
    },
    {
      key: 'gap', label: '断线搭桥', unit: 'px', group: 'prep', type: 'slider', min: 0, max: 50, step: 1, integer: true,
      defaultLabel: '5 px',
      help: '把断开的笔画接起来的最大间隙。扫描件或手绘线稿常有小断口，适当增大可以让线条连续、闭合；设得过大可能把相邻的平行线粘在一起。',
    },
    {
      key: 'prune', label: '修剪毛刺', unit: 'px', group: 'prep', type: 'slider', min: 0, max: 100, step: 1, integer: true,
      defaultLabel: '6 px',
      help: '拟合前去掉短于该长度的毛刺与短分枝，数值按像素计。适度简化能让轮廓更干净，过大则可能剪掉真实的短小细节。',
    },
    {
      key: 'colors', label: '颜色数量', unit: '色', group: 'prep', type: 'slider', min: 2, max: 16, step: 1, integer: true,
      defaultLabel: '5 色',
      help: '把图片归并为多少种颜色（包含背景色）。只影响“彩色色块”模式：色数越少分区越简洁，越多越能保留细碎色块。',
    },
    {
      key: 'smooth', label: '平滑次数', unit: '次', group: 'fit', type: 'slider', min: 0, max: 5, step: 1, integer: true,
      defaultLabel: '2 次',
      help: '对提取出的路径做几轮平滑，能减轻锯齿和抖动。次数越多线条越顺滑，但尖角和很小的圆角也会被磨圆。',
    },
    {
      key: 'tolerance', label: '拟合容差', unit: 'px', group: 'fit', type: 'slider', min: 0.1, max: 10, step: 0.1, integer: false,
      displayDecimals: 1, sliderMax: 1000, sliderStep: 10, defaultLabel: '1.2 px',
      toSlider: (v) => Math.round((Math.round((Math.max(0.1, Math.min(10, v)) - 0.1) / 9.9 * 1000)) / 10) * 10,
      fromSlider: (s) => Math.round((0.1 + 9.9 * s / 1000) * 10) / 10,
      help: '用直线和圆弧拟合轮廓时允许偏离原轮廓的最大距离（像素）。数值越小越贴合原图但节点更多；越大路径越简洁顺滑，细节损失也更多。',
    },
    {
      key: 'arcs', label: '识别圆弧', unit: '', group: 'fit', type: 'toggle', defaultLabel: '开启',
      help: '等比缩放会保留拟合出的 DXF 圆弧。自由拉伸改变长宽比时，圆弧会按椭圆形状细分为短线段。关闭此选项可导出纯折线。',
    },
  ];

  const TAU = Math.PI * 2;
  const EPS = 1e-9;
  const RULER = 32;
  const UI_FONT = '"Segoe UI", "Microsoft YaHei UI", "Microsoft YaHei", "PingFang SC", sans-serif';
  const MONO_FONT = 'Consolas, "Cascadia Mono", "Cascadia Code", monospace';
  const MIN_MM = 0.01;
  const MAX_MM = 100000;
  const TRACE_TIMEOUT_MS = 45000;
  const EXPORT_TIMEOUT_MS = 30000;
  const MAX_FILE_BYTES = 45 * 1024 * 1024;
  const ACCEPT_EXT = /\.(png|jpe?g|bmp|webp|tiff?|gif)$/i;
  const ACCEPT_MIME = new Set(['image/png', 'image/jpeg', 'image/jpg', 'image/bmp', 'image/x-ms-bmp', 'image/webp', 'image/tiff', 'image/gif', 'image/x-png']);
  const MIME_EXT = { 'image/png': 'png', 'image/jpeg': 'jpg', 'image/jpg': 'jpg', 'image/bmp': 'bmp', 'image/x-ms-bmp': 'bmp', 'image/webp': 'webp', 'image/tiff': 'tiff', 'image/gif': 'gif', 'image/x-png': 'png' };
  const PALETTE = ['#1f5fe0', '#0e9384', '#c76a0a', '#7a4bd6', '#c2416b', '#257c9e', '#4d7c0f', '#b4542c'];

  /* ═══════════════ 小工具 ═══════════════ */

  const clamp = (v, a, b) => Math.min(b, Math.max(a, v));
  const getImgW = (img) => img ? (img.naturalWidth || img.width || 0) : 0;
  const getImgH = (img) => img ? (img.naturalHeight || img.height || 0) : 0;
  function formatMetric(v) {
    if (!Number.isFinite(v)) return '—';
    return formatDimNumber(v);
  }
  const paramsEqual = (a, b) => PARAM_KEYS.every((k) => a[k] === b[k]);
  function paramsKey(p) {
    return [p.mode, p.threshold, p.invert ? 1 : 0, p.denoise, p.gap, p.prune, p.colors, p.smooth, p.tolerance, p.arcs ? 1 : 0].join('|');
  }
  function safeColor(c) {
    if (typeof c !== 'string') return null;
    const s = c.trim();
    if (!s || s.length > 60) return null;
    try { return (window.CSS && CSS.supports && CSS.supports('color', s)) ? s : null; } catch (_) { return null; }
  }

  /* ═══════════════ 状态与 DOM ═══════════════ */

  let els = {};
  let rafId = null;
  let fileSeq = 0;
  let dragDepth = 0;

  const state = {
    image: null,               // { kind, name, dataUrl, localImg, naturalW, naturalH, size, type }
    params: { ...DEFAULTS },
    result: null,              // 归一化后的结果
    traceStatus: 'idle',       // idle | pending | running | done | error
    traceError: null,          // { message, status }
    traceTicket: 0,
    activeTrace: null,         // { ticket, controller }
    debounceTimer: null,
    elapsedTimer: null,
    elapsedStart: 0,
    traceStart: 0,
    traceMs: 0,
    warningsDismissed: false,
    showEnds: false,
    dims: null,                // { w, h, lock, invalidW, invalidH }
    lastDimEdited: 'w',
    view: { scale: null, panX: 0, panY: 0, userMoved: false },
    fitScale: 1,
    viewMode: 'vector',
    dpr: 1, cssW: 0, cssH: 0,
    model: null,
    hover: null,               // { sx, sy, wx, wy }
    drag: null,                // { pointerId, lastX, lastY, moved }
    exportBusy: false,
    exportTicket: 0,
    exportController: null,
  };

  /* ═══════════════ 提示与错误 ═══════════════ */

  class ApiError extends Error {
    constructor(message, status = 0, network = false) {
      super(message);
      this.name = 'ApiError';
      this.status = status;
      this.network = network;
    }
  }

  function toast(message, type = 'info', duration = 3200) {
    const box = els.toasts;
    if (!box) return;
    box.replaceChildren();
    const el = document.createElement('div');
    el.className = `toast is-${type}`;
    el.setAttribute('role', type === 'error' ? 'alert' : 'status');
    const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    svg.setAttribute('class', 'ic');
    svg.setAttribute('aria-hidden', 'true');
    const use = document.createElementNS('http://www.w3.org/2000/svg', 'use');
    use.setAttribute('href', type === 'success' ? '#i-check' : (type === 'error' ? '#i-error' : '#i-info'));
    svg.appendChild(use);
    el.appendChild(svg);
    const span = document.createElement('span');
    span.textContent = String(message);
    el.appendChild(span);
    box.appendChild(el);
    const ttl = Math.max(1600, duration);
    window.setTimeout(() => {
      el.classList.add('is-leaving');
      window.setTimeout(() => el.remove(), 240);
    }, ttl);
  }

  /* ═══════════════ 元素缓存与参数行构建 ═══════════════ */

  function cacheEls() {
    const ids = [
      'app', 'fileChip', 'chipDot', 'fileName', 'fileMeta', 'sampleBadge', 'btnSample', 'btnImport', 'btnExport',
      'exportIcon', 'exportSpinner', 'exportLabel', 'canvasCol', 'stage', 'board', 'stageProgress', 'emptyState',
      'emptyOpen', 'btnEmptySample', 'loadCard', 'loadTitle', 'loadSub', 'loadElapsed', 'errorCard', 'errorCardMsg',
      'btnRetry', 'btnErrorImport', 'warnBanner', 'warnTitle', 'warnList', 'btnDismissWarn', 'errorBanner',
      'errorBannerMsg', 'btnRetryBanner', 'viewSwitch', 'zoomCtrl', 'zoomLabel', 'toasts', 'stats', 'statDot',
      'statStatusText', 'statClosed', 'valClosed', 'statOpen', 'valOpen', 'statNodes', 'valNodes', 'statArcs',
      'valArcs', 'statLayers', 'statTime', 'valTime', 'hintText', 'cursorReadout', 'sidebarScroll', 'btnResetAll',
      'presetGrid', 'presetDesc', 'modeGroup', 'paramsPrep', 'paramsFit', 'dimsFooter', 'btnResetDims', 'btnLock',
      'lockLabel', 'dimWField', 'dimHField', 'dimW', 'dimH', 'dimsHint', 'dropOverlay', 'fileInput',
    ];
    els = {};
    for (const id of ids) els[id] = document.getElementById(id);
    els.presetBtns = Array.from(document.querySelectorAll('#presetGrid .preset-btn'));
    els.modeBtns = Array.from(document.querySelectorAll('#modeGroup [data-mode]'));
    els.viewBtns = Array.from(document.querySelectorAll('#viewSwitch [data-view]'));
    els.zoomBtns = Array.from(document.querySelectorAll('#zoomCtrl [data-zoom]'));
    els.paramRows = {};
  }

  function sliderAttrs(def) {
    if (def.sliderMax != null) return { min: 0, max: def.sliderMax, step: def.sliderStep != null ? def.sliderStep : def.step };
    return { min: def.min, max: def.max, step: def.step };
  }

  function buildParamRows() {
    for (const def of PARAM_DEFS) {
      const host = def.group === 'prep' ? els.paramsPrep : els.paramsFit;
      const key = def.key;
      let html = '';
      if (def.type === 'toggle') {
        html = `
          <div class="prow-wrap" data-wrap="${key}">
            <div class="prow prow-toggle" data-param="${key}">
              <div class="p-label">
                <label class="p-name" for="param-${key}">${def.label}</label>
                <button type="button" class="p-info" data-help="help-${key}" aria-expanded="false" aria-controls="help-${key}" aria-label="${def.label}说明" title="查看说明"><svg class="ic" aria-hidden="true"><use href="#i-info"/></svg></button>
              </div>
              <label class="switch" title="${def.label}">
                <input type="checkbox" id="param-${key}" data-role="toggle" data-key="${key}" aria-label="${def.label}">
                <span class="switch-track" aria-hidden="true"></span>
              </label>
              <button type="button" class="p-reset" data-reset-param="${key}" aria-label="重置${def.label}" title="重置为默认值" disabled><svg class="ic" aria-hidden="true"><use href="#i-reset"/></svg></button>
            </div>
            <p class="p-help" id="help-${key}" hidden>${def.help}</p>
          </div>`;
      } else {
        const sa = sliderAttrs(def);
        const unitLabel = def.unit ? `（${def.unit}）` : '';
        html = `
          <div class="prow-wrap" data-wrap="${key}">
            <div class="prow" data-param="${key}">
              <div class="p-label">
                <span class="p-name">${def.label}${def.unit ? `<small class="p-unit">${def.unit}</small>` : ''}</span>
                <button type="button" class="p-info" data-help="help-${key}" aria-expanded="false" aria-controls="help-${key}" aria-label="${def.label}说明" title="查看说明"><svg class="ic" aria-hidden="true"><use href="#i-info"/></svg></button>
              </div>
              <input type="range" class="p-range" id="param-${key}-range" data-role="range" data-key="${key}" min="${sa.min}" max="${sa.max}" step="${sa.step}" aria-label="${def.label}${unitLabel}">
              <input type="number" class="p-num" id="param-${key}-num" data-role="num" data-key="${key}" min="${def.min}" max="${def.max}" step="${def.step}" inputmode="decimal" autocomplete="off" aria-label="${def.label}数值">
              <button type="button" class="p-reset" data-reset-param="${key}" aria-label="重置${def.label}" title="重置为默认值：${def.defaultLabel}" disabled><svg class="ic" aria-hidden="true"><use href="#i-reset"/></svg></button>
            </div>
            <p class="p-help" id="help-${key}" hidden>${def.help}</p>
          </div>`;
      }
      host.insertAdjacentHTML('beforeend', html);
      const wrap = host.querySelector(`[data-wrap="${key}"]`);
      els.paramRows[key] = {
        wrap,
        row: wrap.querySelector('.prow'),
        range: wrap.querySelector('[data-role="range"]'),
        num: wrap.querySelector('[data-role="num"]'),
        toggle: wrap.querySelector('[data-role="toggle"]'),
        reset: wrap.querySelector(`[data-reset-param="${key}"]`),
        info: wrap.querySelector(`[data-help="help-${key}"]`),
      };
    }
  }

  /* ═══════════════ 参数面板同步 ═══════════════ */

  function formatParamInput(def, val) {
    if (def.autoZero && Number(val) === 0) return '';
    if (def.integer) return String(Math.round(val));
    if (def.displayDecimals != null) return Number(val).toFixed(def.displayDecimals);
    return String(val);
  }
  function displayValueText(def, val) {
    if (def.autoZero && Number(val) === 0) return '自动';
    if (def.type === 'toggle') return val ? '开启' : '关闭';
    if (def.integer) return `${Math.round(val)}${def.unit ? ' ' + def.unit : ''}`;
    return `${Number(val).toFixed(def.displayDecimals != null ? def.displayDecimals : 1)}${def.unit ? ' ' + def.unit : ''}`;
  }

  function updateParamsUi() {
    const p = state.params;
    let active = null;
    for (const name of Object.keys(PRESETS)) {
      if (paramsEqual(p, PRESETS[name].params)) { active = name; break; }
    }
    for (const btn of els.presetBtns) {
      const on = btn.dataset.preset === active;
      btn.classList.toggle('active', on);
      btn.setAttribute('aria-pressed', on ? 'true' : 'false');
    }
    els.presetDesc.textContent = active ? PRESETS[active].desc : '已自定义参数，点选预设可一键套用。';

    for (const btn of els.modeBtns) btn.setAttribute('aria-checked', String(btn.dataset.mode === p.mode));
    const modeReset = els.sidebarScroll.querySelector('[data-reset-param="mode"]');
    if (modeReset) modeReset.disabled = p.mode === DEFAULTS.mode;

    for (const def of PARAM_DEFS) {
      const key = def.key;
      const val = p[key];
      const row = els.paramRows[key];
      if (!row) continue;
      const disabled = (key === 'colors' && p.mode !== 'color')
        || (['gap','prune'].includes(key) && p.mode !== 'centerline')
        || (['threshold','invert'].includes(key) && p.mode === 'color');
      row.wrap.classList.toggle('p-row-disabled', disabled);
      row.reset.disabled = disabled || val === DEFAULTS[key];
      if (!row.reset.disabled) row.reset.title = `重置为默认值：${def.defaultLabel}`;
      if (def.type === 'toggle') {
        row.toggle.disabled = disabled;
        if (row.toggle && row.toggle.checked !== !!val) row.toggle.checked = !!val;
        continue;
      }
      const sliderVal = def.toSlider ? def.toSlider(val) : val;
      if (row.range.valueAsNumber !== sliderVal) row.range.value = String(sliderVal);
      const rMin = Number(row.range.min), rMax = Number(row.range.max);
      const fill = rMax > rMin ? ((sliderVal - rMin) / (rMax - rMin)) * 100 : 0;
      row.range.style.setProperty('--fill', fill.toFixed(2) + '%');
      row.range.setAttribute('aria-valuetext', displayValueText(def, val));
      row.range.disabled = disabled;
      row.num.disabled = disabled;
      row.num.placeholder = def.autoZero ? '自动' : '';
      const focused = document.activeElement === row.num;
      if (!focused && !row.num.classList.contains('is-invalid')) {
        const text = formatParamInput(def, val);
        if (row.num.value !== text) row.num.value = text;
      }
      if (!row.num.classList.contains('is-invalid')) row.num.setAttribute('aria-valuetext', displayValueText(def, val));
    }
    els.btnResetAll.disabled = paramsEqual(p, DEFAULTS);
  }

  function onNumberInput(def) {
    const row = els.paramRows[def.key];
    const input = row.num;
    const raw = input.value.trim();
    if (raw === '') {
      input.classList.remove('is-invalid');
      input.setAttribute('aria-invalid', 'false');
      return;
    }
    const n = Number(raw);
    let ok = Number.isFinite(n) && n >= def.min && n <= def.max;
    if (ok && def.integer && !Number.isInteger(n)) ok = false;
    if (!ok) {
      input.classList.add('is-invalid');
      input.setAttribute('aria-invalid', 'true');
      return;
    }
    input.classList.remove('is-invalid');
    input.setAttribute('aria-invalid', 'false');
    let val = def.integer ? Math.round(n) : n;
    if (def.displayDecimals != null) val = Math.round(val * 10) / 10;
    if (val !== state.params[def.key]) setParams({ [def.key]: val });
  }

  function finalizeNumberInput(def) {
    const row = els.paramRows[def.key];
    const input = row.num;
    const key = def.key;
    const raw = input.value.trim();
    input.classList.remove('is-invalid');
    input.setAttribute('aria-invalid', 'false');
    if (raw === '') {
      if (key === 'threshold' && state.params.threshold !== 0) setParams({ threshold: 0 });
      else updateParamsUi();
    } else {
      const n = Number(raw);
      const ok = Number.isFinite(n) && n >= def.min && n <= def.max && (!def.integer || Number.isInteger(n));
      if (ok) {
        let v = def.integer ? Math.round(n) : n;
        if (def.displayDecimals != null) v = Math.round(v * 10) / 10;
        if (v !== state.params[key]) setParams({ [key]: v });
        else updateParamsUi();
      } else {
        updateParamsUi();
      }
    }
    input.value = formatParamInput(def, state.params[key]);
    if (def.autoZero && state.params[key] === 0) input.placeholder = '自动';
  }

  /* ═══════════════ 参数变更与重转换调度 ═══════════════ */

  function clearDebounce() {
    if (state.debounceTimer) { clearTimeout(state.debounceTimer); state.debounceTimer = null; }
  }
  function abortActiveTrace() {
    if (state.activeTrace) {
      try { state.activeTrace.controller.abort(); } catch (_) { /* noop */ }
      state.activeTrace = null;
    }
  }
  function stopElapsedTimer() {
    if (state.elapsedTimer) { clearInterval(state.elapsedTimer); state.elapsedTimer = null; }
  }
  function startElapsedTimer() {
    stopElapsedTimer();
    state.elapsedStart = performance.now();
    if (els.loadElapsed) els.loadElapsed.textContent = '0.0 s';
    state.elapsedTimer = setInterval(() => {
      if (els.loadElapsed) els.loadElapsed.textContent = ((performance.now() - state.elapsedStart) / 1000).toFixed(1) + ' s';
    }, 100);
  }

  function setParams(next) {
    const merged = { ...state.params, ...next };
    if (paramsEqual(merged, state.params)) { updateParamsUi(); return false; }
    state.params = merged;
    updateParamsUi();
    if (!state.image) return true;
    const key = paramsKey(state.params);
    if (state.result && key === state.result.key) {
      // 调了一圈回到与当前结果一致的参数：无需重新请求
      clearDebounce(); abortActiveTrace(); stopElapsedTimer(); cancelExport();
      state.traceTicket++;
      state.traceStatus = 'done'; state.traceError = null;
      updateUi(); requestRender();
      return true;
    }
    scheduleRetrace(state.params.mode === 'color' || merged.mode === 'color' ? 220 : 260);
    return true;
  }

  function scheduleRetrace(delay = 250) {
    if (!state.image) return;
    clearDebounce();
    abortActiveTrace();
    stopElapsedTimer();
    cancelExport();
    const ticket = ++state.traceTicket;
    state.traceStatus = 'pending';
    state.traceError = null;
    updateUi();
    requestRender();
    state.debounceTimer = setTimeout(() => {
      state.debounceTimer = null;
      if (ticket !== state.traceTicket) return;
      startTraceRequest(ticket, { first: false });
    }, delay);
  }

  function retryTrace() {
    if (!state.image) return;
    clearDebounce();
    abortActiveTrace();
    stopElapsedTimer();
    cancelExport();
    const ticket = ++state.traceTicket;
    startTraceRequest(ticket, { first: !state.result });
  }

  /* ═══════════════ 后端接口 ═══════════════ */

  async function apiTrace(imageDataUrl, params, signal) {
    let res;
    try {
      res = await fetch('/api/trace', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ image: imageDataUrl, params }),
        signal,
      });
    } catch (err) {
      if (err && err.name === 'AbortError') throw err;
      throw new ApiError('无法连接转换服务，请确认应用正在运行，然后重试。', 0, true);
    }
    let data = null;
    let parsed = true;
    try { data = await res.json(); } catch (_) { parsed = false; }
    if (!res.ok) {
      const msg = data && typeof data.error === 'string' && data.error.trim() ? data.error.trim() : `转换服务返回错误（HTTP ${res.status}），请稍后重试。`;
      throw new ApiError(msg, res.status, false);
    }
    if (!parsed) throw new ApiError('转换服务返回了无法解析的响应。', res.status, false);
    if (!data || typeof data !== 'object' || Array.isArray(data)) throw new ApiError('转换结果格式异常：响应的数据结构不正确。', res.status, false);
    if (data.id === undefined || data.id === null || String(data.id) === '') throw new ApiError('转换结果格式异常：缺少结果编号。', res.status, false);
    if (!Array.isArray(data.paths)) throw new ApiError('转换结果格式异常：缺少路径数据。', res.status, false);
    return data;
  }

  function normalizeResult(data, reqKey, traceMs) {
    const width = Number(data.width), height = Number(data.height);
    if (!(width > 0) || !(height > 0)) throw new ApiError('转换服务返回的图片尺寸无效。', 0, false);
    const rawPaths = Array.isArray(data.paths) ? data.paths : [];
    const paths = [];
    let closed = 0, open = 0, nodes = 0, arcs = 0;
    for (const p of rawPaths) {
      if (!p || !Array.isArray(p.points)) continue;
      const pts = [];
      const bulges = [];
      for (const raw of p.points) {
        let x, y, g;
        if (Array.isArray(raw)) {
          x = Number(raw[0]); y = Number(raw[1]); g = raw.length > 2 ? Number(raw[2]) : 0;
        } else if (raw && typeof raw === 'object') {
          x = Number(raw.x); y = Number(raw.y); g = raw.bulge != null ? Number(raw.bulge) : 0;
        } else continue;
        if (!Number.isFinite(x) || !Number.isFinite(y)) continue;
        pts.push([x, y]);
        bulges.push(Number.isFinite(g) ? g : 0);
      }
      if (pts.length < 2) continue;
      const isClosed = !!p.closed;
      const segCount = isClosed ? pts.length : pts.length - 1;
      let localArcs = 0;
      for (let i = 0; i < segCount; i++) if (Math.abs(bulges[i]) > 1e-7) localArcs++;
      if (isClosed) closed++; else open++;
      nodes += pts.length;
      arcs += localArcs;
      paths.push({
        pts, bulges, closed: isClosed,
        layer: typeof p.layer === 'string' ? p.layer.trim() : '',
        color: typeof p.color === 'string' ? p.color.trim() : '',
      });
    }
    if (!paths.length) throw new ApiError('没有提取到可绘制的路径。可以调整参数，或换一张线条更清晰的图片再试。', 0, false);

    let bounds = null;
    const rb = Array.isArray(data.bounds) ? data.bounds.map(Number) : null;
    if (rb && rb.length === 4 && rb.every(Number.isFinite) && rb[2] >= rb[0] && rb[3] >= rb[1]) bounds = rb;
    else {
      let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
      for (const p of paths) for (const [x, y] of p.pts) {
        if (x < minX) minX = x; if (x > maxX) maxX = x;
        if (y < minY) minY = y; if (y > maxY) maxY = y;
      }
      bounds = [minX, minY, maxX, maxY];
    }
    const layers = [];
    for (const p of paths) if (p.layer && !layers.includes(p.layer)) layers.push(p.layer);
    const warnings = Array.isArray(data.warnings)
      ? data.warnings.filter((w) => typeof w === 'string' && w.trim()).map((w) => w.trim())
      : [];
    return {
      raw: data, id: data.id, key: reqKey, width, height,
      preview: typeof data.preview === 'string' ? data.preview : '',
      bounds, paths, warnings, traceMs,
      stats: { closed, open, nodes, arcs, layers },
    };
  }

  async function startTraceRequest(ticket, opts = {}) {
    if (ticket !== state.traceTicket || !state.image) return;
    const image = state.image;
    const params = { ...state.params };
    const reqKey = paramsKey(params);
    const controller = new AbortController();
    let traceTimedOut = false;
    const timeoutId = window.setTimeout(() => { traceTimedOut = true; controller.abort(); }, TRACE_TIMEOUT_MS);
    state.activeTrace = { ticket, controller };
    state.traceStatus = 'running';
    state.traceError = null;
    state.traceStart = performance.now();
    state.traceMs = 0;
    startElapsedTimer();
    updateUi();
    requestRender();
    try {
      let data;
      try {
        data = await apiTrace(image.dataUrl, params, controller.signal);
      } catch (err) {
        if (err instanceof ApiError && err.network && !controller.signal.aborted) {
          await new Promise((resolve) => setTimeout(resolve, 450));
          if (traceTimedOut) throw new ApiError('转换超时：服务长时间没有响应；请稍后重试，或降低图片分辨率后再试。', 0, false);
          if (controller.signal.aborted || ticket !== state.traceTicket) return;
          data = await apiTrace(image.dataUrl, params, controller.signal);
        } else {
          throw err;
        }
      }
      if (ticket !== state.traceTicket) return;
      const elapsed = Math.max(0, performance.now() - state.traceStart);
      const result = normalizeResult(data, reqKey, elapsed);
      const firstForImage = !state.result;
      stopElapsedTimer();
      applyResult(result, ticket);
      if (firstForImage && ticket === state.traceTicket) toast('转换完成，已生成矢量路径', 'success', 2200);
      updateUi();
      requestRender();
    } catch (err) {
      if (ticket !== state.traceTicket) return;
      stopElapsedTimer();
      if (state.activeTrace && state.activeTrace.ticket === ticket) state.activeTrace = null;
      if (err && err.name === 'AbortError') {
        if (!traceTimedOut) return;
        err = new ApiError('转换超时：服务长时间没有响应；请稍后重试，或降低图片分辨率后再试。', 0, false);
      }
      state.traceStatus = 'error';
      state.traceError = {
        message: (err && err.message) ? err.message : '转换失败，请稍后重试。',
        status: (err && err.status) ? err.status : 0,
      };
      updateUi();
      requestRender();
    } finally {
      window.clearTimeout(timeoutId);
      if (state.activeTrace && state.activeTrace.ticket === ticket) state.activeTrace = null;
    }
  }

  function loadPreview(result) {
    result.previewImg = null;
    const src = result.preview;
    if (!src || typeof src !== 'string') return;
    if (!/^(data:image\/|blob:)/i.test(src)) return;
    const img = new Image();
    img.onload = () => {
      if (state.result !== result) return;
      result.previewImg = img;
      requestRender();
    };
    img.onerror = () => { /* 缩略图不可用不影响矢量显示 */ };
    img.src = src;
  }

  function renderWarnings() {
    const list = state.result ? state.result.warnings : [];
    const ul = els.warnList;
    if (!ul) return;
    ul.replaceChildren();
    for (const w of list.slice(0, 4)) {
      const li = document.createElement('li');
      li.textContent = w;
      ul.appendChild(li);
    }
    if (list.length > 4) {
      const li = document.createElement('li');
      li.textContent = `另有 ${list.length - 4} 条提示未展开。`;
      ul.appendChild(li);
    }
    if (els.warnTitle) {
      els.warnTitle.textContent = list.length > 1 ? `转换完成，有 ${list.length} 条提示` : '转换完成，有 1 条提示';
    }
  }

  function applyResult(result, ticket) {
    if (ticket !== state.traceTicket) return;
    cancelExport();
    stopElapsedTimer();
    loadPreview(result);
    state.result = result;
    state.model = null;
    state.traceStatus = 'done';
    state.traceError = null;
    state.warningsDismissed = false;
    state.traceMs = result.traceMs;
    applyResultDims(result);
    renderWarnings();
    syncDimsUi(true);
    refreshHoverFromScreen();
    updateUi();
    requestRender();
  }

  /* ═══════════════ 图片导入 ═══════════════ */

  function fileExtLabel(name, mime) {
    const m = /\.([a-z0-9]+)$/i.exec(String(name || ''));
    if (m) {
      const e = m[1].toLowerCase();
      if (e === 'jpeg' || e === 'jpg') return 'JPG';
      if (e === 'tif' || e === 'tiff') return 'TIFF';
      return e.toUpperCase();
    }
    const ext = MIME_EXT[String(mime || '').toLowerCase()];
    return ext ? ext.toUpperCase() : 'IMG';
  }
  function mimeExt(mime) { return MIME_EXT[String(mime || '').toLowerCase()] || 'png'; }
  function bytesLabel(n) {
    if (!Number.isFinite(n) || n <= 0) return '0 KB';
    if (n >= 1024 * 1024) return (n / (1024 * 1024)).toFixed(1) + ' MB';
    return Math.max(1, Math.round(n / 1024)) + ' KB';
  }
  function isAcceptedFile(file) {
    if (!file) return false;
    return ACCEPT_EXT.test(file.name || '') || ACCEPT_MIME.has(String(file.type || '').toLowerCase());
  }

  function readFileAsDataURL(file) {
    return new Promise((resolve, reject) => {
      const fr = new FileReader();
      fr.onload = () => resolve(String(fr.result || ''));
      fr.onerror = () => reject(new Error('read failed'));
      fr.onabort = () => reject(new Error('read aborted'));
      fr.readAsDataURL(file);
    });
  }
  function loadImage(src) {
    return new Promise((resolve, reject) => {
      const img = new Image();
      img.decoding = 'async';
      img.onload = () => resolve(img);
      img.onerror = () => reject(new Error('image decode failed'));
      img.src = src;
    });
  }
  function openPicker() {
    if (!els.fileInput) return;
    try { els.fileInput.value = ''; } catch (_) { /* noop */ }
    els.fileInput.click();
  }

  async function selectFile(file, opts = {}) {
    if (!file) return;
    const my = ++fileSeq;
    if (!isAcceptedFile(file)) {
      toast('不支持这种文件：请选择 PNG、JPG、BMP、WebP、TIFF 或 GIF 图片。', 'error', 4200);
      return;
    }
    if (!(file.size > 0)) {
      toast('这个文件是空的，请换一张图片再试。', 'error', 3600);
      return;
    }
    if (file.size > MAX_FILE_BYTES) {
      toast(`图片太大（${bytesLabel(file.size)}），请压缩到 45 MB 以内再试。`, 'error', 4600);
      return;
    }
    let dataUrl;
    try {
      dataUrl = await readFileAsDataURL(file);
    } catch (_) {
      if (my === fileSeq) toast('读取文件失败，请确认文件可访问后重试。', 'error', 4000);
      return;
    }
    if (my !== fileSeq) return;
    // Windows can omit the MIME mapping for formats such as TIFF and WebP.
    // The server always verifies the encoded file with Pillow.
    if (!/^data:image\//i.test(dataUrl) && ACCEPT_EXT.test(file.name || '')) {
      const ext = fileExtLabel(file.name, '').toLowerCase();
      const mime = ext === 'jpg' ? 'jpeg' : ext;
      dataUrl = dataUrl.replace(/^data:[^,]*,/, 'data:image/' + mime + ';base64,');
    }
    let img = null;
    try { img = await loadImage(dataUrl); } catch (_) { img = null; /* TIFF 等浏览器不能本地预览，交给后端解析 */ }
    if (my !== fileSeq) return;
    const type = String(file.type || '').toLowerCase();
    const ext = mimeExt(type) || 'png';
    let name;
    if (opts.pasted) name = `剪贴板截图.${ext}`;
    else name = (file.name && String(file.name).trim()) ? String(file.name).trim() : `image.${ext}`;
    adoptImage({
      kind: opts.pasted ? 'paste' : 'file',
      name, dataUrl, localImg: img,
      naturalW: img ? getImgW(img) : 0,
      naturalH: img ? getImgH(img) : 0,
      size: file.size, type,
    });
  }

  function createSampleCanvas() {
    const W = 1400, H = 1000;
    const c = document.createElement('canvas');
    c.width = W; c.height = H;
    const g = c.getContext('2d');
    g.fillStyle = '#ffffff';
    g.fillRect(0, 0, W, H);
    g.strokeStyle = '#1a2230';
    g.lineWidth = 11;
    g.lineJoin = 'round';
    g.lineCap = 'round';
    const cx = 700, cy = 380;
    // 1. 法兰盘外轮廓：上半圆凸台 + 矩形本体 + 四个圆角
    g.beginPath();
    g.moveTo(250, 380);
    g.lineTo(460, 380);
    g.arc(cx, cy, 240, Math.PI, Math.PI * 2, false);
    g.lineTo(1150, 380);
    g.arc(1150, 450, 70, -Math.PI / 2, 0, false);
    g.lineTo(1220, 790);
    g.arc(1150, 790, 70, 0, Math.PI / 2, false);
    g.lineTo(250, 860);
    g.arc(250, 790, 70, Math.PI / 2, Math.PI, false);
    g.lineTo(180, 450);
    g.arc(250, 450, 70, Math.PI, Math.PI * 1.5, false);
    g.closePath();
    g.stroke();
    // 2. 中心轴孔
    g.beginPath();
    g.arc(cx, cy, 148, 0, TAU);
    g.stroke();
    // 3. 下方弧形腰形槽（内外弧 + 两个半圆端头）
    const R = 328, r = 20, a1 = 58 * Math.PI / 180, a2 = 122 * Math.PI / 180;
    const p1 = [cx + R * Math.cos(a1), cy + R * Math.sin(a1)];
    const p2 = [cx + R * Math.cos(a2), cy + R * Math.sin(a2)];
    g.beginPath();
    g.arc(cx, cy, R - r, a1, a2, false);
    g.arc(p2[0], p2[1], r, a2 + Math.PI, a2, true);
    g.arc(cx, cy, R + r, a2, a1, true);
    g.arc(p1[0], p1[1], r, a1, a1 - Math.PI, true);
    g.closePath();
    g.stroke();
    // 4. 三只安装孔
    for (const [hx, hy, hr] of [[310, 630, 24], [1090, 630, 24], [700, 612, 24]]) {
      g.beginPath();
      g.arc(hx, hy, hr, 0, TAU);
      g.stroke();
    }
    // 5. 左侧凸台油孔
    g.beginPath();
    g.arc(310, 512, 16, 0, TAU);
    g.stroke();
    return c;
  }

  function loadSample() {
    if (state.sampleBusy) return;
    state.sampleBusy = true;
    try {
      const canvas = createSampleCanvas();
      let dataUrl;
      try { dataUrl = canvas.toDataURL('image/png'); }
      catch (_) { toast('无法生成示例线稿，请刷新页面后重试。', 'error', 4200); return; }
      fileSeq++; // 使仍在读取中的文件导入失效
      state.params = { ...DEFAULTS };
      updateParamsUi();
      adoptImage({
        kind: 'sample', name: '示例-法兰盘线稿.png', dataUrl, localImg: canvas,
        naturalW: 1400, naturalH: 1000, size: Math.round(dataUrl.length * 0.75), type: 'image/png',
      });
    } finally {
      state.sampleBusy = false;
    }
  }

  function adoptImage(image) {
    clearDebounce();
    abortActiveTrace();
    stopElapsedTimer();
    cancelExport();
    state.image = image;
    state.result = null;
    state.model = null;
    state.traceMs = 0;
    state.traceStatus = 'pending';
    state.traceError = null;
    state.warningsDismissed = false;
    state.dims = null;
    state.showEnds = false;
    state.lastDimEdited = 'w';
    state.view = { scale: null, panX: 0, panY: 0, userMoved: false };
    state.hover = null;
    state.drag = null;
    if (els.board) els.board.classList.remove('is-dragging');
    state.viewMode = 'vector';
    for (const b of els.viewBtns) b.setAttribute('aria-checked', String(b.dataset.view === state.viewMode));
    renderWarnings();
    if (els.errorCard) els.errorCard.hidden = true;
    const ticket = ++state.traceTicket;
    updateUi();
    requestRender();
    startTraceRequest(ticket, { first: true });
  }

  /* ═══════════════ 成品尺寸 ═══════════════ */

  const roundMm = (v) => Math.round(v * 1000) / 1000;
  const clampMm = (v) => Math.min(MAX_MM, Math.max(MIN_MM, v));
  function geomSize(result) {
    const b = result.bounds;
    return { gw: Math.max(0, b[2] - b[0]), gh: Math.max(0, b[3] - b[1]) };
  }
  // Round only the text shown in the inputs. Even a 0.001 mm rounding
  // error in the derived dimension would convert real arcs to line segments.
  function expectedDefaultDims(gw, gh, L = 100) {
    if (gw > EPS && gh > EPS) {
      const scale = Math.min(MAX_MM / Math.max(gw, gh),
          Math.max(L / Math.max(gw, gh), MIN_MM / Math.min(gw, gh)));
      return { w: Math.min(MAX_MM, scale * gw), h: Math.min(MAX_MM, scale * gh), lock: true };
    }
    if (gw > EPS) return { w: L, h: 0, lock: true };
    if (gh > EPS) return { w: 0, h: L, lock: true };
    return { w: L, h: L, lock: true };
  }
  function formatDimNumber(v) {
    if (!Number.isFinite(v)) return '';
    return String(Math.round(v * 1000) / 1000);
  }

  function applyResultDims(result) {
    const { gw, gh } = geomSize(result);
    const hasW = gw > EPS, hasH = gh > EPS;
    const d = state.dims;
    if (!d || d.w == null || d.h == null) {
      const def = expectedDefaultDims(gw, gh);
      state.dims = { ...def, invalidW: false, invalidH: false, rangeError: false };
      return;
    }
    d.invalidW = false; d.invalidH = false; d.rangeError = false;
    if (d.lock) {
      const L = Math.max(d.w, d.h);
      if (!(L > 0)) {
        const def = expectedDefaultDims(gw, gh);
        state.dims = { ...def, invalidW: false, invalidH: false, rangeError: false };
        return;
      }
      Object.assign(d, expectedDefaultDims(gw, gh, L));
    } else {
      // 自由拉伸：保持用户给出的宽高（新几何尺寸变化时不改成品外框）
      if (!hasW) d.w = 0;
      if (!hasH) d.h = 0;
      if (hasW && hasH) {
        if (!(d.w > 0)) d.w = clampMm(roundMm(d.h * gw / gh));
        if (!(d.h > 0)) d.h = clampMm(roundMm(d.w * gh / gw));
      }
    }
  }

  function applyLockedFrom(master) {
    const m = getModel();
    const d = state.dims;
    if (!m || !d) return false;
    if (master === 'w') {
      if (!(m.geomH > EPS)) { d.h = 0; return true; }
      const derived = d.w * m.geomH / Math.max(m.geomW, EPS);
      if (!(derived >= MIN_MM) || derived > MAX_MM) return false;
      d.h = derived;
      return true;
    } else {
      if (!(m.geomW > EPS)) { d.w = 0; return true; }
      const derived = d.h * m.geomW / Math.max(m.geomH, EPS);
      if (!(derived >= MIN_MM) || derived > MAX_MM) return false;
      d.w = derived;
      return true;
    }
  }

  function isDefaultDims() {
    if (!state.result || !state.dims) return false;
    const { gw, gh } = geomSize(state.result);
    const def = expectedDefaultDims(gw, gh);
    const d = state.dims;
    return !!d.lock && Math.abs(d.w - def.w) < 0.0015 && Math.abs(d.h - def.h) < 0.0015;
  }

  function syncDimsUi(force = false) {
    const d = state.dims;
    const hasResult = !!state.result;
    const model = hasResult ? getModel() : null;
    const gw = model ? model.geomW : 0, gh = model ? model.geomH : 0;
    const hasW = hasResult && gw > EPS, hasH = hasResult && gh > EPS;

    const fields = [
      { key: 'w', has: hasW, field: els.dimWField, input: els.dimW, invalidKey: 'invalidW' },
      { key: 'h', has: hasH, field: els.dimHField, input: els.dimH, invalidKey: 'invalidH' },
    ];
    for (const f of fields) {
      if (!f.field || !f.input) continue;
      const invalid = !!(hasResult && d && d[f.invalidKey]);
      const disabled = !hasResult || !f.has;
      f.input.disabled = disabled;
      f.field.classList.toggle('is-invalid', invalid);
      f.field.classList.toggle('is-disabled', disabled);
      f.input.setAttribute('aria-invalid', invalid ? 'true' : 'false');
      const focused = document.activeElement === f.input;
      if (force || (!focused && !invalid)) {
        const val = hasResult && d ? (f.has ? d[f.key] : 0) : null;
        const text = val == null ? '' : formatDimNumber(val);
        if (f.input.value !== text) f.input.value = text;
      }
    }
    if (els.btnLock) {
      const locked = !(hasResult && d && !d.lock);
      els.btnLock.disabled = !hasResult;
      els.btnLock.setAttribute('aria-pressed', locked ? 'true' : 'false');
      els.btnLock.title = !hasResult ? '转换完成后可切换锁定比例 / 自由拉伸' : (locked ? '已锁定比例：点击切换为自由拉伸' : '自由拉伸中：点击重新锁定比例');
      if (els.lockLabel) els.lockLabel.textContent = locked ? '已锁定比例' : '自由拉伸';
    }
    if (els.btnResetDims) els.btnResetDims.disabled = !hasResult || isDefaultDims();

    if (els.dimsHint) {
      let hint = '', cls = '';
      if (!hasResult) {
        hint = (state.image && state.traceStatus === 'error') ? '转换失败，暂时无法设置成品尺寸。' : '转换完成后即可按边框输入毫米尺寸。';
      } else if (d && (d.invalidW || d.invalidH)) {
        hint = d.rangeError
          ? '按锁定比例换算后超出 0.01–100000 mm 范围，请调整尺寸或先解锁。'
          : '尺寸无效：请输入 0.01 到 100000 之间的正数。';
        cls = 'is-invalid';
      } else if (!hasW && !hasH) {
        hint = '没有可用的几何尺寸。'; cls = 'is-invalid';
      } else if (!hasW || !hasH) {
        hint = `图形仅沿${hasW ? '水平' : '竖直'}方向延伸，${hasW ? '高度 H' : '宽度 W'} 固定为 0 mm。`; cls = 'is-warn';
      } else if (d && d.lock) {
        hint = '已锁定比例 · 修改任一边，另一边自动等比联动。';
      } else {
        hint = !model.uniform && state.result.stats.arcs
          ? '自由拉伸 · 圆弧将按椭圆形状细分为短线段。'
          : '自由拉伸 · 宽高可分别输入毫米值。';
      }
      els.dimsHint.textContent = hint;
      els.dimsHint.classList.toggle('is-invalid', cls === 'is-invalid');
      els.dimsHint.classList.toggle('is-warn', cls === 'is-warn');
      els.dimsHint.title = hint;
    }
  }

  function handleDimInput(which, raw) {
    if (!state.result || !state.dims) return;
    const d = state.dims;
    const m = getModel();
    if (!m) return;
    const hasX = which === 'w' ? m.geomW > EPS : m.geomH > EPS;
    const key = which === 'w' ? 'w' : 'h';
    const invalidKey = which === 'w' ? 'invalidW' : 'invalidH';
    if (!hasX) { d[invalidKey] = false; updateUi(); return; }
    const trimmed = String(raw).trim();
    const v = trimmed === '' ? NaN : Number(trimmed);
    if (!Number.isFinite(v) || v < MIN_MM || v > MAX_MM) {
      d[invalidKey] = true;
      d.rangeError = false;
      cancelExport();
      updateUi();
      return;
    }
    if (d.lock) {
      const prev = d[key];
      d[key] = v;
      if (!applyLockedFrom(which)) {
        d[key] = prev;
        applyLockedFrom(which);
        d[invalidKey] = true;
        d.rangeError = true;
        cancelExport();
        updateUi();
        return;
      }
    }
    d[invalidKey] = false;
    d.rangeError = false;
    d[key] = v;
    state.lastDimEdited = which;
    cancelExport();
    updateUi();
    requestRender();
  }

  function finalizeDimInput(which) {
    if (!state.result || !state.dims) return;
    const d = state.dims;
    const m = getModel();
    if (!m) return;
    const input = which === 'w' ? els.dimW : els.dimH;
    const key = which === 'w' ? 'w' : 'h';
    const invalidKey = which === 'w' ? 'invalidW' : 'invalidH';
    const hasX = which === 'w' ? m.geomW > EPS : m.geomH > EPS;
    if (!hasX) { d[invalidKey] = false; syncDimsUi(true); updateUi(); return; }
    if (d[invalidKey]) {
      d[invalidKey] = false;
      d.rangeError = false;
      updateParamsDimsAfterBlur();
      return;
    }
    const v = Number(input.value);
    if (Number.isFinite(v) && v >= MIN_MM && v <= MAX_MM) {
      const r = clampMm(roundMm(v));
      if (d.lock && r === roundMm(d[key]) && d[key] !== r) {
        // Focus and blur of the dependent input must not change the scale.
        updateParamsDimsAfterBlur();
        return;
      }
      if (r !== d[key] || !d.lock) {
        d[key] = r;
        if (d.lock) applyLockedFrom(which);
        cancelExport();
      } else if (d.lock) {
        applyLockedFrom(which);
      }
    }
    updateParamsDimsAfterBlur();
  }
  function updateParamsDimsAfterBlur() {
    syncDimsUi(true);
    updateUi();
    requestRender();
  }

  function toggleLock() {
    if (!state.result || !state.dims) return;
    const d = state.dims;
    const m = getModel();
    if (!m) return;
    const gw = m.geomW, gh = m.geomH;
    const next = !d.lock;
    const invalidW = d.invalidW, invalidH = d.invalidH;
    d.invalidW = false; d.invalidH = false; d.rangeError = false;
    if (next) {
      // 以最近编辑且仍有效的边为主边，等比联动另一边
      let master;
      if (invalidW || invalidH) master = state.lastDimEdited === 'h' ? 'w' : 'h';
      else if (state.lastDimEdited === 'h' && d.h > 0) master = 'h';
      else if (d.w > 0) master = 'w';
      else master = 'h';
      d.lock = true;
      if (!applyLockedFrom(master)) {
        const alt = master === 'w' ? 'h' : 'w';
        if (!applyLockedFrom(alt)) {
          d.lock = false;
          toast('当前宽高比例换算后超出 0.01–100000 mm 范围，请先调整尺寸再锁定比例。', 'error', 4600);
        }
      }
    } else {
      d.lock = false;
    }
    cancelExport();
    syncDimsUi(true);
    updateUi();
    requestRender();
  }

  function resetDims() {
    if (!state.result) return;
    const { gw, gh } = geomSize(state.result);
    state.dims = { ...expectedDefaultDims(gw, gh), invalidW: false, invalidH: false, rangeError: false };
    state.lastDimEdited = 'w';
    cancelExport();
    syncDimsUi(true);
    updateUi();
    requestRender();
  }

  /* ═══════════════ 画布几何：模型与坐标映射 ═══════════════ */

  function getModel() {
    const result = state.result;
    const dims = state.dims;
    if (!result || !dims) return null;
    const stamp = `${result.key}|${dims.w}|${dims.h}`;
    if (state.model && state.model.stamp === stamp && state.model.resultRef === result) return state.model;
    const model = buildModel(result, dims.w, dims.h, stamp);
    state.model = model;
    return model;
  }

  function appendWorldArc(path, a, b, g) {
    const dx = b[0] - a[0], dy = b[1] - a[1];
    const c = Math.hypot(dx, dy);
    if (!(c > 1e-12)) return;
    if (Math.abs(g) < 1e-6) { path.lineTo(b[0], b[1]); return; }
    const theta = 4 * Math.atan(g);
    if (!Number.isFinite(theta) || Math.abs(theta) >= TAU - 1e-7) { path.lineTo(b[0], b[1]); return; }
    const half = theta / 2;
    const tanHalf = Math.tan(half);
    if (!Number.isFinite(tanHalf) || Math.abs(tanHalf) < 1e-9) { path.lineTo(b[0], b[1]); return; }
    const h = (c / 2) / tanHalf;
    const ux = dx / c, uy = dy / c;
    const nx = -uy, ny = ux; // 世界坐标下的左法线（Y 轴向上）
    const mx = (a[0] + b[0]) / 2, my = (a[1] + b[1]) / 2;
    // 镜像翻转后圆心位于 −h·N 一侧
    const cx = mx - h * nx, cy = my - h * ny;
    const r = Math.abs((c / 2) / Math.sin(half));
    if (!Number.isFinite(r) || r > 1e10 || !isFinite(cx) || !isFinite(cy)) { path.lineTo(b[0], b[1]); return; }
    const a0 = Math.atan2(a[1] - cy, a[0] - cx);
    path.arc(cx, cy, r, a0, a0 - theta, theta > 0);
    path.lineTo(b[0], b[1]);
  }

  function buildUniformPath(worldPts, bulges, closed) {
    const path = new Path2D();
    const n = worldPts.length;
    path.moveTo(worldPts[0][0], worldPts[0][1]);
    const segCount = closed ? n : n - 1;
    for (let i = 0; i < segCount; i++) {
      appendWorldArc(path, worldPts[i], worldPts[(i + 1) % n], bulges[i] || 0);
    }
    if (closed) path.closePath();
    return path;
  }

  function layerHintColor(layer) {
    if (/score|engrave|engraving|mark|刻|折痕/i.test(layer)) return '#c2740a';
    if (/cut|outline|contour|轮廓|切割/i.test(layer)) return '#1f5fe0';
    return null;
  }

  function buildModel(result, W, H, stamp) {
    const [b0, b1, b2, b3] = result.bounds;
    const geomW = Math.max(0, b2 - b0), geomH = Math.max(0, b3 - b1);
    const workW = result.width, workH = result.height;
    const hasW = geomW > EPS, hasH = geomH > EPS;
    const Wd = Number.isFinite(W) ? W : 0, Hd = Number.isFinite(H) ? H : 0;
    let sx, sy;
    if (hasW && hasH) { sx = Wd > 0 ? Wd / geomW : 1; sy = Hd > 0 ? Hd / geomH : 1; }
    else if (hasW) { sx = Wd > 0 ? Wd / geomW : 1; sy = sx; }
    else if (hasH) { sy = Hd > 0 ? Hd / geomH : 1; sx = sy; }
    else { sx = 1; sy = 1; }
    const uniform = !hasW || !hasH || Math.abs(sx - sy) <= 4e-15 * Math.max(sx, sy);
    const wx = (x) => (x - b0) * sx;
    const wy = (y) => (b3 - y) * sy;

    const layerOrder = [];
    const layerIndexByLayer = new Map();
    const rawItems = result.paths;
    // 先分配层索引（保持首次出现顺序），再为每条路径上色
    for (const p of rawItems) {
      const layer = p.layer || '';
      if (!layerIndexByLayer.has(layer)) { layerIndexByLayer.set(layer, layerOrder.length); layerOrder.push(layer); }
    }
    // A non-uniform scale maps both clockwise and counter-clockwise
    // circular arcs to true ellipses in the preview, including partial arcs.
    const stretch = new DOMMatrix().scale(sx, sy);
    const endpoints = new Map();
    function addEnd(pt) {
      const key = pt[0] + ',' + pt[1];
      if (endpoints.has(key)) endpoints.set(key, null); // Shared junction.
      else endpoints.set(key, [wx(pt[0]), wy(pt[1])]);
    }
    const isColorMode = state.params.mode === 'color';
    const items = [];
    let colorIdx = 0;
    for (const p of rawItems) {
      const layer = p.layer || '';
      const li = layerIndexByLayer.get(layer) || 0;
      const n = p.pts.length;
      const local = p.pts.map(([x,y]) => [x - b0, b3 - y]);
      const path = new Path2D();
      path.addPath(buildUniformPath(local, p.bulges, p.closed), stretch);
      if (!p.closed) { addEnd(p.pts[0]); addEnd(p.pts[n-1]); }
      const given = safeColor(p.color);
      let stroke;
      if (given) {
        stroke = given;
        // Keep pale boundaries visible against white, including white holes.
        if (/^#[0-9a-f]{6}$/i.test(given)) {
          const [r,g,b] = given.slice(1).match(/../g).map(v => parseInt(v, 16));
          const luminance = 0.2126*r + 0.7152*g + 0.0722*b;
          if (luminance > 165) stroke = 'rgb(' + [r,g,b].map(v => Math.round(v*155/luminance)).join(',') + ')';
        }
      }
      else {
        const hint = layerHintColor(layer);
        if (hint) stroke = hint;
        else if (isColorMode) stroke = PALETTE[colorIdx % PALETTE.length];
        else stroke = PALETTE[li % PALETTE.length];
      }
      if (isColorMode) colorIdx++;
      let fillColor = null;
      if (isColorMode && p.closed) fillColor = given || stroke;
      items.push({ path, strokeColor: stroke, fillColor, layer, closed: p.closed });
    }
    const looseEnds = Array.from(endpoints.values()).filter(Boolean);
    return {
      stamp, resultRef: result, W: Wd, H: Hd, b0, b1, b2, b3, geomW, geomH, workW, workH,
      sx, sy, uniform, items, looseEnds, layers: layerOrder,
    };
  }

  /* ═══════════════ 画布尺寸与视图 ═══════════════ */

  function contentRect() {
    return { x: RULER, y: RULER, w: Math.max(0, state.cssW - RULER), h: Math.max(0, state.cssH - RULER) };
  }
  function niceStep(raw) {
    if (!(raw > 0) || !Number.isFinite(raw)) return 1;
    const exp = Math.floor(Math.log10(raw));
    const f = raw / Math.pow(10, exp);
    let n;
    if (f < 1.5) n = 1; else if (f < 3.5) n = 2; else if (f < 7.5) n = 5; else n = 10;
    return n * Math.pow(10, exp);
  }
  function tickDecimals(step) {
    return Math.max(0, Math.min(6, -Math.floor(Math.log10(step) + 1e-9)));
  }
  function fmtTick(v, dec) {
    const s = (Math.abs(v) < 1e-9 ? 0 : v).toFixed(dec);
    return Number(s) === 0 ? (0).toFixed(dec) : s;
  }

  function computeFitView() {
    const content = contentRect();
    const cw = content.w, ch = content.h;
    const cX = content.x + cw / 2, cY = content.y + ch / 2;
    const dims = state.dims, result = state.result;
    if (result && dims && Number.isFinite(dims.w) && Number.isFinite(dims.h)) {
      const W = dims.w, H = dims.h;
      const hasW = W > EPS, hasH = H > EPS;
      if (state.viewMode !== 'vector') {
        const m = getModel();
        const imageW = m.workW * m.sx, imageH = m.workH * m.sy;
        const s = Math.min(Math.max(80, cw-140) / imageW, Math.max(80, ch-134) / imageH);
        return { scale: s, panX: -12 - (imageW/2 - m.b0*m.sx)*s, panY: -8 + (m.b3*m.sy - imageH/2)*s };
      }
      if (hasW && hasH) {
        const availW = Math.max(80, cw - 2 * 64 - 48);
        const availH = Math.max(80, ch - 2 * 58 - 42);
        const s = Math.min(availW / W, availH / H);
        const tx = cX - 14, ty = cY - 10;
        return { scale: s, panX: tx - cX - (W / 2) * s, panY: ty - cY + (H / 2) * s };
      }
      if (hasW) {
        const availW = Math.max(80, cw - 2 * 64);
        const s = availW / W;
        return { scale: s, panX: -(W / 2) * s, panY: -6 };
      }
      if (hasH) {
        const availH = Math.max(80, ch - 2 * 58);
        const s = availH / H;
        return { scale: s, panX: -14, panY: (cY - 8) - cY + (H / 2) * s };
      }
    }
    if (state.image && state.image.localImg) {
      const iw = getImgW(state.image.localImg), ih = getImgH(state.image.localImg);
      if (iw > 0 && ih > 0) {
        const availW = Math.max(60, cw - 96), availH = Math.max(60, ch - 96);
        const s = clamp(Math.min(availW / iw, availH / ih), 0.01, 12);
        return { scale: s, panX: -(iw / 2) * s, panY: (ih / 2) * s };
      }
    }
    // 空闲：一张 140 × 95 mm 的虚拟纸面
    const sw = 140, sh = 95;
    const s = clamp(Math.min((cw - 96) / sw, (ch - 96) / sh), 1, 11);
    return { scale: s, panX: -(sw / 2) * s, panY: (sh / 2) * s };
  }
  function applyAutoFit() {
    const f = computeFitView();
    state.view.scale = f.scale;
    state.view.panX = f.panX;
    state.view.panY = f.panY;
    state.fitScale = f.scale;
  }
  function fitView() {
    state.view.userMoved = false;
    applyAutoFit();
    updateZoomLabel();
  }
  function updateZoomLabel() {
    if (!els.zoomLabel) return;
    const s = state.view.scale, fit = state.fitScale;
    if (!(s > 0) || !(fit > 0)) { els.zoomLabel.textContent = '—'; return; }
    const pct = Math.round((s / fit) * 100);
    const text = `${clamp(pct, 1, 9999)}%`;
    if (els.zoomLabel.textContent !== text) els.zoomLabel.textContent = text;
  }

  function worldFromScreen(sx, sy) {
    const content = contentRect();
    const cX = content.x + content.w / 2, cY = content.y + content.h / 2;
    const v = state.view;
    return { wx: (sx - cX - v.panX) / v.scale, wy: (cY + v.panY - sy) / v.scale };
  }
  function zoomAt(factor, sx, sy) {
    if (!(state.result || (state.image && state.image.localImg))) return;
    if (!(state.view.scale > 0)) applyAutoFit();
    const v = state.view;
    const old = v.scale;
    const minS = Math.min(state.fitScale * 0.25, old);
    const maxS = Math.max(state.fitScale * 48, old);
    const next = clamp(old * factor, minS, maxS);
    if (!(next > 0) || Math.abs(next - old) < 1e-9) return;
    const content = contentRect();
    const cX = content.x + content.w / 2, cY = content.y + content.h / 2;
    if (sx == null) { sx = cX; sy = cY; }
    const wx = (sx - cX - v.panX) / old;
    const wy = (cY + v.panY - sy) / old;
    v.scale = next;
    v.panX = sx - cX - wx * next;
    v.panY = sy - cY + wy * next;
    v.userMoved = true;
    refreshHoverFromScreen();
    updateZoomLabel();
    requestRender();
  }

  /* ═══════════════ 悬停与坐标读数 ═══════════════ */

  function syncHoverUi() {
    if (!els.cursorReadout) return;
    const has = !!state.result && !state.drag;
    const h = state.hover;
    if (has && h) {
      els.cursorReadout.textContent = `X ${h.wx.toFixed(2)}  Y ${h.wy.toFixed(2)} mm`;
      els.cursorReadout.hidden = false;
      if (els.hintText) els.hintText.hidden = true;
    } else {
      els.cursorReadout.hidden = true;
      if (els.hintText) els.hintText.hidden = !state.result;
    }
  }
  function clearHover() {
    if (state.hover) {
      state.hover = null;
      syncHoverUi();
      requestRender();
    }
  }
  function updateHoverFromPointer(sx, sy) {
    if (!state.result || state.drag) { clearHover(); return; }
    const content = contentRect();
    const inside = sx >= content.x && sx <= content.x + content.w && sy >= content.y && sy <= content.y + content.h;
    if (!inside) { clearHover(); return; }
    if (!(state.view.scale > 0)) return;
    const { wx, wy } = worldFromScreen(sx, sy);
    state.hover = { sx, sy, wx, wy };
    syncHoverUi();
    requestRender();
  }
  function refreshHoverFromScreen() {
    if (!state.hover || !state.result || state.drag) return;
    const { sx, sy } = state.hover;
    const content = contentRect();
    if (sx < content.x || sx > content.x + content.w || sy < content.y || sy > content.y + content.h || !(state.view.scale > 0)) {
      state.hover = null;
    } else {
      const { wx, wy } = worldFromScreen(sx, sy);
      state.hover = { sx, sy, wx, wy };
    }
    syncHoverUi();
  }

  /* ═══════════════ Canvas 绘制 ═══════════════ */

  function requestRender() {
    if (rafId != null) return;
    rafId = window.requestAnimationFrame(() => {
      rafId = null;
      try { draw(); } catch (err) { /* 绘制失败不应使整个界面失效 */ }
    });
  }

  function draw() {
    if (!els.board || !state.cssW || !state.cssH) return;
    const ctx = els.board.getContext('2d');
    const W = state.cssW, H = state.cssH, dpr = state.dpr;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, W, H);
    const content = contentRect();
    ctx.fillStyle = '#edf1f7';
    ctx.fillRect(0, 0, W, H);
    if (!state.view.userMoved || !(state.view.scale > 0)) applyAutoFit();
    const view = state.view;
    const cX = content.x + content.w / 2, cY = content.y + content.h / 2;

    drawBackground(ctx, content, view, cX, cY);

    ctx.save();
    ctx.beginPath();
    ctx.rect(content.x, content.y, content.w, content.h);
    ctx.clip();
    const model = state.result ? getModel() : null;
    if (model) drawScene(ctx, content, view, cX, cY, model);
    else if (state.image && state.image.localImg) drawPreviewScene(ctx, content, view, cX, cY, state.image.localImg);
    ctx.restore();

    drawRulers(ctx, content, view, cX, cY);
    if (state.hover && state.result) drawRulerHover(ctx, content, state.hover);
    updateZoomLabel();
  }

  function drawBackground(ctx, content, view, cX, cY) {
    const { scale, panX, panY } = view;
    if (!(scale > 0)) return;
    ctx.save();
    ctx.beginPath();
    ctx.rect(content.x, content.y, content.w, content.h);
    ctx.clip();
    const gx0 = content.x, gy0 = content.y, gx1 = content.x + content.w, gy1 = content.y + content.h;
    const wxMin = (gx0 - cX - panX) / scale, wxMax = (gx1 - cX - panX) / scale;
    const wyMax = (cY + panY - gy0) / scale, wyMin = (cY + panY - gy1) / scale;
    const major = niceStep(64 / scale);
    const minor = major / 5;
    const minorPx = minor * scale;

    // 主网格线
    ctx.strokeStyle = 'rgba(124, 145, 178, 0.115)';
    ctx.lineWidth = 1;
    ctx.beginPath();
    for (let k = Math.ceil(wxMin / major); k <= Math.floor(wxMax / major); k++) {
      const x = Math.round(cX + panX + k * major * scale) + 0.5;
      ctx.moveTo(x, gy0);
      ctx.lineTo(x, gy1);
    }
    for (let k = Math.ceil(wyMin / major); k <= Math.floor(wyMax / major); k++) {
      const y = Math.round(cY + panY - k * major * scale) + 0.5;
      ctx.moveTo(gx0, y);
      ctx.lineTo(gx1, y);
    }
    ctx.stroke();

    // 点阵（屏幕间距足够时绘制，避免极限缩小时过密）
    if (minorPx >= 8.5) {
      const ix0 = Math.ceil(wxMin / minor), ix1 = Math.floor(wxMax / minor);
      const iy0 = Math.ceil(wyMin / minor), iy1 = Math.floor(wyMax / minor);
      const r = 0.85;
      ctx.fillStyle = 'rgba(120, 145, 182, 0.40)';
      ctx.beginPath();
      for (let ix = ix0; ix <= ix1; ix++) {
        const sx = cX + panX + ix * minor * scale;
        for (let iy = iy0; iy <= iy1; iy++) {
          if (ix % 5 === 0 && iy % 5 === 0) continue;
          const sy = cY + panY - iy * minor * scale;
          ctx.moveTo(sx + r, sy);
          ctx.arc(sx, sy, r, 0, TAU);
        }
      }
      ctx.fill();
    }
    ctx.restore();
  }

  function drawRulers(ctx, content, view, cX, cY) {
    const W = state.cssW, H = state.cssH, R = RULER;
    ctx.save();
    ctx.fillStyle = '#f8fafd';
    ctx.fillRect(0, 0, W, R);
    ctx.fillRect(0, R, R, H - R);
    ctx.fillStyle = '#eef2f8';
    ctx.fillRect(0, 0, R, R);
    const { scale, panX, panY } = view;
    if (scale > 0) {
      const major = niceStep(64 / scale), minor = major / 5, dec = tickDecimals(major);
      const wxMin = (0 - cX - panX) / scale, wxMax = (W - cX - panX) / scale;
      const wyMax = (cY + panY - 0) / scale, wyMin = (cY + panY - H) / scale;
      ctx.strokeStyle = '#b3c0d3';
      ctx.lineWidth = 1;
      ctx.beginPath();
      const majors = [];
      for (let k = Math.ceil(wxMin / minor - 1e-9); k <= Math.floor(wxMax / minor + 1e-9); k++) {
        const x = Math.round(cX + panX + k * minor * scale) + 0.5;
        if (x < R + 1 || x > W) continue;
        const isMajor = k % 5 === 0;
        const len = isMajor ? 6 : 4;
        ctx.moveTo(x, R);
        ctx.lineTo(x, R - len);
        if (isMajor && x > R + 10 && x < W - 10) majors.push({ x, k });
      }
      for (let k = Math.ceil(wyMin / minor - 1e-9); k <= Math.floor(wyMax / minor + 1e-9); k++) {
        const y = Math.round(cY + panY - k * minor * scale) + 0.5;
        if (y < R + 1 || y > H) continue;
        const isMajor = k % 5 === 0;
        const len = isMajor ? 6 : 4;
        ctx.moveTo(R, y);
        ctx.lineTo(R - len, y);
        if (isMajor && y > R + 12 && y < H - 14) majors.push({ y, k, vertical: true });
      }
      ctx.stroke();
      ctx.font = `9px ${MONO_FONT}`;
      ctx.fillStyle = '#6b7990';
      ctx.textBaseline = 'middle';
      for (const m of majors) {
        const text = fmtTick(m.k * minor, dec);
        if (m.vertical) {
          ctx.textAlign = 'right';
          ctx.fillText(text, R - 8, m.y);
        } else {
          ctx.textAlign = 'center';
          ctx.fillText(text, m.x, 10);
        }
      }
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      ctx.font = `600 9px ${UI_FONT}`;
      ctx.fillStyle = '#7b8aa0';
      ctx.fillText('mm', R / 2, R / 2 + 0.5);
    }
    // 标尺边界线
    ctx.strokeStyle = '#d8e0eb';
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(R + 0.5, 0);
    ctx.lineTo(R + 0.5, H);
    ctx.moveTo(0, R + 0.5);
    ctx.lineTo(W, R + 0.5);
    ctx.stroke();
    ctx.restore();
  }

  function drawRulerHover(ctx, content, h) {
    if (!h || h.sx < content.x || h.sx > content.x + content.w || h.sy < content.y || h.sy > content.y + content.h) return;
    const R = RULER;
    const x = Math.round(h.sx) + 0.5, y = Math.round(h.sy) + 0.5;
    ctx.save();
    ctx.strokeStyle = 'rgba(79, 70, 229, 0.9)';
    ctx.lineWidth = 1.5;
    ctx.beginPath();
    ctx.moveTo(x, R - 4);
    ctx.lineTo(x, R);
    ctx.moveTo(R - 4, y);
    ctx.lineTo(R, y);
    ctx.stroke();
    ctx.fillStyle = '#4f46e5';
    ctx.beginPath();
    ctx.moveTo(x, R - 2.5);
    ctx.lineTo(x - 3.2, R - 8.5);
    ctx.lineTo(x + 3.2, R - 8.5);
    ctx.closePath();
    ctx.fill();
    ctx.beginPath();
    ctx.moveTo(R - 2.5, y);
    ctx.lineTo(R - 8.5, y - 3.2);
    ctx.lineTo(R - 8.5, y + 3.2);
    ctx.closePath();
    ctx.fill();
    ctx.restore();
  }

  function roundedRectPath(ctx, x, y, w, h, r) {
    const rr = Math.min(r, w / 2, h / 2);
    ctx.beginPath();
    ctx.moveTo(x + rr, y);
    ctx.lineTo(x + w - rr, y);
    ctx.arcTo(x + w, y, x + w, y + rr, rr);
    ctx.lineTo(x + w, y + h - rr);
    ctx.arcTo(x + w, y + h, x + w - rr, y + h, rr);
    ctx.lineTo(x + rr, y + h);
    ctx.arcTo(x, y + h, x, y + h - rr, rr);
    ctx.lineTo(x, y + rr);
    ctx.arcTo(x, y, x + rr, y, rr);
    ctx.closePath();
  }

  function drawImageMapped(ctx, img, model) {
    const iw = getImgW(img), ih = getImgH(img);
    if (!iw || !ih) return;
    const { b0, b3, sx, sy, workW, workH } = model;
    if (!(sx > 0) || !(sy > 0)) return;
    ctx.save();
    // 图像顶边 py=0 对应世界 y = b3·sy；完整工作图像横跨工作像素数，等比缩略图拉伸回同一世界矩形
    ctx.translate((0 - b0) * sx, b3 * sy);
    ctx.scale(1, -1);
    ctx.imageSmoothingEnabled = true;
    ctx.imageSmoothingQuality = 'high';
    ctx.drawImage(img, 0, 0, workW * sx, workH * sy);
    ctx.restore();
  }

  function drawVector(ctx, model, opts) {
    const scale = state.view.scale;
    if (!(scale > 0)) return;
    const px = opts.linePx || 1.7;
    ctx.save();
    ctx.lineJoin = 'round';
    ctx.lineCap = 'round';
    if (opts.halo) {
      ctx.strokeStyle = 'rgba(255, 255, 255, 0.92)';
      ctx.lineWidth = (px + 2.6) / scale;
      for (const it of model.items) ctx.stroke(it.path);
    }
    if (opts.fillAlpha > 0) {
      ctx.save();
      ctx.globalAlpha = opts.fillAlpha;
      for (const it of model.items) {
        if (it.fillColor) { ctx.fillStyle = it.fillColor; ctx.fill(it.path); }
      }
      ctx.restore();
    }
    ctx.lineWidth = px / scale;
    for (const it of model.items) {
      ctx.strokeStyle = it.strokeColor;
      ctx.stroke(it.path);
    }
    ctx.restore();
  }

  function drawScene(ctx, content, view, cX, cY, model) {
    const { scale, panX, panY } = view;
    const W = model.W, H = model.H;
    const hasW = W > EPS, hasH = H > EPS;
    const X = (wx) => cX + panX + wx * scale;
    const Y = (wy) => cY + panY - wy * scale;
    const fx0 = X(0), fx1 = X(W), fyTop = Y(H), fyBot = Y(0);
    const dw = fx1 - fx0, dh = fyBot - fyTop;
    const img = (state.result && state.result.previewImg) || (state.image && state.image.localImg) || null;

    if (hasW && hasH) {
      // 纸张投影 + 白底
      ctx.save();
      ctx.shadowColor = 'rgba(28, 42, 76, 0.14)';
      ctx.shadowBlur = 24;
      ctx.shadowOffsetY = 8;
      ctx.fillStyle = '#ffffff';
      ctx.fillRect(fx0, fyTop, dw, dh);
      ctx.restore();
      // 极淡的纸面渐变，避免大面积纯白显得死板
      const g = ctx.createLinearGradient(fx0, fyTop, fx1, fyBot);
      g.addColorStop(0, 'rgba(250, 251, 255, 0.35)');
      g.addColorStop(1, 'rgba(235, 241, 251, 0.55)');
      ctx.save();
      ctx.fillStyle = g;
      ctx.fillRect(fx0, fyTop, dw, dh);
      ctx.restore();
    } else if (hasW) {
      ctx.save();
      ctx.strokeStyle = 'rgba(148, 164, 190, 0.6)';
      ctx.lineWidth = 1;
      ctx.setLineDash([5, 4]);
      ctx.beginPath();
      ctx.moveTo(fx0, Y(0));
      ctx.lineTo(fx1, Y(0));
      ctx.stroke();
      ctx.restore();
    } else if (hasH) {
      ctx.save();
      ctx.strokeStyle = 'rgba(148, 164, 190, 0.6)';
      ctx.lineWidth = 1;
      ctx.setLineDash([5, 4]);
      ctx.beginPath();
      ctx.moveTo(X(0), fyTop);
      ctx.lineTo(X(0), fyBot);
      ctx.stroke();
      ctx.restore();
    }

    // Keep the original margins, stroke caps and both sides of edge strokes visible.
    ctx.save();
    ctx.translate(cX + panX, cY + panY);
    ctx.scale(scale, -scale);
    if (state.viewMode === 'source') {
      if (img) drawImageMapped(ctx, img, model);
    } else if (state.viewMode === 'vector') {
      drawVector(ctx, model, { fillAlpha: 0.18, halo: false, linePx: 1.7 });
    } else {
      if (img) {
        ctx.save();
        ctx.globalAlpha = 0.46;
        drawImageMapped(ctx, img, model);
        ctx.restore();
      }
      drawVector(ctx, model, { fillAlpha: 0.10, halo: true, linePx: 1.75 });
    }
    ctx.restore();

    if (hasW && hasH) {
      ctx.save();
      ctx.strokeStyle = 'rgba(89, 108, 141, 0.5)';
      ctx.lineWidth = 1;
      ctx.strokeRect(fx0, fyTop, dw, dh);
      ctx.restore();
    } else if (hasW) {
      ctx.save();
      ctx.strokeStyle = 'rgba(79, 70, 229, 0.32)';
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(fx0, Y(0));
      ctx.lineTo(fx1, Y(0));
      ctx.stroke();
      ctx.restore();
    } else if (hasH) {
      ctx.save();
      ctx.strokeStyle = 'rgba(79, 70, 229, 0.32)';
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(X(0), fyTop);
      ctx.lineTo(X(0), fyBot);
      ctx.stroke();
      ctx.restore();
    }

    if (state.viewMode === 'source' && !img) {
      drawTextNotice(ctx, content, '这张图片没有可用的预览缩略图，可切换到“矢量”查看路径。');
    }

    if (state.showEnds && state.viewMode !== 'source') {
      ctx.save();
      ctx.beginPath();
      for (const [x, y] of model.looseEnds) {
        const px = X(x), py = Y(y);
        if (px < 0 || py < 0 || px > state.cssW || py > state.cssH) continue;
        ctx.moveTo(px + 4, py);
        ctx.arc(px, py, 4, 0, TAU);
      }
      ctx.lineWidth = 2;
      ctx.strokeStyle = '#d54913';
      ctx.fillStyle = '#fff5eb';
      ctx.fill();
      ctx.stroke();
      ctx.restore();
    }

    drawDimensions(ctx, content, { x0: fx0, x1: fx1, y0: fyTop, y1: fyBot, W, H, hasW, hasH });
  }

  function drawPreviewScene(ctx, content, view, cX, cY, img) {
    const iw = getImgW(img), ih = getImgH(img);
    if (!iw || !ih) return;
    const { scale, panX, panY } = view;
    const x0 = cX + panX, y0 = cY + panY - ih * scale, w = iw * scale, h = ih * scale;
    ctx.save();
    ctx.shadowColor = 'rgba(28, 42, 76, 0.15)';
    ctx.shadowBlur = 24;
    ctx.shadowOffsetY = 8;
    ctx.fillStyle = '#fff';
    ctx.fillRect(x0, y0, w, h);
    ctx.restore();
    ctx.save();
    ctx.imageSmoothingEnabled = true;
    ctx.imageSmoothingQuality = 'high';
    ctx.drawImage(img, x0, y0, w, h);
    if (state.traceStatus === 'error') {
      ctx.fillStyle = 'rgba(243, 246, 251, 0.5)';
      ctx.fillRect(x0, y0, w, h);
    }
    ctx.strokeStyle = 'rgba(89, 108, 141, 0.3)';
    ctx.lineWidth = 1;
    ctx.strokeRect(x0, y0, w, h);
    ctx.restore();
  }

  function drawTextNotice(ctx, content, text) {
    ctx.save();
    ctx.font = `500 12px ${UI_FONT}`;
    const tw = ctx.measureText(text).width;
    const w = tw + 28, h = 36;
    const x = content.x + (content.w - w) / 2, y = content.y + (content.h - h) / 2 - 8;
    ctx.fillStyle = 'rgba(255, 255, 255, 0.96)';
    ctx.strokeStyle = '#dfe5f0';
    ctx.lineWidth = 1;
    roundedRectPath(ctx, x, y, w, h, 10);
    ctx.fill();
    ctx.stroke();
    ctx.fillStyle = '#6c788d';
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    ctx.fillText(text, content.x + content.w / 2, y + h / 2 + 0.5);
    ctx.restore();
  }

  function drawArrow(ctx, x, y, dx, dy, color) {
    ctx.save();
    ctx.fillStyle = color;
    ctx.beginPath();
    ctx.moveTo(x, y);
    ctx.lineTo(x - dx * 8 - dy * 3.2, y - dy * 8 + dx * 3.2);
    ctx.lineTo(x - dx * 8 + dy * 3.2, y - dy * 8 - dx * 3.2);
    ctx.closePath();
    ctx.fill();
    ctx.restore();
  }

  function drawPill(ctx, text, cx, cy, vertical) {
    ctx.save();
    ctx.translate(cx, cy);
    if (vertical) ctx.rotate(-Math.PI / 2);
    ctx.font = `600 11px ${UI_FONT}`;
    const tw = ctx.measureText(text).width;
    const w = tw + 18, h = 20;
    const x = -w / 2, y = -h / 2, r = 6;
    ctx.save();
    ctx.shadowColor = 'rgba(36, 44, 110, 0.10)';
    ctx.shadowBlur = 6;
    ctx.shadowOffsetY = 2;
    ctx.fillStyle = 'rgba(255, 255, 255, 0.97)';
    roundedRectPath(ctx, x, y, w, h, r);
    ctx.fill();
    ctx.restore();
    ctx.strokeStyle = '#d3dbf0';
    ctx.lineWidth = 1;
    roundedRectPath(ctx, x + 0.5, y + 0.5, w - 1, h - 1, r - 0.5);
    ctx.stroke();
    ctx.fillStyle = '#3b38a8';
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    ctx.fillText(text, 0, 0.5);
    ctx.restore();
  }

  function drawDimensions(ctx, content, g) {
    if (!g.hasW && !g.hasH) return;
    const offX = 28, offY = 26;
    const lineColor = 'rgba(79, 70, 229, 0.62)';
    const extColor = 'rgba(79, 70, 229, 0.3)';
    ctx.save();
    if (g.hasW) {
      const yL = Math.min(content.y + content.h - 12, g.y1 + offY);
      ctx.strokeStyle = extColor;
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(g.x0, g.y1 + 4);
      ctx.lineTo(g.x0, yL + 6);
      ctx.moveTo(g.x1, g.y1 + 4);
      ctx.lineTo(g.x1, yL + 6);
      ctx.stroke();
      ctx.strokeStyle = lineColor;
      ctx.beginPath();
      ctx.moveTo(g.x0 + 1, yL + 0.5);
      ctx.lineTo(g.x1 - 1, yL + 0.5);
      ctx.stroke();
      drawArrow(ctx, g.x0, yL + 0.5, -1, 0, 'rgba(79, 70, 229, 0.85)');
      drawArrow(ctx, g.x1, yL + 0.5, 1, 0, 'rgba(79, 70, 229, 0.85)');
      drawPill(ctx, `宽 ${formatMetric(g.W)} mm`, (g.x0 + g.x1) / 2, yL, false);
    }
    if (g.hasH) {
      const xL = Math.min(content.x + content.w - 12, g.x1 + offX + 2);
      ctx.strokeStyle = extColor;
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(g.x1 + 4, g.y0);
      ctx.lineTo(xL + 6, g.y0);
      ctx.moveTo(g.x1 + 4, g.y1);
      ctx.lineTo(xL + 6, g.y1);
      ctx.stroke();
      ctx.strokeStyle = lineColor;
      ctx.beginPath();
      ctx.moveTo(xL + 0.5, g.y0 + 1);
      ctx.lineTo(xL + 0.5, g.y1 - 1);
      ctx.stroke();
      drawArrow(ctx, xL + 0.5, g.y0, 0, -1, 'rgba(79, 70, 229, 0.85)');
      drawArrow(ctx, xL + 0.5, g.y1, 0, 1, 'rgba(79, 70, 229, 0.85)');
      drawPill(ctx, `高 ${formatMetric(g.H)} mm`, xL, (g.y0 + g.y1) / 2, true);
    }
    ctx.restore();
    void g.W; void g.H; void content;
  }

  /* ═══════════════ 主界面同步 ═══════════════ */

  function setStatusText(text) {
    if (els.statStatusText && els.statStatusText.textContent !== text) els.statStatusText.textContent = text;
  }
  function setText(el, text) {
    if (el && el.textContent !== text) el.textContent = text;
  }

  function updateUi() {
    const img = state.image;
    const result = state.result;
    const ts = state.traceStatus;
    const hasResult = !!result;
    const busyTrace = ts === 'pending' || ts === 'running';
    const hasPreview = !!(img && img.localImg);

    els.emptyState.hidden = !!img;
    els.loadCard.hidden = !(img && !hasResult && busyTrace);
    els.errorCard.hidden = !(img && !hasResult && ts === 'error');
    if (img && !hasResult && ts === 'error') {
      setText(els.errorCardMsg, (state.traceError && state.traceError.message) || '转换失败，请稍后重试。');
    }
    if (img && !hasResult && busyTrace) {
      setText(els.loadSub, `${MODE_LABELS[state.params.mode] || '中心线'}模式 · 正在分析笔画`);
      if (els.loadTitle) setText(els.loadTitle, '正在提取矢量路径…');
    }
    els.errorBanner.hidden = !(hasResult && ts === 'error');
    if (hasResult && ts === 'error') {
      setText(els.errorBannerMsg, (state.traceError && state.traceError.message) || '请稍后重试。');
    }
    els.warnBanner.hidden = !(hasResult && ts === 'done' && result.warnings.length > 0 && !state.warningsDismissed);
    els.stageProgress.classList.toggle('is-active', !!img && busyTrace);

    // 文件芯片
    let dotClass = 'is-idle', dotTitle = '等待导入图片';
    if (!img) {
      setText(els.fileName, '未打开图片');
      els.fileName.title = '';
      setText(els.fileMeta, 'PNG · JPG · BMP · WebP · TIFF · GIF');
      els.sampleBadge.hidden = true;
      els.fileChip.title = '当前图片：未打开';
    } else {
      const ext = fileExtLabel(img.name, img.type);
      const rw = hasResult ? result.width : img.naturalW;
      const rh = hasResult ? result.height : img.naturalH;
      if (busyTrace) { dotClass = 'is-running'; dotTitle = '正在转换…'; }
      else if (ts === 'error') { dotClass = 'is-error'; dotTitle = hasResult ? '更新转换失败' : '转换失败'; }
      else if (ts === 'done' && hasResult) { dotClass = 'is-ok'; dotTitle = '转换完成'; }
      setText(els.fileName, img.name);
      els.fileName.title = img.name;
      const meta = (rw > 0 && rh > 0) ? `${ext} · ${rw}×${rh} px` : `${ext} · 转换中…`;
      setText(els.fileMeta, meta);
      els.sampleBadge.hidden = img.kind !== 'sample';
      els.fileChip.title = `${dotTitle} · ${img.name}${rw > 0 ? `（${rw}×${rh} px）` : ''}`;
    }
    els.chipDot.className = 'chip-dot ' + dotClass;

    // 状态栏
    let statusKind = 'idle', statusText = '等待导入图片';
    if (img) {
      if (busyTrace) { statusKind = 'running'; statusText = hasResult ? '更新中 · 暂示上次结果' : '正在转换…'; }
      else if (ts === 'error') { statusKind = 'error'; statusText = hasResult ? '更新失败 · 暂示上次结果' : '转换失败'; }
      else if (ts === 'done' && hasResult) { statusKind = 'ok'; statusText = '转换完成'; }
      else { statusKind = 'idle'; statusText = hasResult ? '已就绪' : '准备转换…'; }
    }
    els.statDot.className = 'stat-dot is-' + statusKind;
    setStatusText(statusText);

    const itemIds = ['statClosed', 'statOpen', 'statNodes', 'statArcs'];
    for (const id of itemIds) els[id].hidden = !hasResult;
    if (hasResult) {
      const st = result.stats;
      setText(els.valClosed, String(st.closed));
      setText(els.valOpen, String(st.open));
      const count = getModel().looseEnds.length;
      els.statOpen.disabled = count === 0;
      els.statOpen.title = count ? ('点击标记或隐藏 ' + count + ' 个未连接端点') : '没有未连接的端点';
      els.statOpen.setAttribute('aria-pressed', String(state.showEnds && count > 0));
      setText(els.valNodes, String(st.nodes));
      setText(els.valArcs, String(st.arcs));
      if (st.layers.length) {
        const names = st.layers.slice(0, 4).join(' + ') + (st.layers.length > 4 ? ` +${st.layers.length - 4}` : '');
        setText(els.statLayers, `图层 ${names}`);
        els.statLayers.title = `图层：${st.layers.join('、')}`;
        els.statLayers.hidden = false;
      } else {
        els.statLayers.hidden = true;
      }
      els.statTime.hidden = false;
      const sec = (state.traceMs || result.traceMs || 0) / 1000;
      setText(els.valTime, `${sec.toFixed(2)} s`);
    } else {
      els.statLayers.hidden = true;
      els.statTime.hidden = true;
    }

    // 导出按钮
    const dimsValid = !!(state.dims && !state.dims.invalidW && !state.dims.invalidH);
    const dimsNonZero = !!(state.dims && ((state.dims.w > 0) || (state.dims.h > 0)));
    const traceFailed = state.traceStatus === 'error';
    const canExport = hasResult && !state.exportBusy && !busyTrace && !traceFailed && dimsValid && dimsNonZero;
    els.btnExport.disabled = !canExport;
    els.btnExport.classList.toggle('is-busy', state.exportBusy);
    els.exportIcon.hidden = state.exportBusy;
    els.exportSpinner.hidden = !state.exportBusy;
    setText(els.exportLabel, state.exportBusy ? '正在导出…' : (hasResult && busyTrace ? '更新中…' : '导出 DXF'));
    let exportTitle = '按当前结果与成品尺寸导出 DXF';
    if (state.exportBusy) exportTitle = '正在生成 DXF 文件…';
    else if (!hasResult) exportTitle = '转换完成后可导出 DXF';
    else if (busyTrace) exportTitle = '正在更新转换结果，完成后即可导出';
    else if (traceFailed) exportTitle = '当前参数转换失败，画布为上一次结果；请先重试成功再导出';
    else if (!dimsValid) exportTitle = '请先修正成品尺寸';
    else if (!dimsNonZero) exportTitle = '当前结果没有可导出的尺寸';
    els.btnExport.title = exportTitle;

    // 视图切换与缩放控件
    els.viewSwitch.hidden = !hasResult;
    els.zoomCtrl.hidden = !hasResult;
    for (const b of els.viewBtns) b.setAttribute('aria-checked', String(b.dataset.view === state.viewMode));
    els.board.classList.toggle('can-drag', !!(hasResult || hasPreview) && state.view.scale != null && !state.drag);

    els.btnResetAll.disabled = paramsEqual(state.params, DEFAULTS);
    syncDimsUi();
    syncHoverUi();
  }

  /* ═══════════════ 导出 ═══════════════ */

  function cancelExport() {
    state.exportTicket++;
    if (state.exportController) {
      try { state.exportController.abort(); } catch (_) { /* noop */ }
      state.exportController = null;
    }
    state.exportBusy = false;
  }

  function makeDxfName(name) {
    let base = String(name || '切图工坊').replace(/^.*[\\/]/, '');
    const dot = base.lastIndexOf('.');
    if (dot > 0) base = base.slice(0, dot);
    base = base.replace(/[\\/:*?"<>|\x00-\x1f]/g, '_').replace(/\s+/g, ' ').trim().slice(0, 64);
    if (!base) base = '切图工坊';
    const now = new Date();
    const p = (n) => String(n).padStart(2, '0');
    const stamp = `${now.getFullYear()}${p(now.getMonth() + 1)}${p(now.getDate())}-${p(now.getHours())}${p(now.getMinutes())}`;
    return `${base}_${stamp}.dxf`;
  }

  function triggerDownload(blob, filename) {
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = filename;
    a.style.display = 'none';
    document.body.appendChild(a);
    a.click();
    a.remove();
    window.setTimeout(() => { try { URL.revokeObjectURL(url); } catch (_) { /* noop */ } }, 2500);
  }

  async function handleExport() {
    if (state.exportBusy) return;
    const result = state.result;
    const d = state.dims;
    if (!result) return;
    if (state.traceStatus === 'pending' || state.traceStatus === 'running') return;
    if (state.traceStatus === 'error') { toast('当前参数转换失败，画布为上一次结果；请先重试转换成功后再导出。', 'error', 4400); return; }
    if (!d || d.invalidW || d.invalidH) { toast('请先修正成品宽度与高度，再导出 DXF。', 'error', 3600); return; }
    if (!(d.w > 0) && !(d.h > 0)) { toast('当前没有可导出的尺寸。', 'error', 3200); return; }
    const ticket = ++state.exportTicket;
    const controller = new AbortController();
    state.exportController = controller;
    const exportW = d.w, exportH = d.h;
    let exportTimedOut = false;
    const exportTimeoutId = window.setTimeout(() => { exportTimedOut = true; controller.abort(); }, EXPORT_TIMEOUT_MS);
    state.exportBusy = true;
    updateUi();
    try {
      let res;
      try {
        res = await fetch('/api/export', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ id: result.id, width: exportW, height: exportH }),
          signal: controller.signal,
        });
      } catch (err) {
        if (err && err.name === 'AbortError') {
          if (exportTimedOut) throw new Error('导出超时：服务长时间没有响应，请稍后重试。');
          return;
        }
        throw new Error('无法连接导出服务，请确认应用正在运行后重试。');
      }
      if (ticket !== state.exportTicket) return;
      if (!res.ok) {
        let msg = null;
        try {
          const j = await res.json();
          if (j && typeof j.error === 'string' && j.error.trim()) msg = j.error.trim();
        } catch (_) { /* ignore */ }
        throw new Error(msg || `导出失败（HTTP ${res.status}），请稍后重试。`);
      }
      const blob = await res.blob();
      if (ticket !== state.exportTicket) return;
      if (!blob || blob.size === 0) throw new Error('导出失败：服务返回了空文件。');
      const ctype = String(blob.type || '').toLowerCase();
      if (/json|text\/plain|text\/html/.test(ctype)) {
        let msg = null;
        try { const j = JSON.parse(await blob.text()); if (j && typeof j.error === 'string') msg = j.error; } catch (_) { /* ignore */ }
        throw new Error(msg || '导出失败：服务返回的不是 DXF 文件。');
      }
      const filename = makeDxfName(state.image ? state.image.name : '切图工坊');
      triggerDownload(blob, filename);
      toast(`已导出 ${filename} · ${formatDimNumber(exportW)} × ${formatDimNumber(exportH)} mm · ${bytesLabel(blob.size)}`, 'success', 4200);
    } catch (err) {
      if (ticket !== state.exportTicket) return;
      if (err && err.name === 'AbortError' && !exportTimedOut) return;
      if (exportTimedOut) err = new Error('导出超时：服务长时间没有响应，请稍后重试。');
      toast((err && err.message) ? err.message : '导出失败，请稍后重试。', 'error', 5200);
    } finally {
      window.clearTimeout(exportTimeoutId);
      if (ticket === state.exportTicket) {
        state.exportBusy = false;
        state.exportController = null;
        updateUi();
      }
    }
  }

  /* ═══════════════ 视图切换 ═══════════════ */

  function setView(mode) {
    if (!state.result) return;
    if (!['source', 'vector', 'overlay'].includes(mode)) return;
    if (state.viewMode === mode) return;
    state.viewMode = mode;
    for (const b of els.viewBtns) b.setAttribute('aria-checked', String(b.dataset.view === mode));
    requestRender();
  }

  /* ═══════════════ 画布尺寸更新 ═══════════════ */

  function resizeCanvas() {
    if (!els.stage || !els.board) return false;
    const rect = els.stage.getBoundingClientRect();
    const w = Math.max(1, Math.round(rect.width));
    const h = Math.max(1, Math.round(rect.height));
    const dpr = Math.min(window.devicePixelRatio || 1, 2.5);
    if (state.cssW === w && state.cssH === h && state.dpr === dpr && els.board.width === Math.round(w * dpr) && els.board.height === Math.round(h * dpr)) return false;
    state.cssW = w; state.cssH = h; state.dpr = dpr;
    els.board.width = Math.round(w * dpr);
    els.board.height = Math.round(h * dpr);
    return true;
  }
  function onResize() {
    resizeCanvas();
    if (!state.view.userMoved) applyAutoFit();
    updateUi();
    requestRender();
  }

  /* ═══════════════ 事件绑定 ═══════════════ */

  function bindStaticEvents() {
    // 工具栏与空状态
    els.btnImport.addEventListener('click', openPicker);
    els.btnSample.addEventListener('click', loadSample);
    els.btnEmptySample.addEventListener('click', loadSample);
    els.btnRetry.addEventListener('click', retryTrace);
    els.btnRetryBanner.addEventListener('click', retryTrace);
    els.btnErrorImport.addEventListener('click', openPicker);
    els.btnDismissWarn.addEventListener('click', () => {
      state.warningsDismissed = true;
      updateUi();
    });
    els.btnResetAll.addEventListener('click', () => {
      if (paramsEqual(state.params, DEFAULTS)) return;
      state.params = { ...DEFAULTS };
      updateParamsUi();
      if (state.image) {
        if (state.result && paramsKey(state.params) === state.result.key) {
          clearDebounce(); abortActiveTrace(); stopElapsedTimer(); cancelExport();
          state.traceTicket++;
          state.traceStatus = 'done'; state.traceError = null;
          updateUi(); requestRender();
        } else {
          scheduleRetrace(240);
        }
      }
      toast('参数已恢复默认值', 'info', 1800);
    });

    els.btnExport.addEventListener('click', handleExport);

    // 文件选择
    els.fileInput.addEventListener('change', () => {
      const f = els.fileInput.files && els.fileInput.files[0];
      try { els.fileInput.value = ''; } catch (_) { /* noop */ }
      if (f) selectFile(f);
    });

    // 空状态点击与键盘打开
    els.emptyOpen.addEventListener('click', openPicker);
    els.emptyOpen.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); openPicker(); }
    });
    els.emptyOpen.addEventListener('mouseenter', () => els.emptyOpen.classList.add('is-hover'));
    els.emptyOpen.addEventListener('mouseleave', () => els.emptyOpen.classList.remove('is-hover'));

    // 视图切换
    els.viewSwitch.addEventListener('click', (e) => {
      const target = e.target instanceof Element ? e.target.closest('[data-view]') : null;
      if (!target) return;
      setView(target.dataset.view);
    });

    // 缩放控件
    els.zoomCtrl.addEventListener('click', (e) => {
      const target = e.target instanceof Element ? e.target.closest('[data-zoom]') : null;
      if (!target) return;
      const action = target.dataset.zoom;
      if (action === 'in') zoomAt(1.25, null, null);
      else if (action === 'out') zoomAt(0.8, null, null);
      else if (action === 'fit') { fitView(); requestRender(); }
    });

    // 画布：滚轮缩放、拖动平移、双击适配、悬停读数
    els.board.addEventListener('wheel', (e) => {
      if (!(state.result || (state.image && state.image.localImg))) return;
      e.preventDefault();
      const rect = els.board.getBoundingClientRect();
      const sx = e.clientX - rect.left, sy = e.clientY - rect.top;
      const raw = e.deltaMode === 1 ? e.deltaY * 16 : (e.deltaMode === 2 ? e.deltaY * 240 : e.deltaY);
      const delta = clamp(raw, -400, 400);
      if (!delta) return;
      zoomAt(Math.exp(-delta * 0.0015), sx, sy);
      if (state.result) {
        const content = contentRect();
        if (sx >= content.x && sx <= content.x + content.w && sy >= content.y && sy <= content.y + content.h) updateHoverFromPointer(sx, sy);
        else clearHover();
      }
    }, { passive: false });

    els.board.addEventListener('pointerdown', (e) => {
      if (e.pointerType === 'mouse' && e.button !== 0) return;
      if (!(state.result || (state.image && state.image.localImg)) || !(state.view.scale > 0)) return;
      state.drag = { pointerId: e.pointerId, lastX: e.clientX, lastY: e.clientY, moved: false };
      try { els.board.setPointerCapture(e.pointerId); } catch (_) { /* noop */ }
      els.board.classList.add('is-dragging');
      els.board.classList.remove('can-drag');
      state.hover = null;
      syncHoverUi();
      requestRender();
    });
    els.board.addEventListener('pointermove', (e) => {
      const rect = els.board.getBoundingClientRect();
      const sx = e.clientX - rect.left, sy = e.clientY - rect.top;
      if (state.drag && e.pointerId === state.drag.pointerId) {
        const dx = e.clientX - state.drag.lastX, dy = e.clientY - state.drag.lastY;
        if (dx || dy) {
          state.drag.lastX = e.clientX;
          state.drag.lastY = e.clientY;
          state.drag.moved = true;
          state.view.panX += dx;
          state.view.panY += dy;
          state.view.userMoved = true;
          updateZoomLabel();
          requestRender();
        }
        return;
      }
      if (e.pointerType === 'mouse' || e.pointerType === 'pen') updateHoverFromPointer(sx, sy);
    });
    const endDrag = (e) => {
      if (!state.drag) return;
      if (e && e.pointerId !== undefined && e.pointerId !== state.drag.pointerId) return;
      const id = state.drag.pointerId;
      state.drag = null;
      els.board.classList.remove('is-dragging');
      try { els.board.releasePointerCapture(id); } catch (_) { /* noop */ }
      els.board.classList.toggle('can-drag', !!(state.result || (state.image && state.image.localImg)) && state.view.scale != null);
    };
    els.board.addEventListener('pointerup', endDrag);
    els.board.addEventListener('pointercancel', endDrag);
    els.board.addEventListener('lostpointercapture', () => {
      if (state.drag) {
        state.drag = null;
        els.board.classList.remove('is-dragging');
        els.board.classList.toggle('can-drag', !!(state.result || (state.image && state.image.localImg)) && state.view.scale != null);
      }
    });
    els.board.addEventListener('pointerleave', () => { if (!state.drag) clearHover(); });
    els.board.addEventListener('dblclick', () => {
      if (!(state.result || (state.image && state.image.localImg))) return;
      fitView();
      requestRender();
    });

    // 侧栏事件代理：说明、重置参数、预设、模式
    els.sidebarScroll.addEventListener('click', (e) => {
      if (!(e.target instanceof Element)) return;
      const helpBtn = e.target.closest('[data-help]');
      if (helpBtn && els.sidebarScroll.contains(helpBtn)) {
        const panel = document.getElementById(helpBtn.dataset.help);
        if (panel) {
          const willOpen = panel.hidden;
          panel.hidden = !willOpen;
          helpBtn.setAttribute('aria-expanded', String(willOpen));
          if (willOpen) {
            window.requestAnimationFrame(() => {
              try { panel.scrollIntoView({ block: 'nearest' }); } catch (_) { /* noop */ }
            });
          }
        }
        return;
      }
      const resetBtn = e.target.closest('[data-reset-param]');
      if (resetBtn && els.sidebarScroll.contains(resetBtn)) {
        const key = resetBtn.dataset.resetParam;
        if (key === 'mode') setParams({ mode: DEFAULTS.mode });
        else if (Object.prototype.hasOwnProperty.call(DEFAULTS, key)) setParams({ [key]: DEFAULTS[key] });
        return;
      }
      const presetBtn = e.target.closest('[data-preset]');
      if (presetBtn && els.presetGrid.contains(presetBtn)) {
        const name = presetBtn.dataset.preset;
        if (PRESETS[name]) setParams({ ...PRESETS[name].params });
        return;
      }
      const modeBtn = e.target.closest('[data-mode]');
      if (modeBtn && els.modeGroup.contains(modeBtn)) {
        const mode = modeBtn.dataset.mode;
        if (mode && MODE_LABELS[mode]) setParams({ mode });
      }
    });

    // 数字参数输入
    for (const def of PARAM_DEFS) {
      const row = els.paramRows[def.key];
      if (!row) continue;
      if (def.type === 'toggle') {
        if (row.toggle) row.toggle.addEventListener('change', () => setParams({ [def.key]: row.toggle.checked }));
      } else {
        row.range.addEventListener('input', () => {
          const raw = Number(row.range.value);
          const val = def.fromSlider ? def.fromSlider(raw) : raw;
          row.num.classList.remove('is-invalid');
          row.num.setAttribute('aria-invalid', 'false');
          if (val !== state.params[def.key]) setParams({ [def.key]: val });
        });
        row.num.addEventListener('input', () => onNumberInput(def));
        row.num.addEventListener('blur', () => finalizeNumberInput(def));
        row.num.addEventListener('keydown', (e) => {
          if (e.key === 'Enter') { e.preventDefault(); row.num.blur(); }
          else if (e.key === 'Escape') {
            row.num.classList.remove('is-invalid');
            row.num.setAttribute('aria-invalid', 'false');
            row.num.value = formatParamInput(def, state.params[def.key]);
            row.num.blur();
          }
        });
        row.num.addEventListener('focus', () => { try { row.num.select(); } catch (_) { /* noop */ } });
      }
    }

    // 成品尺寸
    els.dimW.addEventListener('input', () => handleDimInput('w', els.dimW.value));
    els.dimH.addEventListener('input', () => handleDimInput('h', els.dimH.value));
    els.dimW.addEventListener('blur', () => finalizeDimInput('w'));
    els.dimH.addEventListener('blur', () => finalizeDimInput('h'));
    els.dimW.addEventListener('focus', () => { try { els.dimW.select(); } catch (_) { /* noop */ } });
    els.dimH.addEventListener('focus', () => { try { els.dimH.select(); } catch (_) { /* noop */ } });
    for (const input of [els.dimW, els.dimH]) {
      input.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') { e.preventDefault(); input.blur(); }
        else if (e.key === 'Escape') {
          if (state.dims) {
            const which = input === els.dimW ? 'w' : 'h';
            state.dims[which === 'w' ? 'invalidW' : 'invalidH'] = false;
            syncDimsUi(true);
            updateUi();
            input.blur();
          }
        }
      });
    }
    els.statOpen.addEventListener('click', () => {
      if (!state.result) return;
      state.showEnds = !state.showEnds;
      if (state.showEnds && state.viewMode === 'source') setView('overlay');
      updateUi();
      requestRender();
      if (state.showEnds) toast('橙色圆点标记未连接端点，仅供预览', 'info', 2400);
    });
    els.btnLock.addEventListener('click', toggleLock);
    els.btnResetDims.addEventListener('click', resetDims);
  }

  function bindWindowEvents() {
    window.addEventListener('resize', onResize);
    if (window.ResizeObserver && els.stage) {
      const ro = new ResizeObserver(() => { onResize(); });
      ro.observe(els.stage);
    }

    // 全局拖放
    const hasFiles = (e) => {
      const dt = e.dataTransfer;
      if (!dt || !dt.types) return false;
      for (let i = 0; i < dt.types.length; i++) if (String(dt.types[i]).toLowerCase() === 'files') return true;
      return false;
    };
    const showDrop = () => { if (els.dropOverlay) els.dropOverlay.hidden = false; };
    const hideDrop = () => { dragDepth = 0; if (els.dropOverlay) els.dropOverlay.hidden = true; };
    window.addEventListener('dragenter', (e) => {
      if (!hasFiles(e)) return;
      e.preventDefault();
      dragDepth++;
      showDrop();
    });
    window.addEventListener('dragover', (e) => {
      if (!hasFiles(e)) return;
      e.preventDefault();
      if (e.dataTransfer) { try { e.dataTransfer.dropEffect = 'copy'; } catch (_) { /* noop */ } }
      showDrop();
    });
    window.addEventListener('dragleave', (e) => {
      if (!hasFiles(e)) return;
      e.preventDefault();
      dragDepth = Math.max(0, dragDepth - 1);
      if (dragDepth === 0) hideDrop();
    });
    window.addEventListener('drop', (e) => {
      e.preventDefault();
      hideDrop();
      const files = e.dataTransfer && e.dataTransfer.files ? Array.from(e.dataTransfer.files) : [];
      if (files.length > 1) toast('一次只处理一张图片，已使用第一张。', 'info', 2600);
      if (files[0]) selectFile(files[0]);
    });

    // 粘贴截图 / 复制的图片
    window.addEventListener('paste', (e) => {
      const cd = e.clipboardData;
      if (!cd) return;
      let file = null;
      const files = cd.files ? Array.from(cd.files) : [];
      for (const f of files) {
        if (f && (isAcceptedFile(f) || String(f.type || '').startsWith('image/'))) { file = f; break; }
      }
      if (!file && cd.items) {
        for (const it of Array.from(cd.items)) {
          if (it && it.kind === 'file' && String(it.type || '').startsWith('image/')) {
            const f = it.getAsFile();
            if (f) { file = f; break; }
          }
        }
      }
      if (!file) return;
      e.preventDefault();
      selectFile(file, { pasted: true });
    });

    // 快捷键：1/2/3 切换视图，0 或 F 适配
    window.addEventListener('keydown', (e) => {
      if (e.defaultPrevented || e.ctrlKey || e.metaKey || e.altKey) return;
      const t = e.target;
      if (t && (t.tagName === 'INPUT' || t.tagName === 'TEXTAREA' || t.tagName === 'SELECT' || t.isContentEditable)) return;
      if (!state.result) return;
      if (e.key === '1') setView('source');
      else if (e.key === '2') setView('vector');
      else if (e.key === '3') setView('overlay');
      else if (e.key === '0' || e.key === 'f' || e.key === 'F') { fitView(); requestRender(); }
    });
  }

  /* ═══════════════ 启动 ═══════════════ */

  // 页面保活：服务端 15 分钟无活动会自动退出，页面可见时每 10 秒 ping 一次。
  function startKeepalive() {
    const ping = () => {
      if (document.hidden) return;
      fetch('/api/ping', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: '{}',
        keepalive: true,
      }).catch(() => { /* 服务不在时静默，用户操作请求会给出明确提示 */ });
    };
    window.setInterval(ping, 10000);
    document.addEventListener('visibilitychange', () => { if (!document.hidden) ping(); });
  }

  function init() {
    cacheEls();
    buildParamRows();
    bindStaticEvents();
    bindWindowEvents();
    startKeepalive();
    resizeCanvas();
    state.view.userMoved = false;
    applyAutoFit();
    renderWarnings();
    updateParamsUi();
    updateUi();
    requestRender();
    if (document.fonts && document.fonts.ready && document.fonts.ready.then) {
      document.fonts.ready.then(() => requestRender()).catch(() => { /* noop */ });
    }
    document.body.dataset.ready = '1';
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();
})();
