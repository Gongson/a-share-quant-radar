/* 大盘 · 行业 · 个股 三层量化雷达 — 静态前端骨架
 * 纯原生 JS，无外部依赖，不调用任何大模型。
 * 数据来源：server.mjs 注入到 #initial-data（占位符 __INITIAL_DATA__）的 JSON。
 * 重要：当前仅接入演示数据（quality.is_demo=true）；真实后端计算尚未完成。
 * 方案 A：当日方向由批处理锁定，前端只重算个股层评分 / 门槛 / 筛选 / 排序。
 */
(function (global) {
  'use strict';

  var VERSION = '0.1.0-demo';

  var GROUP_ORDER = ['trend', 'flow', 'sentiment', 'fundamental', 'risk'];
  var GROUP_META = {
    trend: { label: '趋势领导', short: '趋势', sign: 1 },
    flow: { label: '量价资金', short: '资金', sign: 1 },
    sentiment: { label: '短线情绪', short: '情绪', sign: 1 },
    fundamental: { label: '基本面验证', short: '基本面', sign: 1 },
    risk: { label: '风险强度', short: '风险', sign: -1 }
  };
  var GROUP_DESCRIPTIONS = {
    trend: 'B1–B5：相对强弱、趋势效率、均线结构、动量质量、突破形态。',
    flow: 'B6–B8：量价配合、大单资金、成交容量。',
    sentiment: 'B9–B11：龙虎榜席位、大宗交易/筹码、换手与波动结构。B9/B10 无事件时为 not_applicable，不计分。',
    fundamental: 'C1–C6：营收增长、业绩预告、盈利质量、资产负债、估值匹配、分析师预期。C6 无覆盖时为 missing。',
    risk: 'E1–E3：交易拥挤/波动、财务/治理软风险、事件/新闻软风险。风险组带负号进入综合分，分数越高越不利。'
  };
  var SCORE_META = {
    T: { label: '情绪温度', en: 'TEMPERATURE', desc: '量能、宽度、杠杆与资金/预期四个子项的加权热度。' },
    H: { label: '结构健康', en: 'BREADTH HEALTH', desc: '等权扩散、成交集中度、行业拥挤与抱团热度的反面。' },
    F: { label: '脆弱性', en: 'FRAGILITY', desc: '换手、两融水位、融资买入占比与交易拥挤的合成。' },
    V: { label: '估值安全垫', en: 'VALUATION CUSHION', desc: 'PE/PB 历史分位的反面；越高代表估值缓冲越厚。' },
    R: { label: '波动与分歧', en: 'VOLATILITY & DISPERSION', desc: '已实现波动、振幅、横截面离散度与风格分化的合成。' }
  };
  var TABS = [
    { key: 'final', label: '最终Top20' },
    { key: 'watch', label: '观察池' },
    { key: 'all', label: '完整候选' },
    { key: 'failed', label: '门槛外诊断' }
  ];
  var SORT_OPTIONS = [
    { value: 'composite_desc', label: '综合分 ↓' },
    { value: 'trend_desc', label: '趋势领导 ↓' },
    { value: 'flow_desc', label: '量价资金 ↓' },
    { value: 'sentiment_desc', label: '短线情绪 ↓' },
    { value: 'fundamental_desc', label: '基本面验证 ↓' },
    { value: 'risk_asc', label: '风险强度 ↑（越低越好）' },
    { value: 'coverage_desc', label: '覆盖率 ↓' },
    { value: 'ret5_desc', label: '5 日收益 ↓' },
    { value: 'ret20_desc', label: '20 日收益 ↓' },
    { value: 'composite_asc', label: '综合分 ↑' },
    { value: 'code_asc', label: '代码 ↑' }
  ];
  var SCORE_STATUS = { scored: true, proxy: true };
  var APPLICABLE_STATUS = { scored: true, proxy: true, missing: true };
  var STATUS_LABELS = {
    scored: '计分', proxy: '代理计分', missing: '缺失', not_applicable: '不适用',
    ignored: '忽略', info: '参考', pass: '通过', fail: '未通过', disabled: '已禁用'
  };
  var DIRECTION_STATUS = { 可执行: 'exec', 仅观察: 'watch', 回避: 'avoid', 门槛外: 'outside' };

  // ---------------------------------------------------------------- utils
  function isNum(v) {
    return typeof v === 'number' && isFinite(v);
  }
  function num(v, fallback) {
    if (isNum(v)) return v;
    if (typeof v === 'string' && v.trim() !== '' && isFinite(Number(v))) return Number(v);
    return fallback === undefined ? null : fallback;
  }
  function clamp(n, lo, hi) {
    n = Number(n);
    if (!isFinite(n)) return lo;
    return Math.min(hi, Math.max(lo, n));
  }
  function round1(n) {
    return Math.round((Number(n) + Number.EPSILON) * 10) / 10;
  }
  function fmtNum(v, digits) {
    digits = digits === undefined ? 1 : digits;
    var n = num(v);
    if (n === null) return 'N/A';
    return n.toFixed(digits);
  }
  function fmtInt(v) {
    var n = num(v);
    if (n === null) return '—';
    return Math.round(n).toLocaleString('en-US');
  }
  function fmtSigned(v, digits) {
    digits = digits === undefined ? 1 : digits;
    var n = num(v);
    if (n === null) return 'N/A';
    var abs = Math.abs(n).toFixed(digits);
    if (n > 0) return '+' + abs;
    if (n < 0) return '−' + abs;
    return (0).toFixed(digits);
  }
  function fmtSignedPct(v, digits) {
    digits = digits === undefined ? 2 : digits;
    var n = num(v);
    if (n === null) return 'N/A';
    var pct = n * 100;
    var abs = Math.abs(pct).toFixed(digits) + '%';
    if (pct > 0) return '+' + abs;
    if (pct < 0) return '−' + abs;
    return abs;
  }
  function shortNum(v) {
    var n = num(v);
    if (n === null) return '—';
    if (Number.isInteger(n)) return String(n);
    return String(Math.round(n * 100) / 100);
  }
  function esc(v) {
    if (v === null || v === undefined) return '';
    return String(v).replace(/[&<>"']/g, function (ch) {
      return ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[ch];
    });
  }
  function safeUrl(value) {
    if (typeof value !== 'string' || !value.trim()) return '';
    var raw = value.trim();
    if (!/^https?:\/\//i.test(raw)) return '';
    try {
      var u = new URL(raw);
      if (u.protocol !== 'http:' && u.protocol !== 'https:') return '';
      return u.href;
    } catch (err) {
      return '';
    }
  }
  function clone(obj) {
    return JSON.parse(JSON.stringify(obj));
  }
  function safeTone(tone) {
    var allowed = { good: 1, hot: 1, warm: 1, repair: 1, risk: 1, warn: 1, neutral: 1, cool: 1, muted: 1 };
    return allowed[tone] ? tone : 'neutral';
  }
  function countBy(list, fn) {
    var out = {};
    (list || []).forEach(function (item) {
      var k = fn(item);
      if (k === null || k === undefined) return;
      out[k] = (out[k] || 0) + 1;
    });
    return out;
  }

  // ------------------------------------------- legacy 5D grade (from pipeline)
  function gradeMetric(key, value) {
    var v = num(value, 50);
    if (key === 'T') {
      if (v >= 80) return { state: '过热', tone: 'risk', short: '高温' };
      if (v >= 60) return { state: '偏热', tone: 'hot', short: '偏热' };
      if (v >= 40) return { state: '中性', tone: 'neutral', short: '中性' };
      if (v >= 20) return { state: '偏冷', tone: 'cool', short: '偏冷' };
      return { state: '冰点', tone: 'cool', short: '冰点' };
    }
    if (key === 'H') {
      if (v >= 60) return { state: '扩散健康', tone: 'good', short: '扩散' };
      if (v >= 40) return { state: '结构中性', tone: 'neutral', short: '中性' };
      if (v >= 20) return { state: '结构收缩', tone: 'warn', short: '收缩' };
      return { state: '极度收缩', tone: 'risk', short: '极窄' };
    }
    if (key === 'F') {
      if (v >= 80) return { state: '高脆弱', tone: 'risk', short: '高脆弱' };
      if (v >= 60) return { state: '脆弱偏高', tone: 'warn', short: '偏高' };
      if (v >= 40) return { state: '中性', tone: 'neutral', short: '中性' };
      return { state: '低脆弱', tone: 'good', short: '低' };
    }
    if (key === 'V') {
      if (v >= 70) return { state: '安全垫厚', tone: 'good', short: '厚' };
      if (v >= 40) return { state: '安全垫中性', tone: 'neutral', short: '中性' };
      if (v >= 20) return { state: '安全垫偏薄', tone: 'warn', short: '偏薄' };
      return { state: '安全垫薄', tone: 'risk', short: '薄' };
    }
    if (key === 'R') {
      if (v >= 80) return { state: '高波动', tone: 'risk', short: '高波动' };
      if (v >= 60) return { state: '波动偏高', tone: 'warn', short: '偏高' };
      if (v >= 40) return { state: '波动中性', tone: 'neutral', short: '中性' };
      return { state: '低波/自满', tone: 'cool', short: '低波' };
    }
    return { state: '—', tone: 'neutral', short: '—' };
  }

  // ------------------------------------------------------------- catalog
  var catalogCache = typeof WeakMap !== 'undefined' ? new WeakMap() : null;

  function getCatalog(data) {
    if (catalogCache && catalogCache.has(data)) return catalogCache.get(data);
    var params = data.parameters || {};
    var raw = Array.isArray(params.indicator_catalog) ? params.indicator_catalog : [];
    var list = [];
    var byId = {};
    raw.forEach(function (item) {
      if (!item || !item.id || !GROUP_META[item.group]) return;
      var entry = {
        id: String(item.id),
        name: item.name ? String(item.name) : String(item.id),
        group: item.group,
        group_label: item.group_label || GROUP_META[item.group].label,
        note: item.note || ''
      };
      list.push(entry);
      byId[entry.id] = entry;
    });
    if (!list.length && data.stock && Array.isArray(data.stock.candidates) && data.stock.candidates[0]) {
      var first = data.stock.candidates[0].indicators || {};
      Object.keys(first).forEach(function (id) {
        var ind = first[id];
        if (ind && GROUP_META[ind.group]) {
          var entry2 = { id: id, name: ind.name || id, group: ind.group, group_label: ind.group_label || GROUP_META[ind.group].label, note: '' };
          list.push(entry2);
          byId[id] = entry2;
        }
      });
    }
    var byGroup = {};
    GROUP_ORDER.forEach(function (g) { byGroup[g] = []; });
    list.forEach(function (item) { byGroup[item.group].push(item); });
    var result = { list: list, byId: byId, byGroup: byGroup };
    if (catalogCache) catalogCache.set(data, result);
    return result;
  }

  // ---------------------------------------------------------- params
  function defaultFilters(data) {
    var base = {
      min_composite: 0, min_trend: 0, max_risk: 100, min_coverage: 0,
      role: 'all', direction: 'all', only_executable: false, only_gates_pass: false,
      search: '', display_top_n: 20, sort: 'composite_desc'
    };
    var src = (data.parameters && data.parameters.filters) || {};
    Object.keys(src).forEach(function (k) { base[k] = src[k]; });
    return base;
  }

  function makeParams(data) {
    var src = data.parameters || {};
    var p = clone(src);
    p.stock_weights = Object.assign({ trend: 40, flow: 25, sentiment: 15, fundamental: 10, risk: 10 }, p.stock_weights || {});
    var catalog = getCatalog(data);
    var weights = {};
    catalog.list.forEach(function (item) {
      var cur = (p.stock_indicator_weights || {})[item.id];
      weights[item.id] = {
        weight: cur && isNum(Number(cur.weight)) ? clamp(Number(cur.weight), 0, 3) : 1,
        enabled: !cur || cur.enabled !== false
      };
    });
    p.stock_indicator_weights = weights;
    p.hard_gates = p.hard_gates || {};
    p.hard_gates.e4 = Object.assign({
      min_adv_med_20: 2.0, min_ffmc: 60.0, min_listed_days: 120,
      block_suspended: true, block_consecutive_limit: true
    }, p.hard_gates.e4 || {});
    p.filters = defaultFilters(data);
    p.filters.display_top_n = clamp(Math.round(num(p.filters.display_top_n, 20)), 1, 20);
    p.filters.sort = normalizeSort(p.filters.sort);
    return p;
  }

  function filterControlValue(name, params) {
    // Returns the value for a filter control; used for syncing DOM -> state.
    var f = (params && params.filters) || {};
    switch (name) {
      case 'min_composite': return clamp(num(f.min_composite, 0), 0, 100);
      case 'min_trend': return clamp(num(f.min_trend, 0), 0, 100);
      case 'max_risk': return clamp(num(f.max_risk, 100), 0, 100);
      case 'min_coverage': return clamp(num(f.min_coverage, 0), 0, 100);
      case 'display_top_n': return clamp(Math.round(num(f.display_top_n, 20)), 1, 20);
      case 'only_executable': return f.only_executable === true;
      case 'only_gates_pass': return f.only_gates_pass === true;
      case 'search': return typeof f.search === 'string' ? f.search : '';
      case 'direction': return typeof f.direction === 'string' && f.direction ? f.direction : 'all';
      case 'role': return typeof f.role === 'string' && f.role ? f.role : 'all';
      case 'sort': return normalizeSort(f.sort);
      default: return undefined;
    }
  }

  // ------------------------------------------------------------ gates
  function evaluateGates(stock, params) {
    var e4c = (params.hard_gates && params.hard_gates.e4) || {};
    var price = stock.price || {};
    var minAdv = num(e4c.min_adv_med_20, 2.0);
    var minFfmc = num(e4c.min_ffmc, 60.0);
    var minListed = num(e4c.min_listed_days, 120);
    var items = [];
    function addNumeric(key, label, value, unit, threshold) {
      var missing = value === null || value === undefined;
      items.push({
        key: key, label: label, value: value, unit: unit, threshold: threshold,
        pass: missing ? false : value >= threshold, missing: missing, fixed: false
      });
    }
    addNumeric('adv_med_20', '20 日成交额中位数', num(price.adv_med_20), '亿元', minAdv);
    addNumeric('ffmc', '自由流通市值', num(price.ffmc), '亿元', minFfmc);
    addNumeric('listed_days', '上市交易日', num(price.listed_days), '日', minListed);
    var suspended = price.suspended === true;
    var limit = price.consecutive_limit === true;
    var blockSusp = e4c.block_suspended !== false;
    var blockLimit = e4c.block_consecutive_limit !== false;
    items.push({ key: 'suspended', label: '停牌拦截（固定）', value: suspended, unit: '', threshold: '禁止', pass: !(blockSusp && suspended), missing: false, fixed: true });
    items.push({ key: 'consecutive_limit', label: '连续封板拦截（固定）', value: limit, unit: '', threshold: '禁止', pass: !(blockLimit && limit), missing: false, fixed: true });
    var e4Reasons = [];
    items.forEach(function (it) {
      if (it.pass === true) return;
      if (it.key === 'suspended') e4Reasons.push('停牌固定拦截');
      else if (it.key === 'consecutive_limit') e4Reasons.push('连续封板固定拦截');
      else if (it.missing) e4Reasons.push(it.label + '缺失，无法确认 E4');
      else e4Reasons.push(it.label + ' ' + shortNum(it.value) + ' ' + it.unit + ' < 阈值 ' + shortNum(it.threshold) + ' ' + it.unit);
    });
    var e4Pass = items.every(function (it) { return it.pass === true; });
    var e5Ind = stock.indicators && stock.indicators.E5;
    var e5Pass = stock.hard_gates && typeof stock.hard_gates.e5_pass === 'boolean'
      ? stock.hard_gates.e5_pass
      : (e5Ind ? e5Ind.status === 'pass' : false);
    var e5Reasons = [];
    if (!e5Pass) {
      if (e5Ind && Array.isArray(e5Ind.items)) {
        e5Ind.items.forEach(function (it) {
          if (it.pass === false) {
            if (it.key === 'st') e5Reasons.push('ST / *ST / 退市风险警示');
            else e5Reasons.push((it.label || it.key) + (it.value !== undefined ? '：' + it.value : ''));
          }
        });
      }
      if (!e5Reasons.length && stock.hard_gates && Array.isArray(stock.hard_gates.e5_reasons)) {
        e5Reasons = stock.hard_gates.e5_reasons.slice();
      }
      if (!e5Reasons.length) e5Reasons.push('E5 固定门槛未通过（ST / 风险警示 / 非标准审计意见）');
    }
    var reasons = [];
    if (!e4Pass) reasons.push({ gate: 'E4', text: e4Reasons.join('；') });
    if (!e5Pass) reasons.push({ gate: 'E5', text: e5Reasons.join('；') });
    var summary = reasons.map(function (r) { return r.gate + '：' + r.text; }).join('；');
    return {
      e4_pass: e4Pass, e5_pass: e5Pass === true, pass: e4Pass && e5Pass === true,
      items: items, e4Reasons: e4Reasons, e5Reasons: e5Reasons, reasons: reasons,
      summary: summary || 'E4 / E5 通过（E4 按当前阈值重算，E5 固定只读）'
    };
  }

  // --------------------------------------------------- stock computation
  function emptyGroup(key, params, catalog) {
    return {
      key: key, label: GROUP_META[key].label, short: GROUP_META[key].short, sign: GROUP_META[key].sign,
      rawWeight: clamp(num(params.stock_weights && params.stock_weights[key], 0), 0, 60),
      score: null, available: false, weighted: false, usedWeight: 0, effectiveWeight: 0,
      contribution: 0, itemsCount: 0, totalCount: (catalog.byGroup[key] || []).length, items: []
    };
  }

  function computeStock(stock, data, params) {
    var catalog = getCatalog(data);
    var gates = evaluateGates(stock, params);
    var indicators = stock.indicators || {};
    var groups = {};
    var denominator = 0;
    var numerator = 0;
    var applicable = 0;
    var usable = 0;
    var missingIds = [];
    var naIds = [];
    var disabledIds = [];
    var applicableIds = [];

    catalog.list.forEach(function (item) {
      var ind = indicators[item.id];
      var status = ind && typeof ind === 'object' ? ind.status : 'missing';
      if (APPLICABLE_STATUS[status]) applicable++;
      if (SCORE_STATUS[status]) usable++;
      if (status === 'missing') missingIds.push(item.id);
      if (status === 'not_applicable') naIds.push(item.id);
      if (APPLICABLE_STATUS[status]) applicableIds.push(item.id);
    });
    var coverage = applicable > 0 ? Math.round((usable / applicable) * 1000) / 10 : null;

    GROUP_ORDER.forEach(function (key) {
      var meta = GROUP_META[key];
      var rawW = clamp(num(params.stock_weights && params.stock_weights[key], 0), 0, 60);
      var items = (catalog.byGroup[key] || []).map(function (item) {
        var ind = indicators[item.id];
        var status = ind && typeof ind === 'object' ? ind.status : 'missing';
        var score = ind && typeof ind === 'object' ? num(ind.score_0_100) : null;
        var setting = params.stock_indicator_weights && params.stock_indicator_weights[item.id];
        var enabled = !setting || setting.enabled !== false;
        var iw = enabled ? clamp(num(setting && setting.weight, 1), 0, 3) : 0;
        if (!enabled) disabledIds.push(item.id);
        var available = !!(enabled && SCORE_STATUS[status] && score !== null && iw > 0);
        return {
          id: item.id, name: item.name, group: key, groupLabel: meta.label, status: status,
          score: score, enabled: enabled, weight: iw, rawWeight: setting ? num(setting.weight, 1) : 1,
          available: available, share: 0, points: 0, edge: 0, raw: ind ? ind.raw_value : null,
          display: ind ? ind.display_value : '', note: ind ? ind.note : '', ind: ind || null
        };
      });
      var avail = items.filter(function (x) { return x.available; });
      var wsum = avail.reduce(function (s, x) { return s + x.weight; }, 0);
      var mean = (avail.length && wsum > 0) ? avail.reduce(function (s, x) { return s + x.score * x.weight; }, 0) / wsum : null;
      var weighted = mean !== null && rawW > 0;
      var group = {
        key: key, label: meta.label, short: meta.short, sign: meta.sign, rawWeight: rawW,
        score: mean, available: mean !== null, weighted: weighted,
        usedWeight: weighted ? rawW : 0, effectiveWeight: 0, contribution: 0,
        itemsCount: avail.length, totalCount: items.length, items: items
      };
      groups[key] = group;
      if (weighted) {
        denominator += rawW;
        numerator += meta.sign * rawW * mean;
      }
    });

    var composite = denominator > 0 ? numerator / denominator : null;
    if (composite !== null && !isFinite(composite)) composite = null;

    var flattened = [];
    GROUP_ORDER.forEach(function (key) {
      var g = groups[key];
      g.effectiveWeight = (denominator > 0 && g.weighted) ? g.rawWeight / denominator : 0;
      g.contribution = (denominator > 0 && g.weighted) ? g.sign * g.rawWeight * g.score / denominator : 0;
      var avail = g.items.filter(function (x) { return x.available; });
      var wsum = avail.reduce(function (s, x) { return s + x.weight; }, 0);
      avail.forEach(function (x) {
        x.share = wsum > 0 ? x.weight / wsum : 0;
        x.points = (denominator > 0 && g.weighted) ? g.sign * g.rawWeight * x.share * x.score / denominator : 0;
        x.edge = (denominator > 0 && g.weighted) ? g.sign * g.rawWeight * x.share * (x.score - 50) / denominator : 0;
        flattened.push(x);
      });
    });

    var positives = flattened.filter(function (x) { return x.group !== 'risk' && x.edge > 0.02; })
      .sort(function (a, b) { return b.edge - a.edge || (a.id < b.id ? -1 : 1); });
    var drags = flattened.filter(function (x) { return x.edge < -0.02; })
      .sort(function (a, b) { return a.edge - b.edge || (a.id < b.id ? -1 : 1); });

    var riskFlags = [];
    groups.risk.items.forEach(function (x) {
      if (x.available && x.score >= 55) {
        riskFlags.push({ level: x.score >= 70 ? 'high' : 'warn', text: x.name + ' ' + fmtNum(x.score, 1) + ' 分，' + (x.score >= 70 ? '偏高' : '略偏高') });
      }
    });
    if (!gates.e5_pass) riskFlags.unshift({ level: 'high', text: 'E5 固定门槛未通过：' + gates.e5Reasons.join('；') });
    if (!riskFlags.length) riskFlags.push({ level: 'info', text: '当前权重下风险组未出现 55 分以上的单项（风险组仍以负号计入综合分）。' });

    var marketPerm = (data.market && data.market.risk_gate && data.market.risk_gate.permission) || '仅观察';
    if (!DIRECTION_STATUS[marketPerm] || marketPerm === '门槛外') marketPerm = '仅观察';
    var permission = gates.pass ? marketPerm : '门槛外';

    var basePositives = positives.slice(0, 5);
    var baseDrags = drags.slice(0, 5);
    var base = {
      gates: gates, gatePass: gates.pass, permission: permission, coverage: coverage,
      applicable: applicable, usable: usable, groups: groups, composite: composite,
      denominator: denominator, indicators: flattened, basePositives: basePositives, baseDrags: baseDrags,
      riskFlags: riskFlags, missingIds: missingIds, naIds: naIds, disabledIds: disabledIds,
      applicableIds: applicableIds, directionReason: null, reasons: [], reasonTexts: []
    };
    base.reasons = assembleReasons(base);
    base.reasonTexts = base.reasons.map(function (r) { return r.text; });
    return base;
  }

  function assembleReasons(metrics) {
    var list = [];
    if (!metrics.gatePass) {
      metrics.gates.reasons.forEach(function (g) {
        list.push({ type: 'gate', gate: g.gate, text: '硬门槛未通过 · ' + g.gate + '：' + g.text, short: g.gate + ' 未通过' });
      });
    }
    var lowScore = metrics.composite !== null && metrics.composite < 25;
    if (lowScore) {
      list.push({ type: 'warn', text: '低分观察：综合分 ' + fmtNum(metrics.composite, 1) + '，当前权重与门槛下不具备入选优势，不包装为买入理由。', short: '低分观察' });
    } else if (metrics.composite !== null) {
      var positives = metrics.basePositives.slice(0, 3);
      positives.forEach(function (x) {
        list.push({
          type: 'positive',
          text: metrics.groups[x.group].label + '·' + x.name + ' ' + fmtNum(x.score, 1) + ' 分，加权贡献 ' + fmtSigned(x.points, 1) + ' 分（相对中性 ' + fmtSigned(x.edge, 1) + '）',
          short: metrics.groups[x.group].short + '·' + x.name + ' ' + fmtNum(x.score, 1)
        });
      });
      if (!positives.length) {
        list.push({ type: 'neutral', text: '当前权重下没有正贡献因子（相对中性 50 分）；仅按现有数据如实展示。', short: '无正贡献因子' });
      }
    }
    if (metrics.directionReason) list.push(metrics.directionReason);
    metrics.baseDrags.slice(0, 2).forEach(function (x) {
      if (x.group === 'risk') {
        list.push({
          type: 'drag',
          text: '风险·' + x.name + ' ' + fmtNum(x.score, 1) + ' 分，风险减项 ' + fmtSigned(x.points, 1) + ' 分（相对中性 ' + fmtSigned(x.edge, 1) + '）',
          short: '风险·' + x.name + ' ' + fmtNum(x.score, 1) + '（减项）'
        });
      } else {
        list.push({
          type: 'drag',
          text: metrics.groups[x.group].label + '·' + x.name + ' ' + fmtNum(x.score, 1) + ' 分，低于中性拖累 ' + Math.abs(x.edge).toFixed(1) + ' 分',
          short: metrics.groups[x.group].short + '·' + x.name + ' ' + fmtNum(x.score, 1) + '（拖累）'
        });
      }
    });
    return list;
  }

  function buildDirectionReason(row) {
    var dirs = row._dirs || [];
    var dir = null;
    dirs.forEach(function (d) { if (d.id === row.stock.primary_direction_id) dir = d; });
    var selectedCount = row._selectedCount || 0;
    if (!dir) {
      return { type: 'direction', text: '方向定位：未找到主方向信息（演示数据缺口）。', short: '方向 N/A' };
    }
    var prefix = dir.selected ? '锁定方向' : '候选方向（未入选，仅审计）';
    if (row.directionRank === null || row.directionRank === undefined) {
      return {
        type: 'direction',
        text: '方向定位：' + prefix + '「' + dir.name + '」第 ' + dir.rank + '/' + selectedCount + '（DirScore ' + fmtNum(dir.dir_score, 1) + '，批处理锁定）；当前无可用综合分，方向内排名 N/A。',
        short: '方向内排名 N/A'
      };
    }
    return {
      type: 'direction',
      text: '方向定位：' + prefix + '「' + dir.name + '」第 ' + dir.rank + '/' + selectedCount + '（DirScore ' + fmtNum(dir.dir_score, 1) + '，批处理锁定）；该方向内综合分第 ' + row.directionRank + '/' + row.directionCount + '（含门槛外候选）。',
      short: '方向内 ' + row.directionRank + '/' + row.directionCount
    };
  }

  // -------------------------------------------------------------- filters
  function passesFilters(row, filters) {
    var f = filters || {};
    var reasons = [];
    var search = String(f.search === undefined || f.search === null ? '' : f.search).trim().toLowerCase();
    if (search) {
      var hay = [row.code, row.name, row.role, row.stock.industry].concat(row.stock.direction_names || []).join(' ').toLowerCase();
      if (hay.indexOf(search) === -1) reasons.push('不匹配搜索 "' + search + '"');
    }
    if (f.direction && f.direction !== 'all') {
      var memberships = row.stock.direction_memberships || [row.stock.primary_direction_id];
      if (memberships.indexOf(f.direction) === -1) reasons.push('方向不符');
    }
    if (f.role && f.role !== 'all' && row.role !== f.role) reasons.push('角色不符');
    if (f.only_executable === true && row.permission !== '可执行') reasons.push('非可执行（' + row.permission + '）');
    if (f.only_gates_pass === true && !row.gatePass) reasons.push('未通过 E4/E5');
    var minC = num(f.min_composite, 0) || 0;
    if (minC > 0 && (row.composite === null || row.composite < minC)) reasons.push('综合分低于 ' + minC);
    var minT = num(f.min_trend, 0) || 0;
    if (minT > 0 && (row.groups.trend.score === null || row.groups.trend.score < minT)) reasons.push('趋势分低于 ' + minT);
    var maxR = num(f.max_risk, 100);
    if (maxR !== null && maxR < 100 && (row.groups.risk.score === null || row.groups.risk.score > maxR)) reasons.push('风险高于 ' + maxR);
    var minCov = num(f.min_coverage, 0) || 0;
    if (minCov > 0 && (row.coverage === null || row.coverage < minCov)) reasons.push('覆盖率低于 ' + minCov + '%');
    return { pass: reasons.length === 0, reasons: reasons };
  }

  // --------------------------------------------------------------- sorting
  function normalizeSort(sort) {
    if (sort === 'code_asc') return 'code_asc';
    if (typeof sort === 'string' && /^(ret5|ret20)_(asc|desc)$/.test(sort)) return sort;
    if (typeof sort === 'string' && /^(composite|trend|flow|sentiment|fundamental|risk|coverage)_(asc|desc)$/.test(sort)) return sort;
    return 'composite_desc';
  }
  function sortValue(row, key) {
    if (key === 'composite') return row.composite;
    if (key === 'coverage') return row.coverage;
    if (key === 'ret5') return row.stock && row.stock.price ? num(row.stock.price.ret_5) : null;
    if (key === 'ret20') return row.stock && row.stock.price ? num(row.stock.price.ret_20) : null;
    return row.groups && row.groups[key] ? row.groups[key].score : null;
  }
  function compareRows(a, b, sortKey) {
    sortKey = normalizeSort(sortKey);
    var parts = sortKey.split('_');
    var key = parts[0];
    var dir = parts[1] || 'desc';
    if (key === 'code') {
      return a.code < b.code ? -1 : a.code > b.code ? 1 : 0;
    }
    var va = sortValue(a, key);
    var vb = sortValue(b, key);
    var na = va === null || va === undefined || !isFinite(va);
    var nb = vb === null || vb === undefined || !isFinite(vb);
    if (na && nb) return codeCompare(a, b);
    if (na) return 1; // 缺失 / 不适用永远排最后，不补 0
    if (nb) return -1;
    if (va !== vb) return dir === 'asc' ? va - vb : vb - va;
    var ca = a.composite, cb = b.composite;
    if (ca !== cb) {
      if (ca === null || ca === undefined) return 1;
      if (cb === null || cb === undefined) return -1;
      return cb - ca;
    }
    return codeCompare(a, b);
  }
  function codeCompare(a, b) {
    return a.code < b.code ? -1 : a.code > b.code ? 1 : 0;
  }
  function sortRows(rows, sortKey) {
    return rows.slice().sort(function (a, b) { return compareRows(a, b, sortKey); });
  }

  // ------------------------------------------------------------ dashboard
  function computeDashboard(data, params) {
    params = params || makeParams(data);
    var filters = Object.assign(defaultFilters(data), params.filters || {});
    var catalog = getCatalog(data);
    var dirs = (data.industry && Array.isArray(data.industry.candidates)) ? data.industry.candidates : [];
    var selectedIds = (data.industry && Array.isArray(data.industry.selected)) ? data.industry.selected.slice() : [];
    if (!selectedIds.length) {
      selectedIds = dirs.filter(function (d) { return d.selected === true; }).map(function (d) { return d.id; });
    }
    var srcStocks = (data.stock && Array.isArray(data.stock.candidates)) ? data.stock.candidates : [];

    var rows = srcStocks.map(function (stock) {
      var metrics = computeStock(stock, data, params);
      var row = Object.assign({
        stock: stock, code: String(stock.code), name: stock.name || String(stock.code),
        role: stock.role || '待定', _dirs: dirs, _selectedCount: selectedIds.length,
        directionRank: null, directionCount: 0, rank: null, researchRank: null,
        directionMemberships: stock.direction_memberships || [stock.primary_direction_id]
      }, metrics);
      return row;
    });

    // direction-internal composite ranks (all candidates with a composite; gate failures included)
    rows.forEach(function (row) {
      var peers = rows.filter(function (r) {
        return r.stock.primary_direction_id === row.stock.primary_direction_id && r.composite !== null;
      }).sort(function (a, b) {
        if (b.composite !== a.composite) return b.composite - a.composite;
        return codeCompare(a, b);
      });
      row.directionCount = peers.length;
      row.directionRank = peers.length ? peers.findIndex(function (r) { return r.code === row.code; }) + 1 : null;
      row.directionReason = buildDirectionReason(row);
      row.reasons = assembleReasons(row);
      row.reasonTexts = row.reasons.map(function (r) { return r.text; });
    });

    var sortKey = normalizeSort(filters.sort);
    var sortedAll = sortRows(rows, sortKey);
    var passers = sortedAll.filter(function (r) { return r.gatePass && r.composite !== null; });
    var passersNoScore = sortedAll.filter(function (r) { return r.gatePass && r.composite === null; });
    var gateFailures = sortedAll.filter(function (r) { return !r.gatePass; });
    passers.forEach(function (r, i) { r.rank = i + 1; r.researchRank = i + 1; });
    passersNoScore.forEach(function (r) { r.rank = null; r.researchRank = null; });

    var topN = clamp(Math.round(num(filters.display_top_n, 20)), 1, 20);
    var topSet = passers.slice(0, topN);
    var watchSet = passers.slice(topN).concat(passersNoScore);

    function applyFilters(list) {
      return list.filter(function (r) { return passesFilters(r, filters).pass; });
    }
    var pools = { final: topSet, watch: watchSet, all: sortedAll, failed: gateFailures };
    var tabs = {};
    TABS.forEach(function (t) {
      var pool = pools[t.key] || [];
      var filtered = applyFilters(pool);
      tabs[t.key] = { key: t.key, label: t.label, rows: filtered, count: filtered.length, poolCount: pool.length };
    });

    // overview / summary uses the unfiltered research list (filters only change the displayed set)
    var executableTop = topSet.filter(function (r) { return r.permission === '可执行'; });
    var roles = countBy(topSet, function (r) { return r.role; });
    var groupAvgs = {};
    GROUP_ORDER.forEach(function (g) {
      var vals = topSet.map(function (r) { return r.groups[g].score; }).filter(isNum);
      groupAvgs[g] = vals.length ? vals.reduce(function (a, b) { return a + b; }, 0) / vals.length : null;
    });
    var covVals = topSet.map(function (r) { return r.coverage; }).filter(isNum);
    var coverageAvg = covVals.length ? covVals.reduce(function (a, b) { return a + b; }, 0) / covVals.length : null;
    var effectiveWeights = {};
    GROUP_ORDER.forEach(function (g) {
      effectiveWeights[g] = topSet.length
        ? topSet.reduce(function (sum, r) { return sum + (r.groups[g].effectiveWeight || 0); }, 0) / topSet.length
        : 0;
    });
    var missingCounts = {};
    var naCounts = {};
    topSet.forEach(function (r) {
      (r.missingIds || []).forEach(function (id) { missingCounts[id] = (missingCounts[id] || 0) + 1; });
      (r.naIds || []).forEach(function (id) { naCounts[id] = (naCounts[id] || 0) + 1; });
    });
    var activeFilters = [];
    if (String(filters.search || '').trim()) activeFilters.push('搜索');
    if (filters.direction && filters.direction !== 'all') activeFilters.push('方向');
    if (filters.role && filters.role !== 'all') activeFilters.push('角色');
    if (filters.only_executable) activeFilters.push('只看可执行');
    if (filters.only_gates_pass) activeFilters.push('只看 E4/E5 通过');
    if (num(filters.min_composite, 0) > 0) activeFilters.push('最低综合分');
    if (num(filters.min_trend, 0) > 0) activeFilters.push('最低趋势分');
    if (num(filters.max_risk, 100) < 100) activeFilters.push('最高风险');
    if (num(filters.min_coverage, 0) > 0) activeFilters.push('最低覆盖率');

    var passCount = rows.filter(function (r) { return r.gatePass; }).length;
    var summary = {
      researchCount: topSet.length, topN: topN, poolSize: passers.length,
      executableCount: executableTop.length, roles: roles,
      reps: topSet.slice(0, 4), groupAvgs: groupAvgs, coverageAvg: coverageAvg,
      effectiveWeights: effectiveWeights,
      missingCounts: missingCounts, naCounts: naCounts,
      displayFinalCount: tabs.final.count, activeFilters: activeFilters,
      gatePassCount: passCount, gateFailCount: gateFailures.length, forceFailedCount: passersNoScore.length
    };

    // funnel: fixed stages from JSON + live stages. Counts for data-derived stages are re-derived,
    // so E4 threshold changes are reflected immediately.
    var funnel = [];
    var fixedStages = (data.stock && Array.isArray(data.stock.funnel)) ? data.stock.funnel : [];
    fixedStages.forEach(function (stage) {
      var s = clone(stage || {});
      s.fixed = true;
      funnel.push(s);
    });
    function stageEl(key) {
      for (var i = 0; i < funnel.length; i++) if (funnel[i].key === key) return funnel[i];
      return null;
    }
    var stQualified = stageEl('qualified_directions');
    if (stQualified) {
      stQualified.count = dirs.length;
      stQualified.excluded = dirs.filter(function (d) { return selectedIds.indexOf(d.id) === -1; }).map(function (d) {
        return { name: d.name, reason: d.exclusion_reason || '未入选（未给出原因）' };
      });
      stQualified.excluded_count = stQualified.excluded.length;
    }
    var stLocked = stageEl('locked_directions');
    if (stLocked) {
      stLocked.count = selectedIds.length;
      stLocked.excluded = dirs.filter(function (d) { return selectedIds.indexOf(d.id) === -1; }).map(function (d) {
        return { name: d.name, reason: d.exclusion_reason || '未入选（未给出原因）' };
      });
      stLocked.excluded_count = stLocked.excluded.length;
    }
    var stCandidates = stageEl('direction_candidates');
    if (stCandidates) {
      stCandidates.count = srcStocks.length;
      stCandidates.excluded = [];
      stCandidates.excluded_count = 0;
    }
    var stGates = stageEl('gates_passed');
    if (stGates) {
      stGates.count = passCount;
      stGates.excluded = gateFailures.map(function (r) {
        return { name: r.name + '（' + r.code + '）', reason: r.gates.summary };
      });
      stGates.excluded_count = gateFailures.length;
    }

    funnel.push({
      key: 'research_top', label: '研究 TopN', count: topSet.length, fixed: false, dynamic: true,
      definition: '通过 E4/E5 且综合分可用的候选，按当前个股参数排序后取前 N（N = 展示 TopN；不补位）。权重与排序变化会改变入选项。',
      basis: '前端即时重算（仅个股层）',
      excluded_count: watchSet.length,
      excluded: watchSet.map(function (r) {
        return {
          name: r.name + '（' + r.code + '）',
          reason: r.rank ? '第 ' + r.rank + ' 名，超出展示 TopN=' + topN : '综合分不可用（无可用指标组或组权重全为 0）'
        };
      }),
      note: '权重只影响个股评分与排序；市场层与方向层不参与个股综合分。'
    });
    funnel.push({
      key: 'executable', label: '当前可执行', count: executableTop.length, fixed: false, dynamic: true,
      definition: '研究 TopN 中市场风险闸门允许标记为「可执行」的股票；仅观察 / 回避仍保留在研究清单中，但不标为可执行。',
      basis: '大盘风险闸门（只读）+ 研究 TopN',
      excluded_count: topSet.length - executableTop.length,
      excluded: topSet.filter(function (r) { return r.permission !== '可执行'; }).map(function (r) {
        return { name: r.name + '（' + r.code + '）', reason: '市场闸门：' + r.permission + '（不改写综合分）' };
      }),
      note: '市场状态只改变准入标签，不向个股综合分重复加分。'
    });
    var filteredOutOfTop = topSet.filter(function (r) { return !passesFilters(r, filters).pass; });
    funnel.push({
      key: 'displayed', label: '当前展示', count: tabs.final.count, fixed: false, dynamic: true,
      definition: '最终 Top20 页签在当前展示筛选下的可见数量。展示筛选只隐藏 / 显示，不改变研究 TopN 池，也不会把观察池股票提升进最终清单。',
      basis: '展示筛选（搜索 / 方向 / 角色 / 阈值）',
      excluded_count: filteredOutOfTop.length,
      excluded: filteredOutOfTop.map(function (r) {
        return { name: r.name + '（' + r.code + '）', reason: passesFilters(r, filters).reasons.join('、') };
      }),
      note: '筛选先于展示计数；被筛选隐藏的股票仍在完整候选 / 观察池页签中。'
    });

    return {
      data: data, params: params, filters: filters, rows: rows, sortedAll: sortedAll,
      passers: passers, passersNoScore: passersNoScore, gateFailures: gateFailures,
      topSet: topSet, watchSet: watchSet, topN: topN, sortKey: sortKey, tabs: tabs,
      summary: summary, funnel: funnel, dirs: dirs, selectedIds: selectedIds,
      catalog: catalog, marketPerm: (data.market && data.market.risk_gate && data.market.risk_gate.permission) || '仅观察'
    };
  }

  // ------------------------------------------------------------ exports
  var QR = {
    VERSION: VERSION,
    GROUP_ORDER: GROUP_ORDER,
    GROUP_META: GROUP_META,
    GROUP_DESCRIPTIONS: GROUP_DESCRIPTIONS,
    SCORE_META: SCORE_META,
    TABS: TABS,
    SORT_OPTIONS: SORT_OPTIONS,
    STATUS_LABELS: STATUS_LABELS,
    DIRECTION_STATUS: DIRECTION_STATUS,
    util: {
      isNum: isNum, num: num, clamp: clamp, round1: round1, fmtNum: fmtNum, fmtInt: fmtInt,
      fmtSigned: fmtSigned, fmtSignedPct: fmtSignedPct, shortNum: shortNum, clone: clone, countBy: countBy
    },
    esc: esc,
    safeUrl: safeUrl,
    safeTone: safeTone,
    gradeMetric: gradeMetric,
    getCatalog: getCatalog,
    defaultFilters: defaultFilters,
    makeParams: makeParams,
    filterControlValue: filterControlValue,
    evaluateGates: evaluateGates,
    computeStock: computeStock,
    assembleReasons: assembleReasons,
    passesFilters: passesFilters,
    normalizeSort: normalizeSort,
    compareRows: compareRows,
    sortRows: sortRows,
    computeDashboard: computeDashboard
  };

  global.QR = QR;

  // =====================================================================
  //  UI 层（仅在浏览器中运行；上面的 QR 引擎可在 Node 中单独测试）
  // =====================================================================
  var PILL_CLASSES = {
    good: 1, hot: 1, warm: 1, repair: 1, risk: 1, warn: 1, neutral: 1, cool: 1, muted: 1,
    info: 1, demo: 1, lock: 1, exec: 1, watch: 1, avoid: 1, outside: 1
  };
  var STOCK_VIEW_GROUPS = [
    { key: 'public', label: 'A1–A4 · 公开信息初筛 / 角色', ids: ['A1', 'A2', 'A3', 'A4'], open: false },
    { key: 'market', label: 'B1–B11 · 市场行为', ids: ['B1', 'B2', 'B3', 'B4', 'B5', 'B6', 'B7', 'B8', 'B9', 'B10', 'B11'], open: true },
    { key: 'fundamental', label: 'C1–C6 · 基本面验证', ids: ['C1', 'C2', 'C3', 'C4', 'C5', 'C6'], open: true },
    { key: 'event', label: 'D1–D5 · 事件新闻参考（不进综合分）', ids: ['D1', 'D2', 'D3', 'D4', 'D5'], open: false },
    { key: 'gate', label: 'E1–E5 · 软风险与硬门槛', ids: ['E1', 'E2', 'E3', 'E4', 'E5'], open: true }
  ];
  var ROLE_ORDER = ['趋势核心', '容量中军', '情绪先锋', '二线核心', '补涨', '跟风/待验证', '待定', '门槛外/人工复核'];
  var SERIES_META = {
    T: { label: '情绪温度 T', cls: 'c-T' },
    H: { label: '结构健康 H', cls: 'c-H' },
    F: { label: '脆弱性 F', cls: 'c-F' },
    V: { label: '估值安全垫 V', cls: 'c-V' },
    R: { label: '波动与分歧 R', cls: 'c-R' }
  };
  var state = {
    data: null, params: null, defaults: null, dash: null, activeTab: 'final',
    drawer: null, lastFocus: null, activeFunnelKey: null, followIndustryFilter: true,
    chartSeq: 0, chartSpecs: {}, chartSeries: ['T', 'H', 'F'], toastTimer: null,
    isDemo: true, paramsChanged: false, pendingDrawer: null, pendingFocusTab: null
  };
  var dom = {};

  function $(id) { return document.getElementById(id); }
  function detectDemo(data) {
    var q = data && data.quality;
    return !q || q.is_demo !== false;
  }
  function fmtDateTime(iso) {
    if (!iso) return '—';
    var s = String(iso);
    return s.length >= 16 ? s.slice(0, 16).replace('T', ' ') : s;
  }
  function pillClass(c) { return PILL_CLASSES[c] ? c : 'neutral'; }
  function tonePill(label, cls, extra) {
    return '<span class="pill pill-' + pillClass(cls) + (extra ? ' ' + extra : '') + '">' + esc(label) + '</span>';
  }
  function permClass(perm) { return DIRECTION_STATUS[perm] || 'outside'; }
  function permPill(perm) { return '<span class="pill pill-' + permClass(perm) + '">' + esc(perm || '门槛外') + '</span>'; }
  function dirStateTone(s) { return s === '确认热点' ? 'hot' : 'cool'; }
  function quickItem(label, value, valClass) {
    return '<span class="quick-item"><span class="ql">' + esc(label) + '</span><span class="qv ' + (valClass || '') + '">' + esc(value) + '</span></span>';
  }
  function showToast(msg, ms) {
    if (!dom.toast) return;
    dom.toast.textContent = msg;
    dom.toast.classList.add('is-show');
    if (state.toastTimer) clearTimeout(state.toastTimer);
    state.toastTimer = setTimeout(function () { dom.toast.classList.remove('is-show'); }, ms || 2600);
  }
  function prefersReducedMotion() {
    return !!(global.matchMedia && global.matchMedia('(prefers-reduced-motion: reduce)').matches);
  }
  function scrollToSection(id) {
    if (id === 'top') {
      if (global.scrollTo) global.scrollTo({ top: 0, behavior: prefersReducedMotion() ? 'auto' : 'smooth' });
      return;
    }
    var el = $(id);
    if (el && el.scrollIntoView) el.scrollIntoView({ behavior: prefersReducedMotion() ? 'auto' : 'smooth', block: 'start' });
  }
  function sortLabel(sortKey) {
    for (var i = 0; i < SORT_OPTIONS.length; i++) if (SORT_OPTIONS[i].value === normalizeSort(sortKey)) return SORT_OPTIONS[i].label;
    return normalizeSort(sortKey);
  }
  function mapSummary(map, sep) {
    var keys = Object.keys(map || {}).sort();
    if (!keys.length) return '无';
    return keys.map(function (k) { return k + '×' + map[k]; }).join(sep || ' / ');
  }

  // ------------------------------------------------------------ render main
  function renderMain() {
    if (!state.data) return;
    state.params.filters.sort = normalizeSort(state.params.filters.sort);
    state.params.filters.display_top_n = clamp(Math.round(num(state.params.filters.display_top_n, 20)), 1, 20);
    var dash = computeDashboard(state.data, state.params);
    state.dash = dash;
    state.paramsChanged = computeParamsChanged();
    if (!dash.tabs[state.activeTab] || dash.tabs[state.activeTab].count === 0) {
      var order = [state.activeTab, 'final', 'watch', 'all', 'failed'];
      for (var i = 0; i < order.length; i++) {
        if (dash.tabs[order[i]] && dash.tabs[order[i]].count > 0) { state.activeTab = order[i]; break; }
      }
    }
    renderStatus(dash);
    renderMarketCard(dash);
    renderIndustryCard(dash);
    renderStockCard(dash);
    renderConclusion(dash);
    renderFunnel(dash);
    renderTabs(dash);
    renderTable(dash);
    syncFilterControls();
    syncHash();
  }

  function numOr(v, fallback) { return isNum(v) ? v : fallback; }

  // ------------------------------------------------------------ status strip
  function renderStatus(dash) {
    var data = state.data, q = data.quality || {}, m = data.market || {};
    var demo = state.isDemo;
    dom.demoBadge.classList.toggle('is-live', !demo);
    dom.demoBadgeText.textContent = demo ? 'DEMO 演示数据' : '数据模式';
    dom.topAsOf.textContent = data.as_of || '—';
    dom.topAsOf.title = '生成时间 ' + (data.generated_at || '—');
    dom.statusTitle.textContent = demo
      ? 'DEMO 演示快照 · 真实后端计算待接入'
      : '统一快照已读取 · 请核对质量清单与限制';
    var chips = [
      tonePill('快照 ' + (data.snapshot_id || '—'), demo ? 'demo' : 'muted'),
      tonePill('生成 ' + fmtDateTime(data.generated_at), 'neutral'),
      tonePill('数据日 ' + (data.as_of || '—'), 'neutral'),
      tonePill(demo ? '数值为合成占位' : '权重状态：' + (q.weights_status || '未提供'), demo ? 'demo' : 'warn'),
      tonePill(demo ? '新闻 / 公告未接入' : '新闻覆盖见质量清单', 'muted'),
      tonePill(q.prototype_calibrated === true ? '已校准' : '原型未回测校准', q.prototype_calibrated === true ? 'good' : 'warn')
    ];
    if (dash.summary.activeFilters.length) chips.push(tonePill('展示筛选生效：' + dash.summary.activeFilters.join(' / '), 'info'));
    dom.statusChips.innerHTML = chips.join('');
    if (demo) {
      dom.statusNotice.textContent = q.demo_notice || data.demo_notice || '演示数据：全部为合成占位，不对应真实行情或投资结论；真实后端计算尚未接入。';
      dom.statusNotice.classList.remove('is-live');
    } else {
      dom.statusNotice.textContent = (q.limitations && q.limitations[0]) || '请以质量清单与限制为准。';
      dom.statusNotice.classList.add('is-live');
    }
    var quick = [];
    quick.push(quickItem('大盘', m.state ? m.state.title : '—', 'accent'));
    quick.push(quickItem('市场闸门', dash.marketPerm, permClass(dash.marketPerm) === 'exec' ? 'good' : permClass(dash.marketPerm) === 'avoid' ? 'risk' : ''));
    quick.push(quickItem('锁定方向', dash.selectedIds.length + ' 个', ''));
    quick.push(quickItem('研究 Top' + dash.topN, dash.summary.researchCount + ' 只', ''));
    quick.push(quickItem('可执行', dash.summary.executableCount + ' 只', 'good'));
    if (dash.summary.activeFilters.length) quick.push(quickItem('当前展示', dash.summary.displayFinalCount + ' 只', 'accent'));
    var reps = dash.summary.reps.slice(0, 3).map(function (r) { return r.name + ' ' + fmtNum(r.composite, 1); });
    quick.push(quickItem('代表', reps.length ? reps.join(' / ') : '当前参数下暂无', 'accent'));
    dom.quickLine.innerHTML = quick.join('');
  }

  // ------------------------------------------------------------ market card
  function renderMarketCard(dash) {
    var m = state.data.market || {};
    var scores = m.scores || {};
    var T = clamp(num(scores.T, 0), 0, 100);
    var stateInfo = m.state || {};
    var tone = safeTone(stateInfo.tone);
    var gate = m.risk_gate || {};
    var perm = gate.permission || dash.marketPerm;
    var gradeT = gradeMetric('T', T);
    var C = 2 * Math.PI * 48;
    var arc = (T / 100 * C).toFixed(1);
    var dims = ['H', 'F', 'V', 'R'].map(function (k) {
      var v = clamp(num(scores[k], 0), 0, 100);
      var g = gradeMetric(k, v);
      return '<div class="bar-row tone-' + safeTone(g.tone) + '" title="' + esc(SCORE_META[k].label + ' ' + g.state + '：' + SCORE_META[k].desc) + '">' +
        '<span class="bar-label">' + esc(SCORE_META[k].label) + '<span class="bar-state">' + esc(g.short) + '</span></span>' +
        '<div class="bar-track"><span class="bar-fill" style="width:' + v.toFixed(1) + '%"></span></div>' +
        '<span class="bar-val">' + fmtNum(v, 1) + '</span></div>';
    }).join('');
    var indicators = Array.isArray(m.indicators) ? m.indicators : [];
    var heat = indicators.map(function (ind) {
      var t = safeTone(ind.tone_class);
      var sc = num(ind.score, null);
      return '<span class="hc tone-' + t + '" title="' + esc((ind.id || '') + ' ' + (ind.name || '') + '：' + (sc === null ? 'N/A' : fmtNum(sc, 1)) + ' · ' + (ind.tone_label || '')) + '"></span>';
    }).join('');
    var conclusions = Array.isArray(m.conclusions) && m.conclusions.length
      ? m.conclusions.slice(0, 3)
      : [(stateInfo.title || '市场状态未知'), ((gate.reasons || []).join('；') || '风险闸门未提供原因'), '市场层只决定准入标签，不向个股综合分重复加分。'];
    var conclHtml = conclusions.map(function (c) { return '<li>' + esc(c) + '</li>'; }).join('');
    var count = indicators.length || 26;
    dom.marketCard.innerHTML =
      '<div class="card-head"><div class="layer-label"><span class="layer-index">01</span><span>大盘概览</span></div>' + tonePill(count + ' 项指标', 'neutral') + '</div>' +
      '<div class="market-hero">' +
        '<div class="ring-wrap tone-' + tone + '">' +
          '<svg viewBox="0 0 120 120" class="ring" aria-hidden="true">' +
            '<circle class="ring-track" cx="60" cy="60" r="48"></circle>' +
            '<circle class="ring-value" cx="60" cy="60" r="48" stroke-dasharray="' + arc + ' ' + C.toFixed(1) + '"></circle>' +
          '</svg>' +
          '<div class="ring-center"><strong>' + fmtNum(T, 1) + '</strong><span>情绪温度 T</span></div>' +
        '</div>' +
        '<div class="market-hero-main">' +
          '<div class="eyebrow-row"><span class="tone-text tone-' + tone + '">' + esc(gradeT.state) + '</span>' + tonePill('闸门 · ' + (perm || '—'), permClass(perm)) + '</div>' +
          '<h3 class="market-title">' + esc(stateInfo.title || '—') + '</h3>' +
          '<p class="market-stance" title="' + esc(stateInfo.stance || '') + '">' + esc(stateInfo.stance || '') + '</p>' +
        '</div>' +
      '</div>' +
      '<div class="dim-bars">' + dims + '</div>' +
      '<div class="gate-row"><span class="gate-label">风险闸门（只读）</span>' + tonePill(perm || '—', permClass(perm)) +
        '<span class="gate-reason" title="' + esc((gate.reasons || []).join('；')) + '">' + esc((gate.reasons || []).join('；') || '—') + '</span></div>' +
      '<div class="mini-heat-wrap"><div class="mini-heat-head"><span>' + count + ' 项指标摘要（6 类）</span><span class="mini-heat-sub">悬停看原值与分位</span></div>' +
        '<div class="mini-heat" role="img" aria-label="' + count + ' 项大盘指标热力摘要，打开大盘详解查看全部">' + heat + '</div></div>' +
      '<ul class="card-conclusions">' + conclHtml + '</ul>' +
      '<div class="card-foot"><span class="card-note">市场层只决定准入标签，不改个股分</span>' +
        '<button type="button" class="btn btn-card" data-action="open-market">打开大盘详解 <span aria-hidden="true">→</span></button></div>';
  }

  // ------------------------------------------------------------ industry card
  function dirRowHtml(d) {
    var meters = [
      { label: '热度', value: numOr(d.heat, numOr(d.hot, 0)), cls: 'hot', full: '热度' },
      { label: '情绪', value: numOr(d.sentiment, 0), cls: 'neutral', full: '情绪' },
      { label: '资金', value: numOr(d.flow, 0), cls: 'repair', full: '资金' },
      { label: '集中度', value: numOr(d.concentration, 0), cls: 'warn', full: '集中度' },
      { label: '风险安全', value: numOr(d.risk_safety, 0), cls: 'good', full: '风险安全' }
    ].map(function (m) {
      var v = clamp(m.value, 0, 100);
      return '<span class="meter-mini tone-' + m.cls + '" title="' + esc(m.full + ' ' + fmtNum(v, 1)) + '">' +
        '<span class="meter-label">' + esc(m.label) + '</span>' +
        '<span class="meter-track"><span class="meter-fill" style="width:' + v.toFixed(1) + '%"></span></span></span>';
    }).join('');
    var st = d.state || d.hot_state || '—';
    return '<button type="button" class="dir-row" data-action="open-industry" data-direction="' + esc(d.id) + '" title="' + esc('打开「' + (d.name || d.id) + '」方向详解并联动筛选底部个股表') + '">' +
      '<span class="dir-top"><span class="dir-rank">' + esc(d.rank || '—') + '</span>' +
      '<span class="dir-name">' + esc(d.name || d.id) + '</span>' +
      tonePill(st, dirStateTone(st)) +
      '<span class="dir-score" title="方向准入分 DirScore（行业层批处理锁定）">' + fmtNum(d.dir_score, 1) + '</span></span>' +
      '<span class="dir-bars">' + meters + '</span></button>';
  }

  function renderIndustryCard(dash) {
    var ind = state.data.industry || {};
    var dirs = Array.isArray(ind.candidates) ? ind.candidates : [];
    var selected = dirs.filter(function (d) { return dash.selectedIds.indexOf(d.id) !== -1; })
      .sort(function (a, b) { return num(a.rank, 99) - num(b.rank, 99); });
    var stockCount = (state.data.stock && Array.isArray(state.data.stock.candidates)) ? state.data.stock.candidates.length : 0;
    var rows = selected.slice(0, 5).map(dirRowHtml).join('') || '<p class="empty-note">当前没有锁定的方向。</p>';
    var conclusions = (Array.isArray(ind.conclusions) ? ind.conclusions : []).slice(0, 4);
    var conclHtml = conclusions.map(function (c) { return '<li>' + esc(c) + '</li>'; }).join('');
    var topId = selected.length ? selected[0].id : '';
    dom.industryCard.innerHTML =
      '<div class="card-head"><div class="layer-label"><span class="layer-index">02</span><span>行业概览</span></div>' + tonePill('最多 5 个方向', 'neutral') + '</div>' +
      '<div class="metric-line">' +
        '<div class="metric"><span>入选方向</span><strong>' + selected.length + '<small>/ ' + num(ind.max_selected, 5) + '</small></strong></div>' +
        '<div class="metric"><span>合格方向候选</span><strong>' + dirs.length + '</strong></div>' +
        '<div class="metric"><span>锁定候选股票</span><strong>' + stockCount + '</strong></div>' +
      '</div>' +
      '<div class="dir-list">' + rows + '</div>' +
      (conclHtml ? '<ul class="card-conclusions">' + conclHtml + '</ul>' : '') +
      '<div class="card-foot"><span class="card-note">当日方向由批处理锁定</span>' +
        (topId ? '<button type="button" class="btn btn-card" data-action="open-industry" data-direction="' + esc(topId) + '">打开行业详解 <span aria-hidden="true">→</span></button>' : '') +
      '</div>';
  }

  // ------------------------------------------------------------ stock card
  function renderStockCard(dash) {
    var s = dash.summary;
    var rolesHtml = Object.keys(s.roles).map(function (role) {
      return '<span class="role-chip">' + esc(role) + ' <b>' + s.roles[role] + '</b></span>';
    }).join('') || '<span class="empty-note">当前研究清单为空，暂无角色分布。</span>';
    var repsHtml = s.reps.map(function (r) {
      return '<button type="button" class="rep-row" data-action="open-stock" data-stock="' + esc(r.code) + '" data-from="card" title="' + esc('打开 ' + r.name + ' 的个股详解；不改变当前排序与筛选') + '">' +
        '<span class="rep-rank">' + esc(r.rank || '—') + '</span>' +
        '<span class="rep-name">' + esc(r.name) + '<small>' + esc(r.code) + ' · ' + esc(r.stock.market || '') + '</small></span>' +
        '<span class="rep-score">' + fmtNum(r.composite, 1) + '</span>' + permPill(r.permission) + '</button>';
    }).join('') || '<p class="empty-note">当前参数下没有通过门槛且综合分可用的股票。</p>';
    var groupRows = GROUP_ORDER.map(function (g) {
      var avg = s.groupAvgs[g];
      var meta = GROUP_META[g];
      var isRisk = g === 'risk';
      return '<div class="group-row g-' + g + (isRisk ? ' group-risk' : '') + '" title="' + esc('研究清单 ' + meta.label + ' 组均值（' + (avg === null ? 'N/A' : fmtNum(avg, 1)) + '）' + (isRisk ? '；风险组以减号进入综合分，越低越好' : '')) + '">' +
        '<span class="group-label">' + esc(meta.short) + (isRisk ? ' −' : '') + '</span>' +
        '<span class="group-track"><span class="group-fill" style="width:' + (avg === null ? 0 : clamp(avg, 0, 100)).toFixed(1) + '%"></span></span>' +
        '<span class="group-val">' + (avg === null ? 'N/A' : (isRisk ? '−' : '') + fmtNum(avg, 1)) + '</span></div>';
    }).join('');
    var covText = s.coverageAvg === null ? 'N/A' : fmtNum(s.coverageAvg, 1) + '%';
    var watchCount = dash.passers.length + dash.passersNoScore.length - dash.topSet.length;
    dom.stockCard.innerHTML =
      '<div class="card-head"><div class="layer-label"><span class="layer-index">03</span><span>个股概览</span></div>' + tonePill('E4 / E5 后取 TopN', 'neutral') + '</div>' +
      '<div class="metric-line">' +
        '<div class="metric"><span>研究清单 Top' + dash.topN + '</span><strong>' + s.researchCount + '<small>只</small></strong></div>' +
        '<div class="metric"><span>当前可执行</span><strong>' + s.executableCount + '<small>只</small></strong></div>' +
        '<div class="metric"><span>观察池</span><strong>' + watchCount + '<small>只</small></strong></div>' +
      '</div>' +
      '<div class="role-chips" aria-label="研究清单角色分布">' + rolesHtml + '</div>' +
      '<div class="rep-list" aria-label="代表股（按当前参数）">' + repsHtml + '</div>' +
      '<div class="group-dist" aria-label="研究清单组分数均值">' + groupRows + '</div>' +
      '<div class="coverage-line">研究清单平均覆盖 <strong>' + covText + '</strong> · 缺失 <strong>' + mapSummary(s.missingCounts, ' / ') + '</strong> · 不适用 <strong>' + mapSummary(s.naCounts, ' / ') + '</strong>（不补 0）' +
        (s.forceFailedCount ? ' · <span class="pill pill-warn">' + s.forceFailedCount + ' 只综合分 N/A</span>' : '') + '</div>' +
      '<div class="card-foot"><span class="card-note">' + (s.activeFilters.length ? '展示筛选生效中；页签按筛选计数' : '权重 / 阈值 / 筛选改动后即时重算') + '</span>' +
        '<button type="button" class="btn btn-card" data-action="open-top-stock">打开个股详解 <span aria-hidden="true">→</span></button></div>';
  }

  // ------------------------------------------------------------ conclusion strip
  function renderConclusion(dash) {
    var s = dash.summary;
    var m = state.data.market || {};
    var dirNames = dash.dirs.filter(function (d) { return dash.selectedIds.indexOf(d.id) !== -1; })
      .sort(function (a, b) { return num(a.rank, 99) - num(b.rank, 99); })
      .map(function (d) { return d.name || d.id; });
    var parts = [];
    parts.push('<strong>' + esc(m.state ? m.state.title : '—') + '</strong>');
    parts.push('市场闸门 <strong>' + esc(dash.marketPerm) + '</strong>');
    parts.push('锁定方向 <strong>' + dirNames.length + ' 个</strong>' + (dirNames.length ? '（' + esc(dirNames.join('、')) + '）' : ''));
    parts.push('研究 Top' + dash.topN + ' <strong>' + s.researchCount + ' 只</strong>，可执行 <strong>' + s.executableCount + ' 只</strong>');
    if (s.activeFilters.length) parts.push('展示筛选（' + esc(s.activeFilters.join(' / ')) + '）下页签显示 <strong>' + s.displayFinalCount + ' 只</strong>');
    var text = parts.join('<span class="concl-sep">·</span>');
    dom.conclusion.innerHTML =
      '<div class="conclusion-label"><span class="conclusion-kicker">当前结论摘要</span>' + (state.isDemo ? tonePill('DEMO 演示结论', 'demo') : '') + '</div>' +
      '<p class="conclusion-text">' + text + '。</p>' +
      '<div class="conclusion-side"><span class="lock-banner">当日方向由批处理锁定</span><span class="demo-inline">前端仅重算个股层 · 演示数据不作投资结论</span></div>';
  }

  // ------------------------------------------------------------ funnel
  function excludedChips(list) {
    if (!Array.isArray(list) || !list.length) return '<span class="excluded-empty">该阶段未列出排除项（演示可能只提供聚合数）。</span>';
    return '<div class="excluded-list">' + list.map(function (item) {
      if (typeof item === 'string') return '<span class="excluded-chip"><strong>' + esc(item) + '</strong></span>';
      return '<span class="excluded-chip"><strong>' + esc(item.name || '未命名') + '</strong><span>' + esc(item.reason || '') + '</span></span>';
    }).join('') + '</div>';
  }

  function renderFunnel(dash) {
    var funnel = dash.funnel || [];
    if (state.activeFunnelKey && !funnel.some(function (s) { return s.key === state.activeFunnelKey; })) state.activeFunnelKey = null;
    dom.funnelStages.innerHTML = funnel.map(function (s, idx) {
      var live = s.dynamic === true || (s.fixed === true && ['gates_passed', 'qualified_directions', 'locked_directions', 'direction_candidates'].indexOf(s.key) !== -1);
      var sub = '';
      if (s.excluded_count !== null && s.excluded_count !== undefined) {
        sub = s.excluded_count > 0 ? '<span class="funnel-sub excluded">排除 ' + fmtInt(s.excluded_count) + '</span>' : '<span class="funnel-sub">无排除</span>';
      } else if (s.dynamic) {
        sub = '<span class="funnel-sub">即时重算</span>';
      }
      var expanded = state.activeFunnelKey === s.key;
      return '<li class="funnel-item">' +
        '<button type="button" class="funnel-stage' + (expanded ? ' is-active' : '') + (s.dynamic ? ' is-dynamic' : '') + (s.fixed && live ? ' is-static-live' : '') + '" data-action="toggle-funnel" data-funnel="' + esc(s.key) + '" aria-expanded="' + (expanded ? 'true' : 'false') + '" title="' + esc((s.definition || s.label) + '（点击展开口径与排除原因）') + '">' +
          '<span class="funnel-count">' + fmtInt(s.count) + '</span>' +
          '<span class="funnel-label">' + esc(s.label || s.key) + '</span>' + sub +
        '</button>' +
        (idx < funnel.length - 1 ? '<span class="funnel-arrow" aria-hidden="true">→</span>' : '') +
      '</li>';
    }).join('');
    renderFunnelDetail();
  }

  function renderFunnelDetail() {
    var dash = state.dash;
    if (!dash || !state.activeFunnelKey) {
      dom.funnelDetail.hidden = true;
      dom.funnelDetail.innerHTML = '';
      return;
    }
    var stage = null;
    dash.funnel.forEach(function (s) { if (s.key === state.activeFunnelKey) stage = s; });
    if (!stage) { dom.funnelDetail.hidden = true; return; }
    var live = stage.dynamic === true;
    dom.funnelDetail.hidden = false;
    dom.funnelDetail.innerHTML =
      '<div class="funnel-detail-head">' + tonePill(live ? '即时重算' : '固定口径', live ? 'info' : 'muted') +
        '<span class="funnel-detail-title">' + esc(stage.label || stage.key) + ' · ' + fmtInt(stage.count) + (stage.excluded_count ? '（排除 ' + fmtInt(stage.excluded_count) + '）' : '') + '</span>' +
        '<button type="button" class="btn btn-ghost btn-sm funnel-detail-close" data-action="close-funnel">收起</button></div>' +
      '<div class="funnel-detail-body">' +
        '<div class="fd-block"><div class="fd-label">定义 / 口径</div><div class="fd-text">' + esc(stage.definition || '—') + '</div></div>' +
        '<div class="fd-block"><div class="fd-label">来源 / 是否可前端重算</div><div class="fd-text">' + esc(stage.basis || '—') + '</div></div>' +
        (stage.note ? '<div class="fd-block fd-wide"><div class="fd-label">说明</div><div class="fd-text">' + esc(stage.note) + '</div></div>' : '') +
        '<div class="fd-block fd-wide"><div class="fd-label">排除项 / 原因</div>' + excludedChips(stage.excluded) + '</div>' +
      '</div>';
  }

  // ------------------------------------------------------------ tabs
  function renderTabs(dash) {
    dom.tabs.innerHTML = TABS.map(function (t) {
      var tab = dash.tabs[t.key] || { count: 0, poolCount: 0 };
      var active = state.activeTab === t.key;
      var empty = tab.count === 0;
      return '<button type="button" class="tab' + (active ? ' is-active' : '') + '" role="tab" id="tab-' + t.key + '" aria-selected="' + (active ? 'true' : 'false') + '" data-action="switch-tab" data-tab="' + t.key + '" tabindex="' + (active ? '0' : '-1') + '"' + (empty && !active ? ' disabled' : '') + ' title="' + esc(t.label + '：当前展示 ' + tab.count + ' 只 / 池内 ' + tab.poolCount + ' 只') + '">' +
        esc(t.label) + '<span class="tab-count">' + tab.count + '</span></button>';
    }).join('');
  }

  // ------------------------------------------------------------ table
  function rowLines(row) {
    var reasons = row.reasons || [];
    var pos = reasons.filter(function (r) { return r.type === 'positive'; });
    var gateR = reasons.find(function (r) { return r.type === 'gate'; });
    var warnR = reasons.find(function (r) { return r.type === 'warn'; });
    var dragR = reasons.find(function (r) { return r.type === 'drag'; });
    var dirR = reasons.find(function (r) { return r.type === 'direction'; });
    var lines = [];
    if (gateR) {
      lines.push({ cls: 'is-gate', sign: '!', text: gateR.text });
      if (pos.length) lines.push({ cls: 'is-pos', sign: '+', text: pos[0].text });
    } else if (warnR) {
      lines.push({ cls: 'is-warn', sign: '!', text: warnR.text });
      if (dragR) lines.push({ cls: 'is-drag', sign: '−', text: dragR.text });
    } else {
      pos.slice(0, 2).forEach(function (r) { lines.push({ cls: 'is-pos', sign: '+', text: r.text }); });
      if (dragR) lines.push({ cls: 'is-drag', sign: '−', text: dragR.text });
      if (!lines.length && dirR) lines.push({ cls: 'is-dir', sign: '·', text: dirR.text });
      if (!lines.length) lines.push({ cls: 'is-dir', sign: '·', text: '当前参数下没有可展示的正 / 负贡献理由。' });
    }
    return lines;
  }

  function rowHtml(row, dash) {
    var active = state.drawer && state.drawer.type === 'stock' && state.drawer.id === row.code;
    var stock = row.stock || {};
    var price = stock.price || {};
    var g = row.groups;
    var rank = row.rank;
    var lineHtml = rowLines(row).map(function (l) {
      return '<div class="reason-line ' + l.cls + '"><span class="sign">' + l.sign + '</span><span>' + esc(l.text) + '</span></div>';
    }).join('');
    var fullTitle = (row.reasons || []).map(function (r) { return r.text; }).join(' | ');
    var memberships = stock.direction_memberships || [stock.primary_direction_id];
    var directionNames = stock.direction_names || [stock.primary_direction_name || row.stock.primary_direction_id || '—'];
    var more = memberships.length > 1 ? '<span class="dir-more" title="' + esc('同时属于：' + directionNames.join('、')) + '">+' + (memberships.length - 1) + ' 个方向成员</span>' : '';
    var primaryId = stock.primary_direction_id || memberships[0];
    var primaryName = stock.primary_direction_name || directionNames[0] || '—';
    var scoreTd = function (cls, value, neg) {
      if (value === null || value === undefined) return '<td class="num ' + cls + '"><span class="na">N/A</span></td>';
      return '<td class="num ' + cls + '"><span class="cell-score">' + (neg ? '<span class="neg">−</span>' : '') + fmtNum(value, 1) + '</span></td>';
    };
    var comp = row.composite === null
      ? '<td class="num col-composite"><span class="cell-score is-null">N/A</span></td>'
      : '<td class="num col-composite"><span class="cell-composite" title="当前参数下综合分（风险组带负号）">' + fmtNum(row.composite, 1) + '</span></td>';
    var cov = row.coverage === null
      ? '<td class="num col-coverage"><span class="na">N/A</span></td>'
      : '<td class="num col-coverage"><div class="coverage-cell" title="' + esc('可用 ' + row.usable + ' / 应适用 ' + row.applicable + '；缺失不补 0') + '"><span class="cell-score">' + fmtNum(row.coverage, 1) + '%</span><span class="cov-bar"><span style="width:' + clamp(row.coverage, 0, 100).toFixed(1) + '%"></span></span></div></td>';
    var p5 = num(price.ret_5, null), p20 = num(price.ret_20, null);
    var retTd = function (cls, v) {
      if (v === null) return '<td class="num ' + cls + '"><span class="na">N/A</span></td>';
      var k = v > 0 ? 'ret-up' : v < 0 ? 'ret-down' : 'ret-flat';
      return '<td class="num ' + cls + '"><span class="ret ' + k + '">' + fmtSignedPct(v, 2) + '</span></td>';
    };
    var gate = row.gates;
    return '<tr class="stock-row' + (active ? ' is-active' : '') + '" data-action="open-stock" data-stock="' + esc(row.code) + '" data-from="table">' +
      '<td class="num col-rank"><span class="rank-cell ' + (rank && rank <= dash.topN ? 'is-top' : rank ? '' : 'is-none') + '">' + (rank || '—') + '</span></td>' +
      '<td class="col-stock"><div class="stock-cell">' +
        '<button type="button" class="stock-link" data-action="open-stock" data-stock="' + esc(row.code) + '" data-from="table" title="' + esc('打开 ' + row.name + ' 的个股详解') + '">' + esc(row.name) + '</button>' +
        '<span class="stock-code">' + esc(row.code) + ' · ' + esc(stock.market || '') + '</span>' +
        '<span class="stock-badges">' + permPill(row.permission) + '<button type="button" class="mobile-reason-btn" data-action="open-stock" data-stock="' + esc(row.code) + '" data-from="table">理由 ›</button></span>' +
      '</div></td>' +
      '<td class="col-direction"><div class="dir-cell">' +
        '<button type="button" class="dir-chip" data-action="filter-direction" data-direction="' + esc(primaryId) + '" title="' + esc('按主方向「' + primaryName + '」筛选底部表') + '">' + esc(primaryName) + '</button>' + more +
      '</div></td>' +
      '<td class="col-role"><button type="button" class="role-chip-btn" data-action="filter-role" data-role="' + esc(row.role) + '" title="' + esc('按角色「' + row.role + '」筛选底部表') + '">' + esc(row.role) + '</button></td>' +
      comp +
      scoreTd('col-trend', g.trend.score, false) +
      scoreTd('col-flow', g.flow.score, false) +
      scoreTd('col-sentiment', g.sentiment.score, false) +
      scoreTd('col-fundamental', g.fundamental.score, false) +
      scoreTd('col-risk', g.risk.score, true) +
      cov +
      '<td class="col-reason"><div class="reason-cell" title="' + esc(fullTitle) + '">' + lineHtml + '</div></td>' +
      '<td class="col-gate"><div class="gate-cell" title="' + esc(gate.summary) + '">' +
        '<span class="gate-badge ' + (gate.e4_pass ? 'gate-pass' : 'gate-fail') + '">E4 ' + (gate.e4_pass ? '通过' : '未通过') + '</span>' +
        '<span class="gate-badge ' + (gate.e5_pass ? 'gate-pass' : 'gate-fail') + '">E5 ' + (gate.e5_pass ? '通过' : '未通过') + '</span>' +
      '</div></td>' +
      retTd('col-5d', p5) + retTd('col-20d', p20) +
      '<td class="col-mobile-reason"><button type="button" class="mobile-reason-btn" data-action="open-stock" data-stock="' + esc(row.code) + '" data-from="table" aria-label="' + esc('打开 ' + row.name + ' 的理由与详情') + '">理由 ›</button></td>' +
    '</tr>';
  }

  function updateSortIndicators(sortKey) {
    if (!dom.stockTable) return;
    var key = normalizeSort(sortKey).split('_')[0];
    var dir = normalizeSort(sortKey).split('_')[1] || 'desc';
    Array.prototype.forEach.call(dom.stockTable.querySelectorAll('thead th[data-sort-col]'), function (th) {
      var k = th.getAttribute('data-sort-col');
      var active = k === key;
      th.setAttribute('aria-sort', active ? (dir === 'asc' ? 'ascending' : 'descending') : 'none');
      var btn = th.querySelector('.th-sort');
      if (!btn) return;
      var ind = btn.querySelector('.sort-ind');
      if (active) {
        if (!ind) { ind = document.createElement('span'); ind.className = 'sort-ind'; ind.setAttribute('aria-hidden', 'true'); btn.appendChild(ind); }
        ind.textContent = dir === 'asc' ? '↑' : '↓';
      } else if (ind) {
        ind.parentNode.removeChild(ind);
      }
    });
  }

  function renderTable(dash) {
    var tab = dash.tabs[state.activeTab] || { rows: [], count: 0, poolCount: 0, label: state.activeTab };
    var rows = tab.rows || [];
    var e4 = state.params.hard_gates.e4;
    var meta = [];
    meta.push('页签 <b>' + esc(tab.label || state.activeTab) + '</b>');
    meta.push('显示 <b>' + rows.length + '</b> 只 / 池内 <b>' + tab.poolCount + '</b> 只');
    meta.push('排序 <b>' + esc(sortLabel(dash.sortKey)) + '</b>');
    meta.push('研究 TopN <b>' + dash.topN + '</b>');
    if (state.paramsChanged) meta.push('<span class="pill pill-warn">参数已调整 · 即时重算</span>');
    else meta.push('<span class="pill pill-muted">快照默认参数</span>');
    if (dash.summary.activeFilters.length) meta.push('<span class="pill pill-info">展示筛选：' + esc(dash.summary.activeFilters.join(' / ')) + '</span>');
    dom.tableMeta.innerHTML = meta.join('<span class="meta-sep">·</span>');

    dom.stockTbody.innerHTML = rows.map(function (r) { return rowHtml(r, dash); }).join('');
    updateSortIndicators(dash.sortKey);

    if (!rows.length) {
      dom.tableEmpty.hidden = false;
      dom.tableEmpty.innerHTML = '<strong>当前页签下没有可展示的股票</strong>' +
        '<p>可能是展示筛选过严、E4 阈值过高，或组权重全部为 0。筛选只改变显示集合，不会补位；被筛掉的门槛通过股票仍在观察池 / 完整候选页签中。</p>' +
        '<div><button type="button" class="btn btn-primary btn-sm" data-action="reset-filters">重置展示筛选</button> ' +
        '<button type="button" class="btn btn-ghost btn-sm" data-action="reset-params">重置全部参数</button></div>';
    } else {
      dom.tableEmpty.hidden = true;
      dom.tableEmpty.innerHTML = '';
    }
    dom.tableFoot.innerHTML =
      '<span>E4 阈值（实数）：ADV ≥ <span class="foot-strong">' + esc(shortNum(e4.min_adv_med_20)) + '</span> 亿 · 自由流通市值 ≥ <span class="foot-strong">' + esc(shortNum(e4.min_ffmc)) + '</span> 亿 · 上市 ≥ <span class="foot-strong">' + esc(shortNum(e4.min_listed_days)) + '</span> 日；停牌 / 连续封板固定拦截；E5 固定只读。</span>' +
      '<span>权重 / 阈值 / 排序变化只影响个股层：缺失与不适用显示 N/A，不补 0；不补位。</span>';
  }

  // ------------------------------------------------------------ footer meta
  function renderMethodMeta() {
    var data = state.data, q = data.quality || {};
    var src = Array.isArray(q.data_sources) ? q.data_sources : [];
    dom.methodSources.innerHTML = (src.length ? '<div class="source-list">' + src.map(function (s) {
      return '<div class="source-item"><span class="mark" aria-hidden="true"></span><div><b>' + esc(s.name || '未命名来源') + '</b><div>' + esc(s.note || '') + '</div></div></div>';
    }).join('') + '</div>' : '<p class="muted">未提供数据源清单。</p>') +
      '<p class="source-note">' + esc(q.is_demo === false ? '非演示模式：请核对真实快照的质量清单。' : '当前为演示模式，未调用任何真实数据源。') + '</p>';
    var run = q.last_run_check || {};
    var checks = Array.isArray(run.checks) ? run.checks : [];
    var notRun = Array.isArray(run.not_run) ? run.not_run : [];
    dom.methodRun.innerHTML = '<div class="kv-list">' +
      '<div class="kv-row"><span class="kv-key">最后运行</span><span class="kv-val">' + esc(fmtDateTime(run.at)) + ' · ' + esc(run.status || '—') + '</span></div>' +
      (run.summary ? '<div class="kv-row"><span class="kv-key">摘要</span><span class="kv-val">' + esc(run.summary) + '</span></div>' : '') +
      '</div>' +
      (checks.length ? '<div class="check-list" style="margin-top:8px">' + checks.map(function (c) {
        return '<div class="check-item"><span class="mark" aria-hidden="true"></span><span>' + esc(c) + '</span></div>';
      }).join('') + '</div>' : '') +
      (notRun.length ? '<div class="check-list" style="margin-top:8px">' + notRun.map(function (c) {
        return '<div class="check-item is-off"><span class="mark" aria-hidden="true"></span><span>未运行：' + esc(c) + '</span></div>';
      }).join('') + '</div>' : '');
    var limits = Array.isArray(q.limitations) ? q.limitations : [];
    dom.methodLimits.innerHTML = limits.length ? limits.map(function (l) { return '<li>' + esc(l) + '</li>'; }).join('') : '<li>未提供限制说明。</li>';
    dom.footerNote.textContent = (state.isDemo ? 'DEMO：本页为纯静态前端骨架，全部数值为合成演示数据；真实后端计算尚未接入，未部署。' : '') +
      ' 无外部依赖、不调用大模型、不请求外部接口。' + (q.source_links_note ? ' ' + q.source_links_note : '');
  }

  // ------------------------------------------------------------ drawer helpers
  function closeButtonHtml(label) {
    return '<button class="icon-btn" type="button" data-action="close-drawer" aria-label="' + esc(label) + '">' +
      '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true"><path d="M6 6l12 12M18 6L6 18"/></svg></button>';
  }
  function drawerShell(titleId, eyebrow, title, subHtml, bodyId, bodyHtml, closeLabel) {
    return '<div class="drawer-head"><div class="drawer-titles"><div class="drawer-eyebrow">' + esc(eyebrow) + '</div>' +
      '<h2 id="' + titleId + '">' + esc(title) + '</h2>' +
      (subHtml ? '<div class="drawer-sub">' + subHtml + '</div>' : '') +
      '</div>' + closeButtonHtml(closeLabel) + '</div>' +
      '<div class="drawer-body" id="' + bodyId + '">' + bodyHtml + '</div>';
  }
  function sectionHtml(title, body, asideHtml) {
    return '<section class="d-section"><div class="d-section-head"><h3>' + esc(title) + '</h3>' +
      (asideHtml ? '<span class="d-sub">' + asideHtml + '</span>' : '') + '</div>' + body + '</section>';
  }
  function statChip(label, value) {
    return '<span class="stat-chip">' + esc(label) + ' <b>' + esc(value) + '</b></span>';
  }
  function demoNotice(text) {
    return '<div class="notice notice-demo"><strong>DEMO 演示数据</strong> · ' + esc(text || '数值、公告与新闻均为合成占位，不对应真实标的或投资结论；真实后端计算尚未接入。') + '</div>';
  }

  // ------------------------------------------------------------ native SVG charts
  function buildLineChart(opts) {
    var W = 520, H = 232, ML = 40, MR = 12, MT = 12, MB = 28;
    var points = opts.points || [];
    var series = opts.series || [];
    var visibleKeys = opts.visibleKeys || series.map(function (s) { return s.key; });
    if (!points.length || !visibleKeys.length) return '<p class="empty-note">暂无图表数据。</p>';
    var n = points.length;
    var plotW = W - ML - MR, plotH = H - MT - MB;
    var yMin = num(opts.yMin, null), yMax = num(opts.yMax, null);
    if (yMin === null || yMax === null) {
      var vals = [];
      points.forEach(function (p) {
        series.forEach(function (s) {
          var v = num(p.values ? p.values[s.key] : null);
          if (v !== null) vals.push(v);
        });
      });
      if (!vals.length) return '<p class="empty-note">暂无图表数据。</p>';
      yMin = Math.min.apply(null, vals);
      yMax = Math.max.apply(null, vals);
      var pad = (yMax - yMin) || Math.max(1, Math.abs(yMax) * 0.05);
      yMin -= pad * 0.08;
      yMax += pad * 0.08;
    }
    if (yMax === yMin) { yMax += 1; yMin -= 1; }
    var xAt = function (i) { return n === 1 ? ML + plotW / 2 : ML + (i / (n - 1)) * plotW; };
    var yAt = function (v) { return MT + (1 - (v - yMin) / (yMax - yMin)) * plotH; };
    var ticks = Array.isArray(opts.yTicks) ? opts.yTicks : [0, 1, 2, 3, 4].map(function (i) { return yMin + (yMax - yMin) * i / 4; });
    var fmtTick = opts.formatTick || function (v) { return fmtNum(v, 1); };
    var grid = ticks.map(function (t) {
      var y = yAt(t);
      return '<line class="grid-line" x1="' + ML + '" y1="' + y.toFixed(1) + '" x2="' + (W - MR) + '" y2="' + y.toFixed(1) + '"></line>' +
        '<text class="axis-label" x="' + (ML - 6) + '" y="' + (y + 3.2).toFixed(1) + '" text-anchor="end">' + esc(fmtTick(t)) + '</text>';
    }).join('');
    var xLabelIdx = n === 1 ? [0] : (n === 2 ? [0, 1] : [0, Math.floor((n - 1) / 2), n - 1]);
    var xLabels = xLabelIdx.map(function (idx) {
      var anchor = idx === 0 ? 'start' : (idx === n - 1 ? 'end' : 'middle');
      var label = String(points[idx].label || '');
      var short = label.length >= 10 ? label.slice(5) : label;
      return '<text class="x-label" x="' + xAt(idx).toFixed(1) + '" y="' + (H - 8) + '" text-anchor="' + anchor + '">' + esc(short) + '</text>';
    }).join('');
    var lines = '';
    visibleKeys.forEach(function (key) {
      var meta = null;
      series.forEach(function (s) { if (s.key === key) meta = s; });
      if (!meta) return;
      var segs = [], cur = [];
      points.forEach(function (p, i) {
        var v = num(p.values ? p.values[key] : null);
        if (v === null) {
          if (cur.length) { segs.push(cur); cur = []; }
          return;
        }
        cur.push(xAt(i).toFixed(1) + ',' + yAt(v).toFixed(1));
      });
      if (cur.length) segs.push(cur);
      segs.forEach(function (seg) {
        if (seg.length === 1) {
          var xy = seg[0].split(',');
          lines += '<circle class="chart-dot ' + meta.cls + '" cx="' + xy[0] + '" cy="' + xy[1] + '" r="2.4"></circle>';
        } else {
          lines += '<polyline class="chart-line ' + meta.cls + '" points="' + seg.join(' ') + '"></polyline>';
        }
      });
    });
    state.chartSeq += 1;
    var id = 'chart-' + state.chartSeq;
    state.chartSpecs[id] = {
      id: id, points: points,
      series: series.filter(function (s) { return visibleKeys.indexOf(s.key) !== -1; }),
      format: opts.format || function (v) { return fmtNum(v, 1); },
      ml: ML, plotW: plotW, plotH: plotH, mt: MT
    };
    var svg = '<svg class="chart" viewBox="0 0 ' + W + ' ' + H + '" role="img" aria-label="' + esc(opts.ariaLabel || '图表') + '" preserveAspectRatio="xMidYMid meet">' +
      grid + xLabels + lines +
      '<line class="crosshair" x1="' + ML + '" y1="' + MT + '" x2="' + ML + '" y2="' + (MT + plotH) + '" style="display:none"></line>' +
      '<rect class="chart-hit" x="' + ML + '" y="' + MT + '" width="' + plotW + '" height="' + plotH + '" data-chart-id="' + id + '"></rect>' +
      '</svg>';
    return '<div class="chart-wrap" data-chart="' + id + '"><div class="chart-tooltip" hidden></div>' + svg + (opts.legendHtml || '') + '</div>';
  }

  function bindCharts(root) {
    if (!root) return;
    Array.prototype.forEach.call(root.querySelectorAll('.chart-hit'), function (hit) {
      var id = hit.getAttribute('data-chart-id');
      var spec = state.chartSpecs[id];
      if (!spec) return;
      var wrap = hit.closest('.chart-wrap');
      var tip = wrap ? wrap.querySelector('.chart-tooltip') : null;
      var cross = wrap ? wrap.querySelector('.crosshair') : null;
      function hide() {
        if (tip) tip.hidden = true;
        if (cross) cross.style.display = 'none';
      }
      hit.addEventListener('pointermove', function (ev) {
        if (ev.pointerType === 'touch') return;
        var rect = hit.getBoundingClientRect();
        if (!rect.width || !wrap) return;
        var n = spec.points.length;
        var rel = clamp((ev.clientX - rect.left) / rect.width, 0, 1);
        var idx = n > 1 ? Math.round(rel * (n - 1)) : 0;
        var p = spec.points[idx];
        if (cross) {
          cross.style.display = '';
          var x = spec.ml + (n > 1 ? (idx / (n - 1)) * spec.plotW : spec.plotW / 2);
          cross.setAttribute('x1', x.toFixed(1));
          cross.setAttribute('x2', x.toFixed(1));
        }
        if (tip) {
          tip.innerHTML = '<b>' + esc(p.label || '') + '</b>' + spec.series.map(function (s) {
            var v = num(p.values ? p.values[s.key] : null);
            return '<div class="tt-row ' + s.cls + '"><span><i></i>' + esc(s.label) + '</span><span>' + (v === null ? 'N/A' : esc(spec.format(v))) + '</span></div>';
          }).join('');
          tip.hidden = false;
          var wrapRect = wrap.getBoundingClientRect();
          var tw = tip.offsetWidth || 150;
          var left = clamp(ev.clientX - wrapRect.left, tw / 2 + 6, Math.max(tw / 2 + 6, wrapRect.width - tw / 2 - 6));
          tip.style.left = left.toFixed(0) + 'px';
        }
      });
      hit.addEventListener('pointerleave', hide);
      hit.addEventListener('pointercancel', hide);
    });
  }

  function historyChartHtml() {
    var m = state.data.market || {};
    var history = Array.isArray(m.history) ? m.history : [];
    if (!history.length) return '<p class="empty-note">暂无评分历史（演示数据缺失，不补 0）。</p>';
    var visible = state.chartSeries.filter(function (k) { return SERIES_META[k]; });
    if (!visible.length) visible = ['T'];
    var points = history.map(function (h) {
      return {
        label: h.date || '', values: {
          T: num(h.T, null), H: num(h.H, null), F: num(h.F, null), V: num(h.V, null), R: num(h.R, null)
        }
      };
    });
    var series = Object.keys(SERIES_META).map(function (k) { return { key: k, label: SERIES_META[k].label, cls: SERIES_META[k].cls }; });
    var latest = points[points.length - 1].values;
    var legend = series.map(function (s) {
      var on = visible.indexOf(s.key) !== -1;
      return '<button type="button" class="legend-item ' + s.cls + (on ? '' : ' is-off') + '" data-action="toggle-series" data-series="' + s.key + '" aria-pressed="' + (on ? 'true' : 'false') + '" title="' + esc((on ? '隐藏' : '显示') + ' ' + s.label) + '">' +
        '<span class="legend-dot ' + s.cls + '"></span>' + esc(s.label) +
        '<span class="legend-val">' + (isNum(latest[s.key]) ? fmtNum(latest[s.key], 1) : 'N/A') + '</span></button>';
    }).join('');
    return buildLineChart({
      points: points, series: series, visibleKeys: visible, yMin: 0, yMax: 100,
      yTicks: [0, 25, 50, 75, 100],
      format: function (v) { return fmtNum(v, 1); },
      formatTick: function (v) { return String(v); },
      ariaLabel: '最近 60 个交易日 T/H/F/V/R 五维评分历史（DEMO 演示数据）',
      legendHtml: '<div class="chart-legend" role="group" aria-label="切换评分曲线">' + legend + '</div>' +
        '<div class="chart-caption"><span>横轴：演示交易日（60 日）</span><span>点击图例显示 / 隐藏曲线；悬停查看当日五维值</span></div>'
    });
  }

  function stockChartHtml(row) {
    var price = (row.stock && row.stock.price) || {};
    var history = Array.isArray(price.history) ? price.history : [];
    var baseClose = null, baseDir = null;
    history.forEach(function (h) {
      if (baseClose === null && isNum(h.close) && h.close > 0) baseClose = h.close;
      if (baseDir === null && isNum(h.direction_index) && h.direction_index > 0) baseDir = h.direction_index;
    });
    if (!history.length || baseClose === null) return '<p class="empty-note">暂无足够的价格历史（演示数据缺失，不补 0）。</p>';
    var points = history.map(function (h) {
      return {
        label: h.date || '',
        values: {
          close: (isNum(h.close) && h.close > 0) ? h.close / baseClose * 100 : null,
          dir: (isNum(h.direction_index) && h.direction_index > 0 && baseDir) ? h.direction_index / baseDir * 100 : null
        }
      };
    });
    var last = points[points.length - 1].values;
    var series = [
      { key: 'close', label: '个股收盘（起点 = 100）', cls: 'c-close' },
      { key: 'dir', label: '方向指数（起点 = 100）', cls: 'c-dir' }
    ];
    var legend = '<span class="legend-item c-close"><span class="legend-dot c-close"></span>个股收盘（归一）<span class="legend-val">' + (last.close === null ? 'N/A' : fmtNum(last.close, 1)) + '</span></span>' +
      '<span class="legend-item c-dir"><span class="legend-dot c-dir"></span>方向指数（归一）<span class="legend-val">' + (last.dir === null ? 'N/A' : fmtNum(last.dir, 1)) + '</span></span>';
    var fmtValue = function (v) {
      var d = v - 100;
      return v.toFixed(1) + '（' + (d > 0 ? '+' : d < 0 ? '−' : '') + Math.abs(d).toFixed(1) + '%）';
    };
    return buildLineChart({
      points: points, series: series, visibleKeys: ['close', 'dir'],
      format: fmtValue,
      formatTick: function (v) {
        var d = v - 100;
        return (d > 0 ? '+' : d < 0 ? '−' : '') + Math.abs(d).toFixed(1) + '%';
      },
      ariaLabel: '60 日复权走势与方向指数归一化对比（DEMO 演示数据）',
      legendHtml: '<div class="chart-legend">' + legend + '</div>' +
        '<div class="chart-caption"><span>60 个演示交易日 · 起点归一为 100</span><span>相对强弱 = 个股归一值 ÷ 方向指数归一值；悬停查看日期与数值</span></div>'
    });
  }

  // ------------------------------------------------------------ param drawer
  function weightOutText(key) {
    var raw = num(state.params.stock_weights[key], 0);
    var eff = state.dash && state.dash.summary ? state.dash.summary.effectiveWeights[key] : null;
    if (state.dash && state.dash.summary && state.dash.summary.researchCount === 0) {
      return '—<small>原始 ' + shortNum(raw) + ' / 60</small>';
    }
    if (raw === 0) return '未计入<small>原始 0 / 60</small>';
    return '有效 ' + ((eff || 0) * 100).toFixed(1) + '%<small>原始 ' + shortNum(raw) + ' / 60</small>';
  }
  function presetActive(preset) {
    var w = state.params.stock_weights;
    return GROUP_ORDER.every(function (k) { return num(w[k], 0) === num(preset.weights ? preset.weights[k] : null, -1); });
  }
  function indicatorRowHtml(cat) {
    var s = state.params.stock_indicator_weights[cat.id] || { weight: 1, enabled: true };
    return '<div class="iw-row' + (s.enabled === false ? ' is-disabled' : '') + '" data-iw-row="' + esc(cat.id) + '">' +
      '<span class="iw-id">' + esc(cat.id) + '</span>' +
      '<span class="iw-name" title="' + esc(cat.name + ' · ' + (cat.note || '')) + '">' + esc(cat.name) + '</span>' +
      '<input type="range" data-param-indicator="' + esc(cat.id) + '" min="0" max="3" step="0.1" value="' + clamp(s.weight, 0, 3).toFixed(1) + '" aria-label="' + esc(cat.id + ' ' + cat.name + ' 相对权重') + '">' +
      '<span class="iw-value" data-iw-value="' + esc(cat.id) + '">×' + clamp(s.weight, 0, 3).toFixed(1) + '</span>' +
      '<input type="checkbox" data-indicator-enabled="' + esc(cat.id) + '"' + (s.enabled !== false ? ' checked' : '') + ' aria-label="' + esc('启用 ' + cat.id) + '" title="启用 / 禁用">' +
      '</div>';
  }
  function advancedGroupHtml(key) {
    var meta = GROUP_META[key];
    var items = (getCatalog(state.data).byGroup[key] || []);
    var equal = items.every(function (c) { var s = state.params.stock_indicator_weights[c.id]; return s && s.enabled !== false && Math.abs(num(s.weight, 1) - 1) < 1e-9; });
    return '<details class="advanced"><summary>' + esc(meta.label) + ' · ' + esc(key === 'risk' ? 'E1–E3' : key === 'fundamental' ? 'C1–C6' : key === 'trend' ? 'B1–B5' : key === 'flow' ? 'B6–B8' : 'B9–B11') +
      '<small>' + items.length + ' 项 · ' + (equal ? '组内等权' : '自定义权重') + '</small></summary>' +
      '<div class="advanced-body">' +
        '<div class="iw-head"><span>ID</span><span>指标</span><span>相对权重</span><span>值</span><span>启用</span></div>' +
        items.map(indicatorRowHtml).join('') +
      '</div></details>';
  }
  function paramFilterFieldsHtml() {
    var p = state.params.filters;
    return '<div class="filter-grid">' +
      '<label class="pfield pfield-wide"><span class="pfl">搜索（代码 / 名称 / 方向 / 角色）</span><input type="search" data-filter="search" value="' + esc(p.search || '') + '" placeholder="例如 DEMO01 / 机器人 / 趋势核心" autocomplete="off"></label>' +
      '<label class="pfield"><span class="pfl">方向</span><select data-filter="direction" aria-label="按方向筛选"></select></label>' +
      '<label class="pfield"><span class="pfl">角色</span><select data-filter="role" aria-label="按角色筛选"></select></label>' +
      '<label class="pfield"><span class="pfl">排序</span><select data-filter="sort" aria-label="排序方式"></select></label>' +
      '<label class="pfield"><span class="pfl">展示 TopN（1–20）</span><input type="number" data-filter="display_top_n" min="1" max="20" step="1" value="' + clamp(Math.round(num(p.display_top_n, 20)), 1, 20) + '"></label>' +
      '<label class="pfield"><span class="pfl">最低综合分（0–100）</span><input type="number" data-filter="min_composite" min="0" max="100" step="1" value="' + clamp(num(p.min_composite, 0), 0, 100) + '"></label>' +
      '<label class="pfield"><span class="pfl">最低趋势分（0–100）</span><input type="number" data-filter="min_trend" min="0" max="100" step="1" value="' + clamp(num(p.min_trend, 0), 0, 100) + '"></label>' +
      '<label class="pfield"><span class="pfl">最高风险强度（0–100）</span><input type="number" data-filter="max_risk" min="0" max="100" step="1" value="' + clamp(num(p.max_risk, 100), 0, 100) + '"></label>' +
      '<label class="pfield"><span class="pfl">最低覆盖率（0–100%）</span><input type="number" data-filter="min_coverage" min="0" max="100" step="1" value="' + clamp(num(p.min_coverage, 0), 0, 100) + '"></label>' +
      '<label class="pcheck"><input type="checkbox" data-filter="only_executable"' + (p.only_executable === true ? ' checked' : '') + '><span>只看可执行</span></label>' +
      '<label class="pcheck"><input type="checkbox" data-filter="only_gates_pass"' + (p.only_gates_pass === true ? ' checked' : '') + '><span>只看 E4 / E5 通过</span></label>' +
      '</div>';
  }
  function paramDrawerHtml() {
    var presets = (state.data.parameters && Array.isArray(state.data.parameters.presets)) ? state.data.parameters.presets : [];
    var e4 = state.params.hard_gates.e4;
    var presetHtml = presets.map(function (pr) {
      var w = pr.weights || {};
      return '<button type="button" class="preset-btn" data-action="choose-preset" data-preset="' + esc(pr.key) + '" title="' + esc(pr.note || '') + '">' +
        '<span>' + esc(pr.label || pr.key) + '</span><small>' + esc([w.trend, w.flow, w.sentiment, w.fundamental, w.risk].map(function (v) { return shortNum(v); }).join('/')) + '</small></button>';
    }).join('');
    var weightsHtml = GROUP_ORDER.map(function (key) {
      var meta = GROUP_META[key];
      var raw = clamp(num(state.params.stock_weights[key], 0), 0, 60);
      return '<div class="weight-row"><label class="w-label" for="gw-' + key + '">' + esc(meta.label) + '<small>' + (meta.sign < 0 ? '减项' : '') + '</small></label>' +
        '<input id="gw-' + key + '" type="range" data-param-weight="' + key + '" min="0" max="60" step="1" value="' + raw + '" aria-label="' + esc(meta.label + '原始组权重（0–60）') + '">' +
        '<output data-weight-out="' + key + '" for="gw-' + key + '">' + weightOutText(key) + '</output></div>';
    }).join('');
    var body = demoNotice('') +
      '<div class="notice notice-lock"><strong>当日方向由批处理锁定</strong>，前端参数只改变个股评分与筛选，不重新选方向。<br>' +
        '<span class="muted">方案 A：当日 5 个方向及其成员只读；行业 43 项、大盘 26 项、E5 均不可在前端修改。</span></div>' +
      '<div class="param-block"><div class="param-title">快捷预设</div>' +
        '<p class="param-desc">预设只作用于个股层五组权重，不重新选方向、不改 E4 / E5。权重后的数字为 趋势 / 资金 / 情绪 / 基本面 / 风险。</p>' +
        '<div class="preset-grid">' + presetHtml + '</div></div>' +
      '<div class="param-block"><div class="param-title">个股组权重</div>' +
        '<p class="param-desc">原始权重 0–60，自动归一。某组在当前股票上无可用指标、被禁用或原始权重为 0 时，不进入该股的分母；“有效”为研究清单内逐股有效权重的均值。</p>' +
        weightsHtml +
        '<div class="formula-box" id="paramFormula"></div></div>' +
      '<div class="param-block"><div class="param-title">高级单指标权重</div>' +
        '<p class="param-desc">默认组内等权。B / C / E1–E3 可设相对权重 0–3 并启用 / 禁用；E4 / E5 是硬门槛，权重为“不适用”，不能滑杆。缺失 / 不适用项不补 0、不当作负面。</p>' +
        GROUP_ORDER.map(advancedGroupHtml).join('') +
        '<div class="param-inline-actions"><button type="button" class="btn btn-ghost btn-sm" data-action="reset-indicator-weights">恢复组内等权</button></div></div>' +
      '<div class="param-block"><div class="param-title">E4 硬门槛（E5 固定只读）</div>' +
        '<p class="param-desc">只影响资格，不改变原始因子值。阈值下调会让原门槛外股票重新通过 E4；阈值上调会把已通过股票即时移出门槛外。</p>' +
        '<div class="threshold-row"><label for="gate-adv">最小 ADV 中位数<small>20 日成交额中位数</small></label><input id="gate-adv" type="number" data-gate="min_adv_med_20" min="0" max="500" step="0.1" value="' + shortNum(e4.min_adv_med_20) + '"><span class="unit">亿元</span></div>' +
        '<div class="threshold-row"><label for="gate-ffmc">最小自由流通市值<small>自由流通市值下限</small></label><input id="gate-ffmc" type="number" data-gate="min_ffmc" min="0" max="10000" step="1" value="' + shortNum(e4.min_ffmc) + '"><span class="unit">亿元</span></div>' +
        '<div class="threshold-row"><label for="gate-listed">最小上市交易日<small>上市交易日下限</small></label><input id="gate-listed" type="number" data-gate="min_listed_days" min="0" max="5000" step="1" value="' + shortNum(e4.min_listed_days) + '"><span class="unit">日</span></div>' +
        '<div class="threshold-note"><b>固定只读：</b>停牌、连续封板固定拦截；E5 的 ST / *ST / 退市风险警示与非标准审计意见固定拦截，不能把风险警示股重新放回可执行清单。</div></div>' +
      '<div class="param-block"><div class="param-title">展示筛选</div>' +
        '<p class="param-desc">筛选只改变显示集合，不会把观察池股票提升进最终清单，也不改方向池。最终 TopN = 通过门槛且综合分可用的候选按当前排序取前 N，不补位。</p>' +
        paramFilterFieldsHtml() + '</div>' +
      '<div class="param-footer"><button type="button" class="btn btn-primary" data-action="reset-params">恢复快照默认参数</button>' +
        '<button type="button" class="btn btn-ghost" data-action="close-drawer">关闭</button>' +
        '<span class="param-online" id="paramOnline">改动已即时生效</span></div>';
    return drawerShell('paramTitle', 'PARAMETERS · 方案 A', '参数设置', '只调个股层 · 改动即时重算 · 不重新选方向', 'paramBody', body, '关闭参数抽屉');
  }

  function updateParamsSummary() {
    if (!state.params) return;
    var dash = state.dash;
    // group weight sliders + outputs
    Array.prototype.forEach.call(dom.paramDrawer.querySelectorAll('[data-param-weight]'), function (el) {
      var key = el.getAttribute('data-param-weight');
      var raw = clamp(num(state.params.stock_weights[key], 0), 0, 60);
      if (document.activeElement !== el) el.value = String(raw);
      var out = dom.paramDrawer.querySelector('[data-weight-out="' + key + '"]');
      if (out) out.innerHTML = weightOutText(key);
    });
    // indicator sliders, values, enabled rows
    Array.prototype.forEach.call(dom.paramDrawer.querySelectorAll('[data-param-indicator]'), function (el) {
      var id = el.getAttribute('data-param-indicator');
      var s = state.params.stock_indicator_weights[id] || { weight: 1, enabled: true };
      if (document.activeElement !== el) el.value = clamp(s.weight, 0, 3).toFixed(1);
      var val = dom.paramDrawer.querySelector('[data-iw-value="' + id + '"]');
      if (val) val.textContent = '×' + clamp(s.weight, 0, 3).toFixed(1);
      var cb = dom.paramDrawer.querySelector('[data-indicator-enabled="' + id + '"]');
      if (cb) cb.checked = s.enabled !== false;
      var row = dom.paramDrawer.querySelector('[data-iw-row="' + id + '"]');
      if (row) row.classList.toggle('is-disabled', s.enabled === false);
    });
    // gate inputs
    Array.prototype.forEach.call(dom.paramDrawer.querySelectorAll('[data-gate]'), function (el) {
      var key = el.getAttribute('data-gate');
      var val = num(state.params.hard_gates.e4[key], 0);
      if (document.activeElement !== el) el.value = shortNum(val);
    });
    // presets
    var presets = (state.data.parameters && Array.isArray(state.data.parameters.presets)) ? state.data.parameters.presets : [];
    presets.forEach(function (pr) {
      var btn = dom.paramDrawer.querySelector('[data-preset="' + pr.key + '"]');
      if (btn) btn.classList.toggle('is-active', presetActive(pr));
    });
    // advanced summaries (equal vs custom)
    Array.prototype.forEach.call(dom.paramDrawer.querySelectorAll('details.advanced'), function (d) {
      var idx = Array.prototype.indexOf.call(dom.paramDrawer.querySelectorAll('details.advanced'), d);
      var key = GROUP_ORDER[idx];
      if (!key) return;
      var items = getCatalog(state.data).byGroup[key] || [];
      var equal = items.every(function (c) { var s = state.params.stock_indicator_weights[c.id]; return s && s.enabled !== false && Math.abs(num(s.weight, 1) - 1) < 1e-9; });
      var small = d.querySelector('summary small');
      if (small) small.textContent = items.length + ' 项 · ' + (equal ? '组内等权' : '自定义权重');
    });
    // formula box
    var box = dom.paramDrawer.querySelector('#paramFormula');
    if (box) {
      var w = state.params.stock_weights;
      var terms = [
        shortNum(num(w.trend, 0)) + '×趋势', shortNum(num(w.flow, 0)) + '×资金', shortNum(num(w.sentiment, 0)) + '×情绪',
        shortNum(num(w.fundamental, 0)) + '×基本面', '− ' + shortNum(num(w.risk, 0)) + '×风险'
      ].join(' + ').replace('+ − ', '− ');
      var effLine = '';
      if (dash && dash.summary) {
        effLine = '<div class="f-line">研究清单平均有效权重：' +
          GROUP_ORDER.map(function (k) { return esc(GROUP_META[k].short) + ' ' + ((dash.summary.effectiveWeights[k] || 0) * 100).toFixed(1) + '%'; }).join(' / ') +
          '（' + (dash.summary.researchCount ? 'N=' + dash.summary.researchCount : '研究清单为空，暂无有效权重') + '）</div>';
      }
      box.innerHTML = '<div><b>公式</b>：Score = Σ(w<sub>g</sub> × 组内可用项加权均值) ÷ Σ(可用组权重)，风险组符号为 −1。</div>' +
        '<div class="f-line">当前原始权重：(' + esc(terms) + ') ÷ 可用组权重之和</div>' + effLine +
        '<div>缺失组 / 指标只在可用项上重归一，不补 0；单指标权重在组内归一。</div>';
    }
    var dirty = dom.paramDrawer.querySelector('#paramOnline');
    if (dirty) {
      dirty.textContent = state.paramsChanged ? '参数已调整 · 即时生效' : '改动已即时生效';
      dirty.classList.toggle('param-changed', state.paramsChanged);
    }
  }

  function syncParamsDrawer() {
    if (!state.params) return;
    if (dom.paramDrawer && dom.paramDrawer.querySelector('#paramBody')) {
      Array.prototype.forEach.call(dom.paramDrawer.querySelectorAll('[data-param-weight]'), function (el) {
        var key = el.getAttribute('data-param-weight');
        el.value = String(clamp(num(state.params.stock_weights[key], 0), 0, 60));
      });
      updateParamsSummary();
    }
    syncFilterControls();
    updateParamsSummary();
  }

  // ------------------------------------------------------------ market drawer
  function scoredIndicatorRow(ind) {
    var sc = num(ind.score, null);
    var tone = safeTone(ind.tone_class);
    var raw = ind.display_value !== undefined && ind.display_value !== null && ind.display_value !== '' ? ind.display_value : ind.raw_value;
    return '<div class="ind-row"><span class="ind-id">' + esc(ind.id) + '</span>' +
      '<div class="ind-main"><span class="ind-name">' + esc(ind.name || ind.id) + '</span><span class="ind-meta">' +
      (raw !== null && raw !== undefined && raw !== '' ? '<span class="raw">' + esc(raw) + '</span>' : '') +
      (ind.note ? (raw !== null && raw !== undefined && raw !== '' ? ' · ' : '') + esc(ind.note) : '') +
      '</span></div><div class="ind-side">' +
      '<span class="ind-score' + (sc === null ? ' is-null' : '') + '">' + (sc === null ? 'N/A' : '分位 ' + fmtNum(sc, 1)) + '</span>' +
      '<span class="pill pill-' + pillClass(tone) + '">' + esc(ind.tone_label || '—') + '</span></div></div>';
  }

  function groupedIndicatorDetails(indicators, labelKey, openAll, groupLabels) {
    var order = [], groups = {};
    (indicators || []).forEach(function (ind) {
      var k = ind[labelKey] || 'other';
      if (!groups[k]) { groups[k] = { label: (groupLabels && groupLabels[k]) || ind.group_label || k, items: [] }; order.push(k); }
      groups[k].items.push(ind);
    });
    return order.map(function (k, idx) {
      var g = groups[k], vals = g.items.map(function (i) { return num(i.score, null); }).filter(isNum);
      var avg = vals.length ? vals.reduce(function (a, b) { return a + b; }, 0) / vals.length : null;
      var open = openAll || (typeof openAll === 'function' ? openAll(k) : idx < 2);
      return '<details class="ind-group"' + (open ? ' open' : '') + '><summary><span class="ind-group-title">' + esc(g.label) + '</span>' +
        '<span class="ind-group-meta">' + g.items.length + ' 项' + (avg === null ? '' : ' · 均分 ' + fmtNum(avg, 1)) + '</span></summary>' +
        '<div class="ind-group-body">' + g.items.map(scoredIndicatorRow).join('') + '</div></details>';
    }).join('');
  }

  function marketDrawerHtml() {
    var data = state.data, m = data.market || {}, scores = m.scores || {}, q = data.quality || {};
    var stateInfo = m.state || {};
    var gate = m.risk_gate || {};
    var keys = ['T', 'H', 'F', 'V', 'R'];
    var graded = keys.map(function (k) { return { k: k, v: num(scores[k], null), g: gradeMetric(k, num(scores[k], 50)) }; });
    var dimCards = graded.map(function (d) {
      var meta = SCORE_META[d.k];
      return '<div class="dim-card tone-' + safeTone(d.g.tone) + '" title="' + esc(meta.label + '：' + d.g.state + '。' + meta.desc) + '">' +
        '<div class="dim-top"><span class="dim-label">' + esc(meta.label) + ' ' + d.k + '</span></div>' +
        '<span class="dim-value">' + (d.v === null ? 'N/A' : fmtNum(d.v, 1)) + '</span>' +
        '<span class="dim-state">' + esc(d.g.state) + '</span></div>';
    }).join('');
    var dimDesc = '<div class="dim-detail" aria-label="五维说明"><ul class="list-plain">' + graded.map(function (d) {
      var meta = SCORE_META[d.k];
      return '<li><b>' + esc(meta.label) + ' ' + d.k + '</b>：' + (d.v === null ? 'N/A' : fmtNum(d.v, 1)) + ' · ' + esc(d.g.state) + ' — ' + esc(meta.desc) + '</li>';
    }).join('') + '</ul></div>';
    var gateCard = '<div class="d-card"><div class="stat-strip" style="margin-bottom:7px">' + permPill(gate.permission || '—') +
      tonePill(gate.prototype === true ? '原型闸门 · 阈值未回测' : '闸门', 'warn') + '</div>' +
      '<ul class="list-plain">' + (Array.isArray(gate.reasons) && gate.reasons.length ? gate.reasons : ['未提供闸门原因。']).map(function (r) { return '<li>' + esc(r) + '</li>'; }).join('') + '</ul>' +
      '<p class="d-sub" style="margin-top:7px">市场层只决定最终清单的「可执行 / 仅观察 / 回避」标签，不向个股综合分重复加分。前端只读。</p></div>';
    var indicators = Array.isArray(m.indicators) ? m.indicators : [];
    var indHtml = indicators.length ? groupedIndicatorDetails(indicators, 'category', true) : '<p class="empty-note">未提供 26 项指标。</p>';
    var alerts = Array.isArray(m.alerts) ? m.alerts : [];
    var alertsHtml = alerts.length ? '<div class="alert-list">' + alerts.map(function (a) {
      var lv = a.level === 'risk' || a.level === 'high' ? 'risk' : a.level === 'warn' ? 'warn' : 'info';
      var label = lv === 'risk' ? '警报' : lv === 'warn' ? '关注' : '提示';
      return '<div class="alert-item">' + tonePill(label, lv) + '<div class="alert-body"><div class="alert-title">' + esc(a.title || '') + '</div>' +
        '<div class="alert-detail">' + esc(a.detail || '') + '</div></div><span class="alert-time">' + esc(a.time || '') + '</span></div>';
    }).join('') + '</div>' : '<p class="empty-note">暂无独立警报。</p>';
    var status = m.data_status || {};
    var dataStatus = '<div class="d-card"><div class="kv-list">' +
      '<div class="kv-row"><span class="kv-key">数据截至</span><span class="kv-val">' + esc(status.trade_date || data.as_of || '—') + '</span></div>' +
      '<div class="kv-row"><span class="kv-key">快照生成</span><span class="kv-val">' + esc(generatedAtText(data.generated_at)) + '</span></div>' +
      '<div class="kv-row"><span class="kv-key">新闻截止</span><span class="kv-val">' + esc(m.news_cutoff || '未接入') + '</span></div>' +
      '<div class="kv-row"><span class="kv-key">模式</span><span class="kv-val">' + esc(state.isDemo ? 'DEMO 演示（非真实抓取）' : (status.mode || '—')) + '</span></div>' +
      '<div class="kv-row"><span class="kv-key">接口 / 指标覆盖</span><span class="kv-val">' + esc(status.coverage || '—') + '</span></div>' +
      '</div>' +
      (Array.isArray(status.limitations) && status.limitations.length ? '<ul class="list-plain" style="margin-top:8px">' + status.limitations.map(function (l) { return '<li>' + esc(l) + '</li>'; }).join('') + '</ul>' : '') +
      (Array.isArray(q.limitations) && q.limitations.length ? '<p class="d-sub" style="margin-top:8px">全局限制：' + esc(q.limitations.join('；')) + '</p>' : '') +
      '</div>';
    var body = demoNotice('') +
      sectionHtml('五维评分（0–100 分位）', '<div class="dim-grid">' + dimCards + '</div><div class="mt-s">' + dimDesc + '</div>', 'T/H/F/V/R · 原型阈值，未回测校准') +
      sectionHtml('风险闸门（只读）', gateCard, '原型判定') +
      sectionHtml('26 项指标（按 6 类）', indHtml, '共 ' + indicators.length + ' 项 · 状态 / 分位 / 原值 / 说明') +
      sectionHtml('60 个交易日评分历史', historyChartHtml(), '原生 SVG · 图例可切换') +
      sectionHtml('独立警报', alertsHtml, '演示占位') +
      sectionHtml('数据状态', dataStatus, '演示快照');
    return drawerShell('detailTitle', 'MARKET · 大盘详解', stateInfo.title || '大盘详解',
      '26 项指标 · 五维评分 · 风险闸门 · <span class="muted">演示数据</span>', 'detailBody', body, '关闭大盘详解');
  }

  function generatedAtText(iso) { return iso ? fmtDateTime(iso) : '—'; }

  // ------------------------------------------------------------ industry drawer
  function admissionBarRow(label, value, toneCls) {
    var v = clamp(num(value, 0), 0, 100);
    return '<div class="bar-row tone-' + toneCls + '" title="' + esc(label + ' ' + fmtNum(v, 1)) + '">' +
      '<span class="bar-label">' + esc(label) + '</span>' +
      '<div class="bar-track"><span class="bar-fill" style="width:' + v.toFixed(1) + '%"></span></div>' +
      '<span class="bar-val">' + fmtNum(v, 1) + '</span></div>';
  }

  function industryDrawerHtml(dirId) {
    var data = state.data, ind = data.industry || {};
    var dirs = Array.isArray(ind.candidates) ? ind.candidates : [];
    var dir = null;
    dirs.forEach(function (d) { if (d.id === dirId) dir = d; });
    if (!dir) {
      var selectedId = (ind.selected && ind.selected[0]) || (dirs[0] && dirs[0].id);
      dirs.forEach(function (d) { if (d.id === selectedId) dir = d; });
    }
    if (!dir) return drawerShell('detailTitle', 'INDUSTRY · 方向详解', '行业详解', '', 'detailBody', '<p class="empty-note">未找到方向数据。</p>', '关闭行业详解');
    var selectedIds = state.dash.selectedIds;
    var isSelected = selectedIds.indexOf(dir.id) !== -1;
    var dirOptions = dirs.slice().sort(function (a, b) { return num(a.rank, 99) - num(b.rank, 99); }).map(function (d) {
      return '<option value="' + esc(d.id) + '"' + (d.id === dir.id ? ' selected' : '') + '>' + esc((d.selected ? '锁定 ' : '未入选 ') + (d.rank || '—') + ' · ' + (d.name || d.id)) + '</option>';
    }).join('');
    var switchHtml = '<div class="industry-switch"><label class="pfield"><span class="pfl">切换方向（行业层只读，仅供查看）</span>' +
      '<select data-ui="industry-select" aria-label="切换查看的方向">' + dirOptions + '</select></label>' +
      '<label class="pcheck"><input type="checkbox" data-ui="follow-industry"' + (state.followIndustryFilter ? ' checked' : '') + (isSelected ? '' : ' disabled') + '><span>跟随过滤底部个股表（只筛选，不重选方向）</span></label></div>';
    var lockNotice = '<div class="notice notice-lock"><strong>当日方向由批处理锁定</strong>，前端参数只改变个股评分与筛选，不重新选方向。</div>';
    var exclNotice = isSelected ? '' : '<div class="notice notice-warn"><strong>未入选方向（' + esc(dir.state || '—') + '）</strong>：' + esc(dir.exclusion_reason || '未提供未入选原因') + '。此处仅作审计展示，固定候选池不包含该方向成员。</div>';
    var adm = dir.admission || { sentiment: dir.sentiment, flow: dir.flow, concentration: dir.concentration, risk_safety: dir.risk_safety };
    var admHtml = '<div class="d-card"><div class="mini-heat-head" style="margin-bottom:8px"><span>DirScore = 0.25 × (情绪 + 资金 + 集中度 + 风险安全)</span><strong>' + fmtNum(dir.dir_score, 1) + '</strong></div>' +
      admissionBarRow('情绪', adm.sentiment, 'hot') + admissionBarRow('资金', adm.flow, 'repair') +
      admissionBarRow('集中度', adm.concentration, 'warn') + admissionBarRow('风险安全', adm.risk_safety, 'good') +
      '<p class="d-sub" style="margin-top:8px">方向准入分与锁定结果来自行业层批处理，前端只读；调整个股权重 / 阈值不会改变方向、方向排名或候选池。热度/状态与准入分是两套分数，不混淆。</p></div>';
    var structure = dir.structure || {};
    var stateChips = [
      ['Hot', dir.hot], ['S^R', structure.SR], ['S^B', structure.SB], ['S^A', structure.SA], ['S^L', structure.SL], ['S^P', structure.SP],
      ['C', dir.c], ['状态', dir.state || dir.hot_state || '—'], ['有效成员', dir.effective_members], ['主簇', dir.primary_cluster],
      ['类型', dir.type], ['排名', dir.rank + ' / ' + dirs.length]
    ].map(function (pair) {
      var v = pair[1];
      return statChip(pair[0], isNum(v) ? fmtNum(v, 1) : (v === null || v === undefined ? 'N/A' : String(v)));
    }).join('');
    var structureHtml = '<div class="d-card"><div class="stat-strip">' + stateChips + '</div>' +
      '<p class="d-sub" style="margin-top:8px">原有行业热度 / 结构分与方向准入分（DirScore）分开显示；43 项指标只用于解释与审计。</p></div>';
    var indicators = Array.isArray(dir.indicators) ? dir.indicators : [];
    var dirGroupLabels = {};
    indicators.forEach(function (i) { dirGroupLabels[i.group] = i.group_label; });
    var indHtml = indicators.length ? groupedIndicatorDetails(indicators, 'group', true, dirGroupLabels) : '<p class="empty-note">未提供 43 项指标。</p>';
    // members: recomputed live
    var memberRows = state.dash.rows.filter(function (r) { return r.directionMemberships.indexOf(dir.id) !== -1; });
    var membersHtml = memberRows.length ? '<div class="member-list">' + memberRows.map(function (r, i) {
      return '<div class="member-row">' +
        '<span class="rep-rank">' + (i + 1) + '</span>' +
        '<div class="member-main"><button type="button" class="stock-link" data-action="open-stock" data-stock="' + esc(r.code) + '" data-from="industry" title="' + esc('打开 ' + r.name + ' 个股详解') + '">' + esc(r.name) + '</button>' +
          '<span class="member-code">' + esc(r.code) + ' · ' + esc(r.role) + (r.stock.primary_direction_id !== dir.id ? ' · 方向成员（非主方向）' : '') + '</span></div>' +
        '<div class="member-side">' + permPill(r.permission) +
          '<span class="cell-composite" title="' + esc('当前参数下综合分（方向内第 ' + (r.directionRank || '—') + ' / ' + (r.directionCount || '—') + '）') + '">' + (r.composite === null ? 'N/A' : fmtNum(r.composite, 1)) + '</span>' +
          '<button type="button" class="link-btn" data-action="focus-stock" data-stock="' + esc(r.code) + '" title="将底部表搜索限定为该股">仅看</button></div>' +
      '</div>';
    }).join('') + '</div>' : '<p class="empty-note">' + (isSelected ? '该方向在当前固定候选池中没有演示股票。' : '该方向未入选，固定候选池不包含其成员。') + '</p>';
    var memberRoles = countBy(memberRows, function (r) { return r.role; });
    var roleChips = Object.keys(memberRoles).map(function (role) { return '<span class="role-chip">' + esc(role) + ' <b>' + memberRoles[role] + '</b></span>'; }).join('');
    var membersSection = '<div class="d-card">' + membersHtml + '</div>' +
      (roleChips ? '<div class="role-chips" style="margin-top:8px">' + roleChips + '</div>' : '') +
      '<p class="d-sub" style="margin-top:8px">综合分、准入标签随当前个股参数 / E4 阈值即时重算；“仅看”会把底部表搜索限定为该代码。</p>';
    var peers = Array.isArray(dir.peers) ? dir.peers : [];
    var peersHtml = peers.length ? '<div class="d-card"><div class="kv-list">' + peers.map(function (p) {
      return '<div class="kv-row"><span class="kv-key">' + esc((p.type || '—') + ' · ' + (p.name || '—')) + '</span><span class="kv-val">Hot ' + fmtNum(p.heat, 1) + ' · DirScore ' + fmtNum(p.dir_score, 1) + ' · 分位 ' + fmtNum(p.percentile, 1) + '</span></div>';
    }).join('') + '</div><p class="d-sub" style="margin-top:8px">同类型篮子（申万一级 / 二级 / 概念）为演示占位；真实对照待行业管线接入。</p></div>' : '<p class="empty-note">未提供同类型篮子对照。</p>';
    var audits = Array.isArray(dir.overlap_audit) ? dir.overlap_audit : [];
    var auditHtml = '<div class="d-card"><div class="kv-list">' +
      (audits.length ? audits.map(function (a) {
        var otherId = a.a === dir.id ? a.b : a.a;
        var otherName = null;
        dirs.forEach(function (d) { if (d.id === otherId) otherName = d.name; });
        var keptName = a.kept || null;
        var droppedName = a.dropped || null;
        return '<div class="kv-row"><span class="kv-key">与「' + esc(otherName || otherId || '—') + '」</span><span class="kv-val">重叠系数 ' + fmtNum(a.overlap, 2) +
          '（阈值 ≥ ' + fmtNum(a.threshold, 2) + ' 去重）' + (keptName || droppedName ? ' → 保留 ' + esc(keptName || '—') + '，去掉 ' + esc(droppedName || '—') : ' → 未触发去重') + '</span></div>' +
          '<div class="kv-row"><span class="kv-key"></span><span class="kv-val d-sub">' + esc(a.note || '') + '</span></div>';
      }).join('') : '<div class="empty-note">该方向未记录重叠审计。</div>') +
      '</div>' + (!isSelected && dir.exclusion_reason ? '<p class="d-sub" style="margin-top:8px">未入选原因：' + esc(dir.exclusion_reason) + '</p>' : '') + '</div>';
    var sub = tonePill(dir.type || '方向', 'neutral') + ' ' + tonePill('排名 ' + (dir.rank || '—') + ' / ' + dirs.length, isSelected ? 'lock' : 'warn') + ' ' +
      permPill(isSelected ? '已锁定' : '未入选') + ' · <span class="muted">43 项指标按 6 组展示</span>';
    var body = lockNotice + exclNotice + demoNotice('') +
      '<div class="mt-s">' + switchHtml + '</div>' +
      sectionHtml('方向准入分（行业层锁定，只读）', admHtml, 'DirScore ' + fmtNum(dir.dir_score, 1)) +
      sectionHtml('原有热度与结构分数', structureHtml, 'Hot / S / C / 状态') +
      sectionHtml('43 项指标（按组，演示合成）', indHtml, '共 ' + indicators.length + ' 项') +
      sectionHtml('方向内成员与角色分布（当前参数即时重算）', membersSection, memberRows.length + ' 只') +
      sectionHtml('同类型篮子对照', peersHtml, '申万一级 / 二级 / 概念') +
      sectionHtml('重叠审计与未入选原因', auditHtml, '行业层只读');
    return drawerShell('detailTitle', 'INDUSTRY · 方向详解', dir.name || dir.id,
      sub, 'detailBody', body, '关闭行业详解');
  }

  // ------------------------------------------------------------ stock drawer
  function statusPill(status) {
    var map = {
      scored: 'good', proxy: 'repair', missing: 'muted', not_applicable: 'muted', ignored: 'muted',
      info: 'info', pass: 'good', fail: 'risk'
    };
    var label = STATUS_LABELS[status] || status || '未提供';
    return '<span class="pill pill-' + (map[status] || 'muted') + '">' + esc(label) + '</span>';
  }
  function gateItemLine(it) {
    var isBlock = it.key === 'suspended' || it.key === 'consecutive_limit';
    var valText;
    if (isBlock) valText = it.value === true ? '触发' : '未触发';
    else if (it.value === null || it.value === undefined) valText = '缺失';
    else if (typeof it.value === 'boolean') valText = it.value ? '是' : '否';
    else valText = shortNum(it.value) + (it.unit ? ' ' + it.unit : '');
    var extra = '';
    if (isBlock) extra = '（固定拦截）';
    else if (it.threshold !== undefined && it.threshold !== null) extra = '（阈值 ≥ ' + shortNum(it.threshold) + (it.unit ? ' ' + it.unit : '') + '）';
    else if (it.key === 'audit_opinion' || it.label) {
      // E5 items may carry no threshold; show value only
    }
    return '<div class="ind-item"><span>' + esc(it.label || it.key) + '：</span>' + esc(valText) + esc(extra) +
      (it.pass === true || it.pass === false ? ' → <b class="' + (it.pass ? 'ok' : 'bad') + '">' + (it.pass ? '通过' : '未通过') + '</b>' : '') + '</div>';
  }
  function stockIndicatorRow(row, key, ind, catItem) {
    ind = ind || {};
    var status = ind.status || 'missing';
    var setting = state.params.stock_indicator_weights[key];
    var disabled = key !== 'E4' && key !== 'E5' && setting && setting.enabled === false;
    var score = num(ind.score_0_100, null);
    var scoreHtml;
    if (key === 'E4' || key === 'E5') scoreHtml = '<span class="ind-score is-null">门槛</span>';
    else if (score !== null) scoreHtml = '<span class="ind-score">' + fmtNum(score, 1) + '</span>';
    else scoreHtml = '<span class="ind-score is-null">N/A</span>';
    var pills = [];
    var display = ind.display_value;
    var note = ind.note || (catItem ? catItem.note : '');
    var itemsHtml = '';
    if (key === 'E4') {
      status = row.gates.e4_pass ? 'pass' : 'fail';
      display = row.gates.e4_pass ? 'E4 通过（按当前阈值即时重算）' : 'E4 未通过：' + row.gates.e4Reasons.join('；');
      note = 'E4 为硬门槛：ADV、自由流通市值、上市交易日可调；停牌 / 连续封板固定拦截。只影响资格，不改变原始因子值。';
      itemsHtml = row.gates.items.map(gateItemLine).join('');
    } else if (key === 'E5') {
      status = row.gates.e5_pass ? 'pass' : 'fail';
      display = row.gates.e5_pass ? 'E5 通过（固定只读）' : 'E5 未通过：' + row.gates.e5Reasons.join('；');
      itemsHtml = (Array.isArray(ind.items) ? ind.items : []).map(gateItemLine).join('');
    }
    pills.push(statusPill(status));
    if (disabled) pills.push('<span class="pill pill-muted">已禁用</span>');
    if (key !== 'E4' && key !== 'E5' && (status === 'scored' || status === 'proxy') && ind.tone_label) {
      pills.push('<span class="pill pill-' + pillClass(safeTone(ind.tone_class)) + '">' + esc(ind.tone_label) + '</span>');
    }
    var raw = display !== undefined && display !== null && display !== '' ? display : ind.raw_value;
    var metaParts = [];
    if (raw !== null && raw !== undefined && raw !== '') metaParts.push('<span class="raw">' + esc(raw) + '</span>');
    if (note) metaParts.push(esc(note));
    if (key === 'C6' && status === 'missing') {
      // note already explains missing
    }
    return '<div class="ind-row"><span class="ind-id">' + esc(key) + '</span>' +
      '<div class="ind-main"><span class="ind-name">' + esc(ind.name || (catItem && catItem.name) || key) + '</span>' +
      '<span class="ind-meta">' + metaParts.join(' · ') + '</span>' +
      (itemsHtml ? '<div class="ind-items">' + itemsHtml + '</div>' : '') +
      '</div><div class="ind-side">' + scoreHtml + pills.join('') + '</div></div>';
  }

  function reasonListHtml(reasons) {
    if (!reasons || !reasons.length) return '<p class="empty-note">当前参数下没有可展示的理由。</p>';
    var sign = { positive: '+', drag: '−', gate: '!', warn: '!', direction: '·', neutral: '·' };
    return '<ul class="reason-list">' + reasons.map(function (r) {
      return '<li class="rk-' + esc(r.type || 'neutral') + '"><span class="rk" aria-hidden="true">' + (sign[r.type] || '·') + '</span><span>' + esc(r.text) + '</span></li>';
    }).join('') + '</ul>';
  }

  function stockDrawerHtml(code) {
    var row = null;
    (state.dash.rows || []).forEach(function (r) { if (r.code === code) row = r; });
    if (!row) {
      return drawerShell('detailTitle', 'STOCK · 个股详解', '未找到该股票', '代码 ' + esc(code || '—'), 'detailBody',
        '<p class="empty-note">快照中没有该股票，无法展示详情。</p>', '关闭个股详解');
    }
    var stock = row.stock || {}, price = stock.price || {}, dash = state.dash;
    var directionNames = stock.direction_names || [stock.primary_direction_name || '—'];
    var snapComp = stock.scores ? num(stock.scores.composite, null) : null;
    var diff = (snapComp !== null && row.composite !== null) ? row.composite - snapComp : null;
    var compositeHtml = '<div class="composite-box' + (row.composite === null ? ' is-null' : '') + '">' +
      '<span class="composite-big">' + (row.composite === null ? 'N/A' : fmtNum(row.composite, 1)) + '</span>' +
      '<div><div class="composite-label">综合分 · 当前参数即时重算</div>' +
      (diff !== null ? '<span class="composite-delta">' + (Math.abs(diff) < 0.05 ? '与演示快照默认参数一致' : '较演示快照 ' + fmtSigned(diff, 1)) + '</span>' : '<span class="composite-delta">演示快照无综合分</span>') +
      '</div></div>';
    var topChips = [
      statChip('研究排名', row.rank ? ('第 ' + row.rank + ' / ' + dash.passers.length + ' 名') : '—'),
      statChip('主方向', (stock.primary_direction_name || '—') + (directionNames.length > 1 ? '（+' + (directionNames.length - 1) + '）' : '')),
      statChip('角色', row.role),
      statChip('覆盖', row.coverage === null ? 'N/A' : fmtNum(row.coverage, 1) + '%'),
      statChip('可用组权重之和', fmtNum(row.denominator, 1)),
      statChip('收盘', isNum(price.close) ? fmtNum(price.close, 2) : 'N/A'),
      statChip('ADV 中位', isNum(price.adv_med_20) ? shortNum(price.adv_med_20) + ' 亿' : 'N/A'),
      statChip('自由流通市值', isNum(price.ffmc) ? shortNum(price.ffmc) + ' 亿' : 'N/A'),
      statChip('5日 / 20日', fmtSignedPct(num(price.ret_5, null), 2) + ' / ' + fmtSignedPct(num(price.ret_20, null), 2))
    ].join('');
    // group cards
    var groupCards = GROUP_ORDER.map(function (key) {
      var g = row.groups[key], meta = GROUP_META[key], isRisk = key === 'risk';
      var scoreText = g.score === null ? 'N/A' : (isRisk ? '−' : '') + fmtNum(g.score, 1);
      var metaText = '组权重 <b>' + shortNum(g.rawWeight) + '</b>';
      if (g.score === null) metaText += ' · <b>未计入</b>（无可用指标 / 全部禁用）';
      else metaText += ' · 有效 <b>' + (g.effectiveWeight * 100).toFixed(1) + '%</b>' + (g.rawWeight === 0 ? ' · 原始权重为 0，未计入' : ' · 贡献 <b>' + fmtSigned(g.contribution, 1) + '</b>');
      return '<div class="group-card g-' + key + (isRisk ? ' gc-risk' : '') + '">' +
        '<div class="gc-head"><span class="gc-name">' + esc(meta.label) + (isRisk ? '（减项）' : '') + '</span><span class="gc-score">' + scoreText + '</span></div>' +
        '<div class="gc-track"><span style="width:' + (g.score === null ? 0 : clamp(g.score, 0, 100)).toFixed(1) + '%"></span></div>' +
        '<div class="gc-meta">' + metaText + '</div></div>';
    }).join('');
    // contributions
    var contrib = (row.indicators || []).slice().sort(function (a, b) { return Math.abs(b.points) - Math.abs(a.points) || (a.id < b.id ? -1 : 1); });
    var maxAbs = contrib.reduce(function (m, x) { return Math.max(m, Math.abs(x.points)); }, 0);
    var contribHtml = (contrib.length && maxAbs > 0) ? '<div class="contrib-list">' + contrib.map(function (x) {
      var w = Math.abs(x.points) / maxAbs * 50;
      return '<div class="contrib-row" title="' + esc(x.id + ' ' + x.name + ' · 分数 ' + fmtNum(x.score, 1) + ' · 组内权重占比 ' + (x.share * 100).toFixed(1) + '% · 贡献 ' + fmtSigned(x.points, 2)) + '">' +
        '<span class="contrib-name"><span class="cn-group">' + esc(GROUP_META[x.group].short) + '</span>' + esc(x.name) + '<small>' + esc(x.id) + ' · 组内占比 ' + (x.share * 100).toFixed(1) + '%</small></span>' +
        '<span class="contrib-track"><span class="contrib-center"></span><span class="contrib-bar ' + (x.points >= 0 ? 'pos' : 'neg') + '" style="width:' + w.toFixed(1) + '%"></span></span>' +
        '<span class="contrib-points ' + (x.points >= 0 ? 'pos' : 'neg') + '">' + fmtSigned(x.points, 1) + '</span>' +
        '<span class="contrib-score">' + fmtNum(x.score, 1) + '</span></div>';
    }).join('') + '</div>' : '<p class="empty-note">当前权重下没有可分解的贡献（组权重为 0、权重全为 0，或没有可用计分项）。</p>';
    // 31 indicators
    var catById = getCatalog(state.data).byId;
    var indicatorsHtml = STOCK_VIEW_GROUPS.map(function (grp) {
      var availCount = 0;
      var rowsHtml = grp.ids.map(function (id) {
        var ind = stock.indicators && stock.indicators[id] ? stock.indicators[id] : { id: id, name: (catById[id] && catById[id].name) || id, status: 'missing', score_0_100: null, display_value: '未提供', note: '快照缺少该指标；按缺失处理，不补 0。' };
        if (id !== 'E4' && id !== 'E5' && ind.status && SCORE_STATUS[ind.status]) availCount += 1;
        return stockIndicatorRow(row, id, ind, catById[id]);
      }).join('');
      return '<details class="ind-group"' + (grp.open ? ' open' : '') + '><summary><span class="ind-group-title">' + esc(grp.label) + '</span><span class="ind-group-meta">' + grp.ids.length + ' 项' + (availCount ? ' · 可用 ' + availCount : '') + '</span></summary>' +
        '<div class="ind-group-body">' + rowsHtml + '</div></details>';
    }).join('');
    // evidence
    var evidence = Array.isArray(stock.evidence) ? stock.evidence : [];
    var newsInfo = (stock && stock.news) || {};
    var coverageNotice = '';
    if (newsInfo.covered === false) {
      var newsCov = num(newsInfo.coverage, 0);
      var newsPartial = newsInfo.status === 'partial' || newsCov > 0;
      var newsPct = Math.round(Math.max(0, Math.min(1, newsCov)) * 100);
      coverageNotice = '<div class="notice notice-info"><strong>新闻 / 公告' + (newsPartial ? '部分覆盖' : '未覆盖') + '</strong>：' +
        (newsPartial ? '当前来源覆盖约 ' + newsPct + '%，D1–D5 仅按已覆盖来源计算（' : 'D1–D5 暂无可用来源（') +
        (newsInfo.status || 'missing') + '）；未覆盖不等于中性，D 不进综合分。</div>';
    }
    var evidenceHtml = evidence.length ? '<div class="evidence-list">' + evidence.map(function (ev) {
      var url = safeUrl(ev.url);
      var typeLabel = ev.type === 'announcement' ? '公告' : ev.type === 'news' ? '新闻' : (ev.type || '证据');
      var titleHtml = url
        ? '<a class="evidence-title" href="' + esc(url) + '" target="_blank" rel="noopener noreferrer">' + esc(ev.title || '未命名来源') + '</a>'
        : '<span class="evidence-title">' + esc(ev.title || '未命名来源') + '</span> <span class="evidence-blocked">链接不可用 / 已拦截（仅允许 http / https）</span>';
      return '<div class="evidence-item"><div class="evidence-head">' + tonePill(typeLabel, 'info') +
        (url ? '<span class="pill pill-muted">新窗口打开</span>' : '') + '</div>' +
        '<div style="margin-top:3px">' + titleHtml + '</div>' +
        '<div class="evidence-meta">' + esc([ev.source || '', ev.date || ''].filter(Boolean).join(' · ')) + '</div>' +
        (ev.note ? '<div class="evidence-note">' + esc(ev.note) + '</div>' : '') + '</div>';
    }).join('') + '</div>' : '<p class="empty-note">暂无证据 / 链接。未覆盖不等于中性，不应把缺失当作负面结论。</p>';
    // coverage
    var covHtml = '<div class="d-card"><div class="stat-strip">' +
      statChip('覆盖率', row.coverage === null ? 'N/A' : fmtNum(row.coverage, 1) + '%') +
      statChip('可用 / 应适用', row.usable + ' / ' + row.applicable) +
      statChip('缺失', (row.missingIds || []).join(' / ') || '无') +
      statChip('不适用', (row.naIds || []).join(' / ') || '无') +
      statChip('已禁用', (row.disabledIds || []).join(' / ') || '无') +
      '</div><ul class="list-plain" style="margin-top:8px">' +
      (Array.isArray(stock.coverage_notes) ? stock.coverage_notes : []).map(function (n) { return '<li>' + esc(n) + '</li>'; }).join('') +
      '<li>覆盖率 = 可用计分项 ÷ 应适用项（仅 B / C / E1–E3）；A1–A4 与 D1–D5 只作参考，不进入综合分。</li>' +
      '<li>缺失（missing）不补 0、不当作负面；不适用（not_applicable）不计入组内均值，也不扣覆盖率。C6 缺失会降低覆盖率但不改变分母权重。</li>' +
      '<li>E4 按当前阈值即时重算；E5 固定只读；停牌、连续封板不可放宽。</li>' +
      '</ul></div>';
    var gateNotice = !row.gatePass ? '<div class="notice notice-warn"><strong>硬门槛未通过</strong>：' + esc(row.gates.summary) + '。该股不会进入最终 TopN，保留在门槛外诊断与完整候选页签中。</div>' : '';
    var body = demoNotice('') + gateNotice +
      '<div class="mt-s"><div class="stock-headline">' + compositeHtml + '<div class="role-chips">' + permPill(row.permission) +
        tonePill(row.role, 'neutral') + directionNames.map(function (n) { return tonePill(n, 'neutral'); }).join('') + '</div></div>' +
        '<div class="stat-strip">' + topChips + '</div></div>' +
      sectionHtml('综合分与组分数（当前参数）',
        '<div class="group-cards">' + groupCards + '</div>' +
        '<p class="d-sub" style="margin-top:8px">有效权重 = 组原始权重 ÷ 该股可用组权重之和（缺失 / 禁用组不入分母）。风险组以负号进入；没有可用项的组显示 N/A，不补 0。</p>', '研究排名 / 有效权重 / 贡献') +
      sectionHtml('当前理由与风险提示（随权重即时变化）',
        '<div class="d-card"><div class="fd-label">理由（按当前权重贡献生成）</div>' + reasonListHtml(row.reasons) + '</div>' +
        '<div class="d-card mt-s"><div class="fd-label">风险提示</div><ul class="list-plain">' +
        (row.riskFlags || []).map(function (f) { return '<li>' + esc(f.text || f) + '</li>'; }).join('') + '</ul></div>', '模板化生成 · 无大模型') +
      sectionHtml('权重贡献分解（单位：综合分）', contribHtml,
        '<span class="d-sub">红色向左 = 风险组减项；条长按最大绝对贡献缩放</span>') +
      sectionHtml('31 项指标（含权重 / 启用状态，当前权重下）', indicatorsHtml, 'A1–A4 · B1–B11 · C1–C6 · D1–D5 · E1–E5') +
      sectionHtml('相关公告 / 新闻证据（来源可追溯，新窗口打开）', coverageNotice + evidenceHtml, '演示链接 · 仅 http/https') +
      sectionHtml('60 日复权走势与方向指数（归一化）', stockChartHtml(row), '原生 SVG · 演示价格序列') +
      sectionHtml('数据覆盖与缺失说明', covHtml, '缺失不补 0 · 不适用不计分');
    var sub = esc(row.code) + ' · ' + esc(stock.market || '—') + ' · ' + esc(stock.industry || '—') + ' · ' +
      '<span class="muted">' + esc((directionNames || []).join(' / ')) + ' · 演示数据</span>';
    return drawerShell('detailTitle', 'STOCK · 个股详解', row.name, sub, 'detailBody', body, '关闭个股详解');
  }

  // ------------------------------------------------------------ help drawer
  function helpDrawerHtml() {
    var q = state.data.quality || {};
    var limits = Array.isArray(q.limitations) ? q.limitations : [];
    var body = demoNotice(q.demo_notice || '') +
      '<div class="notice notice-lock"><strong>方案 A</strong>：当日方向由 07:00 批处理锁定；前端只调整个股层五组权重、单指标权重（B / C / E1–E3）、E4 阈值、展示筛选、排序与展示 TopN，不重新选方向。</div>' +
      sectionHtml('三层职责与只读边界',
        '<div class="d-card"><ul class="list-plain">' +
        '<li><b>大盘（26 项，只读）</b>：决定“能不能做”——市场状态与风险闸门只给最终清单标记「可执行 / 仅观察 / 回避」，不向个股综合分重复加分。</li>' +
        '<li><b>行业（43 项，只读）</b>：决定“往哪里看”——最多 5 个当日锁定方向；合格不足不补位；重叠 ≥ 0.50 去重。</li>' +
        '<li><b>个股（31 项，可重算）</b>：在固定方向候选池内计算综合分，通过 E4 / E5 后按当前参数排序取研究 TopN（不补位）。</li>' +
        '</ul></div>', '数据字典 v0.1 口径') +
      sectionHtml('个股综合分公式',
        '<div class="d-card formula-box" style="margin-top:0"><div class="f-line">Score = Σ(w<sub>g</sub> × 组内可用项加权均值) ÷ Σ(可用组权重)</div>' +
        '<div>五个组分：趋势领导（B1–B5）、量价资金（B6–B8）、短线情绪（B9–B11）、基本面验证（C1–C6）、风险强度（E1–E3，<b>负号</b>）。</div>' +
        '<div>默认原始权重：40 / 25 / 15 / 10 / 10；单指标默认组内等权。缺失组 / 指标只在可用项上重归一，不补 0。</div>' +
        '<div>覆盖率 = 可用计分项 ÷ 应适用项；not_applicable 不计入分母，不扣覆盖率。A / D 仅展示。</div></div>', '原型权重，未回测校准') +
      sectionHtml('每日任务与数据流（目标口径）',
        '<div class="d-card"><ul class="list-plain">' +
        '<li>北京时间每日 07:00 单一任务：一次统一抓取 → 共享预处理与因子 → 三层评分 → dashboard JSON → 静态看板。</li>' +
        '<li>当前本页只是前端骨架：数据来自本地演示 JSON，真实抓取与计算尚未接入；没有部署，也没有 GitHub / 定时任务变更。</li>' +
        '<li>请求路径：server.mjs 的 /api/health、/api/dashboard、POST /api/refresh 与静态资源；页面从注入的 __INITIAL_DATA__ 读取快照。</li>' +
        '</ul></div>', '当前＝DEMO') +
      sectionHtml('已知限制与演示说明', '<div class="d-card"><ul class="list-plain">' +
        (limits.length ? limits.map(function (l) { return '<li>' + esc(l) + '</li>'; }).join('') : '<li>未提供限制说明。</li>') +
        '</ul></div>', 'DEMO') +
      sectionHtml('交互说明',
        '<div class="d-card"><ul class="list-plain">' +
        '<li>最终个股清单四个页签：最终Top20（通过门槛、综合分可用的前 N）/ 观察池（通过门槛但未入 TopN，含综合分 N/A 的通过者）/ 完整候选 / 门槛外诊断。</li>' +
        '<li>展示筛选只改变显示集合：不会把观察池股票提升进最终清单；页签计数为筛选后的可见数量。</li>' +
        '<li>点击行 / 股票名打开个股抽屉；点击方向打开行业方向抽屉（默认联动筛选底部表，可在抽屉里取消）；Escape 或点击遮罩关闭抽屉。</li>' +
        '<li>URL hash 记录 tab / direction / role / sort / drawer / stock / industry，便于分享查看状态；不放敏感数据。</li>' +
        '</ul></div>', '可用键盘操作');
    return drawerShell('detailTitle', 'METHOD · 口径与方法', '口径、方法与限制', '数据字典 v0.1 · 方案 A · DEMO 演示', 'detailBody', body, '关闭口径说明');
  }

  // ------------------------------------------------------------ state / hash / filters
  function validData(data) {
    if (!data || typeof data !== 'object') return false;
    if (!data.market || typeof data.market !== 'object') return false;
    if (!data.industry || !Array.isArray(data.industry.candidates)) return false;
    if (!data.stock || !Array.isArray(data.stock.candidates)) return false;
    if (!data.parameters || typeof data.parameters !== 'object') return false;
    return true;
  }

  function readInjectedData() {
    var el = document.getElementById('initial-data');
    if (!el) return null;
    var text = el.textContent || '';
    if (text.indexOf('__INITIAL_DATA__') !== -1) return null;
    try {
      var data = JSON.parse(text);
      global.__INITIAL_DATA__ = data;
      return data;
    } catch (err) {
      return null;
    }
  }

  function cacheDom() {
    ['statusStrip', 'statusTitle', 'statusChips', 'statusNotice', 'quickLine', 'marketCard', 'industryCard', 'stockCard',
      'conclusion', 'funnelStages', 'funnelDetail', 'tabs', 'stockTbody', 'stockTable', 'tableEmpty', 'tableMeta', 'tableFoot',
      'methodSources', 'methodRun', 'methodLimits', 'footerNote', 'overlay', 'detailDrawer', 'paramDrawer', 'toast',
      'demoBadge', 'demoBadgeText', 'topAsOf', 'refreshBtn', 'tableToolbar'].forEach(function (id) {
      dom[id] = document.getElementById(id);
    });
  }

  function renderFatal(msg) {
    var strip = $('statusStrip');
    if (strip) {
      strip.innerHTML = '<div class="fatal"><h2>无法加载看板数据</h2><p>' + esc(msg || '未读取到快照。') + '</p>' +
        '<p>请在本目录运行 <code>node server.mjs</code>，然后打开 <code>http://127.0.0.1:8794</code>。' +
        '本页必须由 server.mjs 把快照注入 <code>__INITIAL_DATA__</code> 后才能显示数据；直接双击 index.html 不会工作。</p></div>';
    }
    ['overview', 'funnel', 'stocks', 'methods'].forEach(function (id) {
      var el = $(id);
      if (el) el.hidden = true;
    });
    if (dom.demoBadgeText) dom.demoBadgeText.textContent = '数据未加载';
  }

  function computeParamsChanged() {
    if (!state.params || !state.defaults) return false;
    function sig(p) {
      var iw = {};
      Object.keys(p.stock_indicator_weights || {}).sort().forEach(function (id) {
        var s = p.stock_indicator_weights[id] || {};
        iw[id] = [Math.round(num(s.weight, 1) * 100) / 100, s.enabled !== false];
      });
      var e4 = (p.hard_gates && p.hard_gates.e4) || {};
      var f = p.filters || {};
      var filters = {};
      Object.keys(defaultFilters(state.data)).sort().forEach(function (k) { filters[k] = f[k]; });
      filters.sort = normalizeSort(filters.sort);
      filters.display_top_n = clamp(Math.round(num(filters.display_top_n, 20)), 1, 20);
      return JSON.stringify({
        w: p.stock_weights, iw: iw,
        e4: {
          min_adv_med_20: num(e4.min_adv_med_20, 2), min_ffmc: num(e4.min_ffmc, 60), min_listed_days: num(e4.min_listed_days, 120),
          block_suspended: e4.block_suspended !== false, block_consecutive_limit: e4.block_consecutive_limit !== false
        },
        f: filters
      });
    }
    return sig(state.params) !== sig(state.defaults);
  }

  function roleList() {
    var roles = ROLE_ORDER.slice();
    ((state.data && state.data.stock && state.data.stock.candidates) || []).forEach(function (s) {
      if (s.role && roles.indexOf(s.role) === -1) roles.push(s.role);
    });
    return roles;
  }

  function populateFilterControls() {
    if (!state.data) return;
    var dirs = state.data.industry.candidates || [];
    var selectedIds = Array.isArray(state.data.industry.selected) ? state.data.industry.selected.slice() : dirs.filter(function (d) { return d.selected === true; }).map(function (d) { return d.id; });
    var selectedDirs = dirs.filter(function (d) { return selectedIds.indexOf(d.id) !== -1; })
      .sort(function (a, b) { return num(a.rank, 99) - num(b.rank, 99); });
    Array.prototype.forEach.call(document.querySelectorAll('select[data-filter="direction"]'), function (sel) {
      sel.innerHTML = '<option value="all">全部锁定方向</option>' + selectedDirs.map(function (d) {
        return '<option value="' + esc(d.id) + '">' + esc((d.rank ? d.rank + '. ' : '') + (d.name || d.id)) + '</option>';
      }).join('');
    });
    var roles = roleList();
    Array.prototype.forEach.call(document.querySelectorAll('select[data-filter="role"]'), function (sel) {
      sel.innerHTML = '<option value="all">全部角色</option>' + roles.map(function (r) {
        return '<option value="' + esc(r) + '">' + esc(r) + '</option>';
      }).join('');
    });
    Array.prototype.forEach.call(document.querySelectorAll('select[data-filter="sort"]'), function (sel) {
      sel.innerHTML = SORT_OPTIONS.map(function (o) {
        return '<option value="' + esc(o.value) + '">' + esc(o.label) + '</option>';
      }).join('');
    });
  }

  function syncFilterControls() {
    if (!state.params) return;
    Array.prototype.forEach.call(document.querySelectorAll('[data-filter]'), function (el) {
      var name = el.getAttribute('data-filter');
      var v = filterControlValue(name, state.params);
      if (v === undefined) return;
      if (el === document.activeElement) return;
      if (el.type === 'checkbox') { el.checked = v === true; return; }
      var sv = String(v);
      if (el.tagName === 'SELECT') {
        var found = false;
        for (var i = 0; i < el.options.length; i++) if (el.options[i].value === sv) { found = true; break; }
        if (!found) sv = (name === 'sort') ? normalizeSort(v) : 'all';
      }
      if (el.value !== sv) el.value = sv;
    });
  }

  function handleFilterControl(el, name) {
    if (!state.params || !el) return;
    var f = state.params.filters;
    if (name === 'search') { f.search = el.value; renderMain(); if (state.drawer && state.drawer.type === 'params') updateParamsSummary(); return; }
    if (name === 'direction') { if (el.value === 'all' || (state.dash && state.dash.dirs.some(function (d) { return d.id === el.value; }))) f.direction = el.value; renderMain(); if (state.drawer && state.drawer.type === 'params') updateParamsSummary(); return; }
    if (name === 'role') { f.role = el.value || 'all'; renderMain(); if (state.drawer && state.drawer.type === 'params') updateParamsSummary(); return; }
    if (name === 'sort') { f.sort = normalizeSort(el.value); renderMain(); if (state.drawer && state.drawer.type === 'params') updateParamsSummary(); return; }
    if (name === 'only_executable' || name === 'only_gates_pass') { f[name] = el.checked === true; renderMain(); if (state.drawer && state.drawer.type === 'params') updateParamsSummary(); return; }
    var raw = el.value;
    var n = Number(raw);
    if (raw === '' || !isFinite(n)) {
      showToast('请输入有效数字：分数 / 风险 / 覆盖率为 0–100，展示 TopN 为 1–20');
      syncFilterControls();
      return;
    }
    if (name === 'min_composite' || name === 'min_trend' || name === 'min_coverage' || name === 'max_risk') {
      f[name] = clamp(n, 0, 100);
      el.value = String(f[name]);
    } else if (name === 'display_top_n') {
      f.display_top_n = clamp(Math.round(n), 1, 20);
      el.value = String(f.display_top_n);
    }
    renderMain();
    if (state.drawer && state.drawer.type === 'params') updateParamsSummary();
  }

  function parseHash() {
    var out = {};
    var h = String(global.location && global.location.hash ? global.location.hash : '').replace(/^#/, '');
    if (!h) return out;
    h.split('&').forEach(function (part) {
      var i = part.indexOf('=');
      if (i < 0) return;
      var k = part.slice(0, i), v = part.slice(i + 1);
      try { k = decodeURIComponent(k); } catch (err) { /* keep raw */ }
      try { v = decodeURIComponent(v); } catch (err) { /* keep raw */ }
      out[k] = v;
    });
    return out;
  }

  function applyHashState() {
    var h = parseHash();
    var f = state.params.filters;
    var dirs = state.data.industry.candidates || [];
    var selectedIds = Array.isArray(state.data.industry.selected) ? state.data.industry.selected.slice() : dirs.filter(function (d) { return d.selected === true; }).map(function (d) { return d.id; });
    var roles = roleList();
    if (h.tab && ['final', 'watch', 'all', 'failed'].indexOf(h.tab) !== -1) state.activeTab = h.tab;
    if (h.direction && selectedIds.indexOf(h.direction) !== -1) f.direction = h.direction;
    if (h.role && roles.indexOf(h.role) !== -1) f.role = h.role;
    if (h.sort && (h.sort === 'code_asc' || /^(composite|trend|flow|sentiment|fundamental|risk|coverage|ret5|ret20)_(asc|desc)$/.test(h.sort))) f.sort = h.sort;
    if (h.drawer === 'market') state.pendingDrawer = { type: 'market', id: null };
    else if (h.drawer === 'help') state.pendingDrawer = { type: 'help', id: null };
    else if (h.drawer === 'params') state.pendingDrawer = { type: 'params', id: null };
    else if (h.drawer === 'industry') {
      var id = h.industry || selectedIds[0];
      if (id && dirs.some(function (d) { return d.id === id; })) state.pendingDrawer = { type: 'industry', id: id };
    } else if (h.drawer === 'stock' || h.stock) {
      var code = h.stock;
      if (code && state.data.stock.candidates.some(function (s) { return String(s.code) === code; })) state.pendingDrawer = { type: 'stock', id: code };
    }
  }

  function buildHash() {
    var parts = [];
    var f = state.params.filters;
    if (state.activeTab !== 'final') parts.push('tab=' + encodeURIComponent(state.activeTab));
    if (f.direction && f.direction !== 'all') parts.push('direction=' + encodeURIComponent(f.direction));
    if (f.role && f.role !== 'all') parts.push('role=' + encodeURIComponent(f.role));
    var defSort = normalizeSort((state.defaults && state.defaults.filters && state.defaults.filters.sort) || 'composite_desc');
    if (normalizeSort(f.sort) !== defSort) parts.push('sort=' + encodeURIComponent(normalizeSort(f.sort)));
    var d = state.drawer;
    if (d) {
      if (d.type === 'market') parts.push('drawer=market');
      else if (d.type === 'help') parts.push('drawer=help');
      else if (d.type === 'params') parts.push('drawer=params');
      else if (d.type === 'industry') { parts.push('drawer=industry'); if (d.id) parts.push('industry=' + encodeURIComponent(d.id)); }
      else if (d.type === 'stock') { parts.push('drawer=stock'); if (d.id) parts.push('stock=' + encodeURIComponent(d.id)); }
    }
    return parts.join('&');
  }

  function syncHash() {
    if (!state.data || !state.params) return;
    try {
      var hash = buildHash();
      var url = global.location.pathname + global.location.search + (hash ? '#' + hash : '');
      if (global.history && global.history.replaceState) global.history.replaceState(null, '', url);
    } catch (err) { /* file:// or sandboxed history: ignore */ }
  }

  // ------------------------------------------------------------ drawer open / close
  function activeDrawerEl() {
    if (dom.paramDrawer && dom.paramDrawer.classList.contains('is-open')) return dom.paramDrawer;
    if (dom.detailDrawer && dom.detailDrawer.classList.contains('is-open')) return dom.detailDrawer;
    return null;
  }
  function focusDrawer(el) {
    if (!el) return;
    var run = function () {
      if (!el.classList.contains('is-open')) return;
      var target = el.querySelector('[data-action="close-drawer"]') || el;
      try { target.focus({ preventScroll: true }); } catch (err) { try { target.focus(); } catch (e2) { /* ignore */ } }
    };
    if (typeof global.requestAnimationFrame === 'function') global.requestAnimationFrame(run);
    else run();
  }
  function saveFocus() {
    if (state.drawer === null) {
      var a = document.activeElement;
      if (a && a !== document.body) state.lastFocus = a;
    }
  }
  function renderDetailDrawer(preserveScroll) {
    if (!state.drawer) return;
    var t = state.drawer.type, html = '';
    state.chartSeq = 0;
    state.chartSpecs = {};
    if (t === 'market') html = marketDrawerHtml();
    else if (t === 'help') html = helpDrawerHtml();
    else if (t === 'industry') html = industryDrawerHtml(state.drawer.id);
    else if (t === 'stock') html = stockDrawerHtml(state.drawer.id);
    else return;
    var oldBody = dom.detailDrawer.querySelector('.drawer-body');
    var prevScroll = preserveScroll && oldBody ? oldBody.scrollTop : 0;
    dom.detailDrawer.innerHTML = html;
    var newBody = dom.detailDrawer.querySelector('.drawer-body');
    if (preserveScroll && newBody) newBody.scrollTop = prevScroll;
    bindCharts(dom.detailDrawer);
  }
  function openDetail(type, id) {
    saveFocus();
    state.drawer = { type: type, id: id || null };
    dom.paramDrawer.classList.remove('is-open');
    dom.paramDrawer.setAttribute('aria-hidden', 'true');
    renderDetailDrawer(false);
    dom.detailDrawer.classList.add('is-open');
    dom.detailDrawer.setAttribute('aria-hidden', 'false');
    dom.overlay.hidden = false;
    document.body.classList.add('drawer-open');
    syncHash();
    focusDrawer(dom.detailDrawer);
  }
  function openParams() {
    if (!state.data) return;
    saveFocus();
    state.drawer = { type: 'params', id: null };
    dom.detailDrawer.classList.remove('is-open');
    dom.detailDrawer.setAttribute('aria-hidden', 'true');
    dom.paramDrawer.innerHTML = paramDrawerHtml();
    populateFilterControls();
    dom.paramDrawer.classList.add('is-open');
    dom.paramDrawer.setAttribute('aria-hidden', 'false');
    dom.overlay.hidden = false;
    document.body.classList.add('drawer-open');
    syncParamsDrawer();
    syncHash();
    focusDrawer(dom.paramDrawer);
  }
  function findRowButton(code) {
    var found = null;
    if (!dom.stockTbody) return null;
    Array.prototype.forEach.call(dom.stockTbody.querySelectorAll('.stock-row'), function (tr) {
      if (!found && tr.getAttribute('data-stock') === code) {
        found = tr.querySelector('.stock-link') || tr.querySelector('.mobile-reason-btn');
      }
    });
    return found;
  }
  function closeDrawers() {
    if (!state.drawer) return;
    var was = state.drawer.type, id = state.drawer.id;
    state.drawer = null;
    dom.detailDrawer.classList.remove('is-open');
    dom.detailDrawer.setAttribute('aria-hidden', 'true');
    dom.paramDrawer.classList.remove('is-open');
    dom.paramDrawer.setAttribute('aria-hidden', 'true');
    dom.overlay.hidden = true;
    document.body.classList.remove('drawer-open');
    if (was === 'stock' && state.dash) renderTable(state.dash);
    syncHash();
    var restore = state.lastFocus;
    state.lastFocus = null;
    if (restore && document.contains(restore) && restore.focus) {
      try { restore.focus({ preventScroll: true }); } catch (err) { /* ignore */ }
      return;
    }
    if (was === 'stock' && id) {
      var link = findRowButton(id);
      if (link) { try { link.focus({ preventScroll: true }); } catch (err2) { /* ignore */ } }
    }
  }

  function openStock(code, from) {
    if (!state.dash) return;
    var exists = state.dash.rows.some(function (r) { return r.code === code; });
    if (!exists) { showToast('未找到该股票：' + (code || '—')); return; }
    openDetail('stock', code);
    renderTable(state.dash); // highlight the row without changing filters / sort
    if (from === 'card' || from === 'industry') {
      var link = findRowButton(code);
      var tr = link ? link.closest('.stock-row') : null;
      if (tr && tr.scrollIntoView) tr.scrollIntoView({ behavior: prefersReducedMotion() ? 'auto' : 'smooth', block: 'center' });
    }
  }

  function openIndustry(id, applyFilter) {
    if (!state.data) return;
    var dirs = state.data.industry.candidates || [];
    if (!dirs.some(function (d) { return d.id === id; })) { showToast('未找到该方向'); return; }
    var selectedIds = state.dash ? state.dash.selectedIds : [];
    var canFilter = applyFilter === true && state.followIndustryFilter === true && selectedIds.indexOf(id) !== -1;
    if (canFilter) state.params.filters.direction = id;
    openDetail('industry', id);
    if (canFilter) {
      renderMain();
      if (state.drawer && state.drawer.type === 'params') updateParamsSummary();
      showToast('已打开方向详解，并按「' + (findDirName(id) || id) + '」筛选底部个股表');
    } else {
      syncFilterControls();
    }
  }
  function findDirName(id) {
    var name = null;
    ((state.data && state.data.industry && state.data.industry.candidates) || []).forEach(function (d) { if (d.id === id) name = d.name || d.id; });
    return name;
  }

  function switchTab(key) {
    if (!state.dash || !state.dash.tabs[key]) return;
    state.activeTab = key;
    renderMain();
    var btn = null;
    Array.prototype.forEach.call(dom.tabs.querySelectorAll('[role="tab"]'), function (b) { if (b.getAttribute('data-tab') === key) btn = b; });
    if (btn) { try { btn.focus({ preventScroll: true }); } catch (err) { /* ignore */ } }
  }
  function toggleSeries(key) {
    if (!SERIES_META[key]) return;
    var i = state.chartSeries.indexOf(key);
    if (i !== -1) {
      if (state.chartSeries.length <= 1) { showToast('至少保留一条评分曲线'); return; }
      state.chartSeries.splice(i, 1);
    } else {
      state.chartSeries.push(key);
    }
    renderDetailDrawer(true);
  }

  // ------------------------------------------------------------ param mutations
  function resetParams(showMsg) {
    if (!state.data) return;
    state.params = makeParams(state.data);
    state.activeFunnelKey = null;
    renderMain();
    if (state.drawer && state.drawer.type === 'params') syncParamsDrawer(); else syncFilterControls();
    if (showMsg) showToast('已恢复演示快照默认参数（组权重 / 单指标权重 / E4 阈值 / 展示筛选）');
  }
  function resetFilters(showMsg) {
    if (!state.data) return;
    state.params.filters = defaultFilters(state.data);
    renderMain();
    if (state.drawer && state.drawer.type === 'params') syncParamsDrawer(); else syncFilterControls();
    if (showMsg) showToast('已恢复默认展示筛选（权重与 E4 阈值未变）');
  }
  function resetIndicatorWeights() {
    if (!state.data) return;
    getCatalog(state.data).list.forEach(function (c) {
      state.params.stock_indicator_weights[c.id] = { weight: 1, enabled: true };
    });
    renderMain();
    if (state.drawer && state.drawer.type === 'params') syncParamsDrawer();
    showToast('已恢复组内等权：B / C / E1–E3 全部 ×1 并启用');
  }
  function applyPreset(key) {
    if (!state.data) return;
    var presets = (state.data.parameters && Array.isArray(state.data.parameters.presets)) ? state.data.parameters.presets : [];
    var pr = null;
    presets.forEach(function (p) { if (p.key === key) pr = p; });
    if (!pr) { showToast('未找到该预设'); return; }
    GROUP_ORDER.forEach(function (k) {
      var v = num(pr.weights ? pr.weights[k] : null, null);
      if (v !== null) state.params.stock_weights[k] = clamp(v, 0, 60);
    });
    renderMain();
    if (state.drawer && state.drawer.type === 'params') syncParamsDrawer(); else syncFilterControls();
    showToast('已应用预设「' + (pr.label || pr.key) + '」：只影响个股层评分，不重新选方向');
  }
  function handleWeightInput(el) {
    var key = el.getAttribute('data-param-weight');
    if (!GROUP_META[key]) return;
    state.params.stock_weights[key] = clamp(num(el.value, 0), 0, 60);
    renderMain();
    updateParamsSummary();
  }
  function handleIndicatorWeight(el) {
    var id = el.getAttribute('data-param-indicator');
    var s = state.params.stock_indicator_weights[id];
    if (!s) return;
    s.weight = clamp(num(el.value, 1), 0, 3);
    renderMain();
    updateParamsSummary();
  }
  function handleIndicatorEnabled(el) {
    var id = el.getAttribute('data-indicator-enabled');
    var s = state.params.stock_indicator_weights[id];
    if (!s) return;
    s.enabled = el.checked === true;
    var row = el.closest ? el.closest('[data-iw-row]') : null;
    if (row) row.classList.toggle('is-disabled', !s.enabled);
    renderMain();
    updateParamsSummary();
  }
  function handleGateInput(el) {
    var key = el.getAttribute('data-gate');
    var max = key === 'min_adv_med_20' ? 500 : key === 'min_ffmc' ? 10000 : 5000;
    var raw = el.value, n = Number(raw);
    if (raw === '' || !isFinite(n) || n < 0) {
      showToast('E4 阈值必须为非负数字');
      updateParamsSummary();
      return;
    }
    state.params.hard_gates.e4[key] = clamp(n, 0, max);
    el.value = shortNum(state.params.hard_gates.e4[key]);
    renderMain();
    updateParamsSummary();
  }
  function handleFollowIndustry(el) {
    state.followIndustryFilter = el.checked === true;
    if (state.followIndustryFilter && state.drawer && state.drawer.type === 'industry') {
      var id = state.drawer.id;
      if (state.dash.selectedIds.indexOf(id) !== -1) {
        state.params.filters.direction = id;
        renderMain();
        showToast('已开启跟随：底部表按当前方向筛选（不改锁定的方向池）');
        return;
      }
      syncFilterControls();
    } else if (!state.followIndustryFilter) {
      showToast('已关闭联动：当前方向筛选保留，可在筛选栏调整');
    }
  }
  function focusStock(code) {
    if (!state.dash) return;
    var r = null;
    state.dash.rows.forEach(function (x) { if (x.code === code) r = x; });
    if (!r) { showToast('未找到该股票'); return; }
    var f = state.params.filters;
    f.search = code;
    f.direction = 'all';
    f.role = 'all';
    f.only_executable = false;
    f.only_gates_pass = false;
    f.min_composite = 0;
    f.min_trend = 0;
    f.max_risk = 100;
    f.min_coverage = 0;
    closeDrawers();
    syncFilterControls();
    renderMain();
    if (state.drawer && state.drawer.type === 'params') syncParamsDrawer();
    showToast('已仅看 ' + (r.name || code) + '；清空搜索可恢复完整清单');
  }
  function handleSort(key) {
    if (!state.params) return;
    var cur = normalizeSort(state.params.filters.sort).split('_');
    var nextDir;
    if (cur[0] === key) nextDir = cur[1] === 'desc' ? 'asc' : 'desc';
    else nextDir = key === 'risk' ? 'asc' : 'desc';
    state.params.filters.sort = key + '_' + nextDir;
    renderMain();
    if (state.drawer && state.drawer.type === 'params') updateParamsSummary();
  }

  // ------------------------------------------------------------ events
  function onClick(e) {
    var t = e.target;
    if (!t || !t.closest) return;
    var sortBtn = t.closest('[data-sort]');
    if (sortBtn) { handleSort(sortBtn.getAttribute('data-sort')); return; }
    var scrollBtn = t.closest('[data-scroll]');
    if (scrollBtn) { scrollToSection(scrollBtn.getAttribute('data-scroll')); return; }
    var trg = t.closest('[data-action]');
    if (!trg) return;
    var action = trg.getAttribute('data-action');
    var keyboard = e.detail === 0;
    if (action === 'close-drawer') { closeDrawers(); return; }
    if (!state.data) return;
    switch (action) {
      case 'open-market': openDetail('market'); break;
      case 'open-help': openDetail('help'); break;
      case 'open-params': openParams(); break;
      case 'open-top-stock':
        if (state.dash && state.dash.topSet.length) openStock(state.dash.topSet[0].code, 'card');
        else showToast('当前参数下没有可打开的研究清单股票；可先重置参数');
        break;
      case 'open-stock': openStock(trg.getAttribute('data-stock'), trg.getAttribute('data-from') || 'table'); break;
      case 'open-industry': openIndustry(trg.getAttribute('data-direction'), true); break;
      case 'filter-direction': {
        var dv = trg.getAttribute('data-direction');
        var nextD = state.params.filters.direction === dv ? 'all' : dv;
        state.params.filters.direction = nextD;
        renderMain();
        if (state.drawer && state.drawer.type === 'params') updateParamsSummary();
        showToast(nextD === 'all' ? '已取消方向筛选' : '已按方向筛选：' + (findDirName(dv) || dv) + '（再次点击取消）');
        break;
      }
      case 'filter-role': {
        var rv = trg.getAttribute('data-role');
        var nextR = state.params.filters.role === rv ? 'all' : rv;
        state.params.filters.role = nextR;
        renderMain();
        if (state.drawer && state.drawer.type === 'params') updateParamsSummary();
        showToast(nextR === 'all' ? '已取消角色筛选' : '已按角色筛选：' + rv + '（再次点击取消）');
        break;
      }
      case 'switch-tab': switchTab(trg.getAttribute('data-tab')); break;
      case 'toggle-funnel': {
        var fk = trg.getAttribute('data-funnel');
        state.activeFunnelKey = state.activeFunnelKey === fk ? null : fk;
        renderFunnel(state.dash);
        var fb = null;
        Array.prototype.forEach.call(dom.funnelStages.querySelectorAll('.funnel-stage'), function (b) { if (b.getAttribute('data-funnel') === fk) fb = b; });
        if (fb) { try { fb.focus({ preventScroll: true }); } catch (err) { /* ignore */ } }
        break;
      }
      case 'close-funnel': state.activeFunnelKey = null; renderFunnel(state.dash); break;
      case 'close-drawer': closeDrawers(); break;
      case 'reset-filters': resetFilters(true); break;
      case 'reset-params': resetParams(true); break;
      case 'reset-indicator-weights': resetIndicatorWeights(); break;
      case 'choose-preset': applyPreset(trg.getAttribute('data-preset')); break;
      case 'focus-stock': focusStock(trg.getAttribute('data-stock')); break;
      case 'toggle-series': toggleSeries(trg.getAttribute('data-series')); break;
      default: break;
    }
    void keyboard;
  }

  function onInput(e) {
    var t = e.target;
    if (!t || !t.getAttribute) return;
    if (t.getAttribute('data-filter') === 'search') { handleFilterControl(t, 'search'); return; }
    if (t.getAttribute('data-param-weight')) { handleWeightInput(t); return; }
    if (t.getAttribute('data-param-indicator')) { handleIndicatorWeight(t); return; }
  }

  function onChange(e) {
    var t = e.target;
    if (!t || !t.getAttribute) return;
    var filter = t.getAttribute('data-filter');
    if (filter) { handleFilterControl(t, filter); return; }
    if (t.getAttribute('data-gate')) { handleGateInput(t); return; }
    if (t.getAttribute('data-indicator-enabled')) { handleIndicatorEnabled(t); return; }
    if (t.getAttribute('data-ui') === 'follow-industry') { handleFollowIndustry(t); return; }
    if (t.getAttribute('data-ui') === 'industry-select') { openIndustry(t.value, true); return; }
  }

  function focusableIn(root) {
    var sel = 'button:not([disabled]), a[href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), summary, [tabindex]:not([tabindex="-1"])';
    return Array.prototype.filter.call(root.querySelectorAll(sel), function (el) {
      return el.getClientRects().length > 0;
    });
  }

  function onKeydown(e) {
    var active = document.activeElement;
    var isTab = active && active.getAttribute && active.getAttribute('role') === 'tab';
    if (isTab && (e.key === 'ArrowLeft' || e.key === 'ArrowRight' || e.key === 'Home' || e.key === 'End')) {
      var tabs = Array.prototype.filter.call(dom.tabs.querySelectorAll('[role="tab"]'), function (b) { return !b.disabled; });
      if (tabs.length) {
        var idx = tabs.indexOf(active);
        if (idx === -1) idx = 0;
        var next = idx;
        if (e.key === 'ArrowLeft') next = (idx - 1 + tabs.length) % tabs.length;
        else if (e.key === 'ArrowRight') next = (idx + 1) % tabs.length;
        else if (e.key === 'Home') next = 0;
        else if (e.key === 'End') next = tabs.length - 1;
        e.preventDefault();
        switchTab(tabs[next].getAttribute('data-tab'));
      }
      return;
    }
    if (e.key === 'Escape') {
      if (state.drawer) { e.preventDefault(); closeDrawers(); }
      return;
    }
    if (e.key === 'Tab') {
      var drawer = activeDrawerEl();
      if (!drawer) return;
      var f = focusableIn(drawer);
      if (!f.length) { e.preventDefault(); try { drawer.focus(); } catch (err) { /* ignore */ } return; }
      var first = f[0], last = f[f.length - 1];
      if (!drawer.contains(document.activeElement)) { e.preventDefault(); first.focus(); return; }
      if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
      else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
    }
  }

  function bindGlobalEvents() {
    document.addEventListener('click', onClick);
    document.addEventListener('input', onInput);
    document.addEventListener('change', onChange);
    document.addEventListener('keydown', onKeydown);
    if (dom.overlay) dom.overlay.addEventListener('click', closeDrawers);
    if (dom.refreshBtn) dom.refreshBtn.addEventListener('click', refreshData);
  }

  // ------------------------------------------------------------ refresh / boot
  function refreshData() {
    if (!global.fetch) { showToast('当前环境无法请求 /api/refresh'); return; }
    if (dom.refreshBtn) dom.refreshBtn.classList.add('spinning');
    fetch('/api/refresh', { method: 'POST', headers: { Accept: 'application/json' } })
      .then(function (r) {
        if (!r.ok) throw new Error('refresh HTTP ' + r.status);
        return fetch('/api/dashboard', { cache: 'no-store' });
      })
      .then(function (r) {
        if (!r.ok) throw new Error('dashboard HTTP ' + r.status);
        return r.json();
      })
      .then(function (data) {
        if (!validData(data)) throw new Error('快照结构不符合合同');
        loadData(data);
        showToast('已重新读取快照（' + (data.as_of || '—') + '）；仅重读 JSON，不会重跑真实管线');
      })
      .catch(function (err) {
        showToast('刷新失败：' + (err && err.message ? err.message : '未知错误') + '（请通过 server.mjs 访问）');
      })
      .then(function () {
        if (dom.refreshBtn) dom.refreshBtn.classList.remove('spinning');
      });
  }

  function loadData(data) {
    state.data = data;
    state.isDemo = detectDemo(data);
    state.defaults = makeParams(data);
    state.params = makeParams(data);
    state.activeTab = 'final';
    state.activeFunnelKey = null;
    state.chartSeries = ['T', 'H', 'F'];
    state.drawer = null;
    state.lastFocus = null;
    state.pendingDrawer = null;
    dom.detailDrawer.classList.remove('is-open');
    dom.detailDrawer.setAttribute('aria-hidden', 'true');
    dom.paramDrawer.classList.remove('is-open');
    dom.paramDrawer.setAttribute('aria-hidden', 'true');
    dom.overlay.hidden = true;
    document.body.classList.remove('drawer-open');
    populateFilterControls();
    syncFilterControls();
    renderMain();
    renderMethodMeta();
  }

  function boot() {
    cacheDom();
    bindGlobalEvents();
    var data = readInjectedData();
    if (!data) {
      renderFatal('未读取到 server.mjs 注入的演示快照：__INITIAL_DATA__ 占位符尚未被替换，或 JSON 无法解析。');
      return;
    }
    if (!validData(data)) {
      renderFatal('快照结构不符合前端合同：需要 market / industry.candidates / stock.candidates / parameters。');
      return;
    }
    state.data = data;
    state.isDemo = detectDemo(data);
    state.defaults = makeParams(data);
    state.params = makeParams(data);
    state.activeTab = 'final';
    state.activeFunnelKey = null;
    state.chartSeries = ['T', 'H', 'F'];
    state.pendingDrawer = null;
    populateFilterControls();
    applyHashState();
    renderMain();
    renderMethodMeta();
    var pd = state.pendingDrawer;
    state.pendingDrawer = null;
    if (pd) {
      if (pd.type === 'params') openParams();
      else if (pd.type === 'industry') openIndustry(pd.id, false);
      else if (pd.type === 'stock') openStock(pd.id, 'hash');
      else if (pd.type === 'market') openDetail('market');
      else if (pd.type === 'help') openDetail('help');
    }
  }

  if (typeof document !== 'undefined') {
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot, { once: true });
    else boot();
  }
})(typeof globalThis !== 'undefined' ? globalThis : this);
