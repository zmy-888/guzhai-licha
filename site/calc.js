/* 股债利差 · 前端计算模块
 * 纯函数，无 DOM 依赖；可在浏览器与 Node.js 中复用（用于测试）。
 * 序列行格式：[日期, 股债利差(%), 指数收盘, PE(TTM), 10年期国债收益率(%)]
 */
(function (root, factory) {
  if (typeof module === 'object' && module.exports) {
    module.exports = factory();
  } else {
    root.GuzhaiCalc = factory();
  }
})(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  var DATE_RE = /^(\d{4})-(\d{2})-(\d{2})$/;

  function parseDate(value) {
    var m = DATE_RE.exec(String(value || ''));
    if (!m) return null;
    return { y: Number(m[1]), m: Number(m[2]), d: Number(m[3]) };
  }

  function pad2(value) {
    return value < 10 ? '0' + value : String(value);
  }

  function pad4(value) {
    return String(value).padStart(4, '0');
  }

  function daysInMonth(year, month) {
    return new Date(Date.UTC(year, month, 0)).getUTCDate();
  }

  /**
   * 以自然月为单位移动日期。日期超过目标月天数时自动收敛到月末，避免 JS
   * Date.setMonth 的“3月31日减1个月变3月3日”这类溢出行为。
   * months 可为负数。
   */
  function shiftMonths(dateValue, months) {
    var p = parseDate(dateValue);
    if (!p) return String(dateValue || '');
    var total = p.y * 12 + (p.m - 1) - months;
    var year = Math.floor(total / 12);
    var monthIndex = total - year * 12;
    var month = monthIndex + 1;
    var day = Math.min(p.d, daysInMonth(year, month));
    return pad4(year) + '-' + pad2(month) + '-' + pad2(day);
  }

  /**
   * 计算滚动均值、±2σ 通道以及当前指标。
   * 通道严格按自然月窗口（如 30 个月）回溯；数据起点不足一个窗口时，
   * 该日期之前的均线与通道返回 null，避免用不完整样本制造“窄通道”的假象。
   */
  function computeMetrics(series, months, currentOverride) {
    months = Math.max(1, Math.round(Number(months) || 30));
    if (!Array.isArray(series) || series.length === 0) {
      return null;
    }

    var n = series.length;
    var ma = new Array(n).fill(null);
    var upper = new Array(n).fill(null);
    var lower = new Array(n).fill(null);
    var left = 0;
    var sum = 0;
    var sumSq = 0;
    var fullStart = shiftMonths(series[0][0], -months);
    var values = new Array(n);

    for (var i = 0; i < n; i++) {
      var row = series[i];
      var day = row[0];
      var value = Number(row[1]);
      values[i] = value;
      var windowStart = shiftMonths(day, months);
      // 双指针维护 [left, i] 区间，避免每个点都从头遍历。
      while (left < i && series[left][0] < windowStart) {
        sum -= values[left];
        sumSq -= values[left] * values[left];
        left += 1;
      }
      if (left === i) {
        sum = 0;
        sumSq = 0;
      }
      sum += value;
      sumSq += value * value;
      var count = i - left + 1;
      var mean = sum / count;
      var variance = Math.max(0, sumSq / count - mean * mean);
      var std = Math.sqrt(variance);
      if (day >= fullStart) {
        ma[i] = mean;
        upper[i] = mean + 2 * std;
        lower[i] = mean - 2 * std;
      }
    }

    var last = n - 1;
    var current = Number.isFinite(Number(currentOverride))
      ? Number(currentOverride)
      : values[last];

    var meanNow = ma[last];
    var stdNow = null;
    if (meanNow !== null) {
      stdNow = (upper[last] - meanNow) / 2;
    } else {
      // 兜底：数据长度不足一个完整窗口时，用现有全部样本计算通道。
      var fallbackSum = 0;
      var fallbackSq = 0;
      for (var k = 0; k < n; k++) {
        fallbackSum += values[k];
        fallbackSq += values[k] * values[k];
      }
      meanNow = fallbackSum / n;
      var fallbackVar = Math.max(0, fallbackSq / n - meanNow * meanNow);
      stdNow = Math.sqrt(fallbackVar);
      upper[last] = meanNow + 2 * stdNow;
      lower[last] = meanNow - 2 * stdNow;
      ma[last] = meanNow;
    }

    var upperNow = meanNow + 2 * stdNow;
    var lowerNow = meanNow - 2 * stdNow;
    var z = stdNow > 1e-12 ? (current - meanNow) / stdNow : 0;
    var signal = signalFor(z);
    var position = positionFor(z);

    var lastDate = series[last][0];
    var cutoff10y = shiftMonths(lastDate, 120);
    var values10y = [];
    for (var j = 0; j < n; j++) {
      if (series[j][0] >= cutoff10y) {
        values10y.push(values[j]);
      }
    }

    return {
      months: months,
      current: current,
      currentDate: lastDate,
      mean: meanNow,
      std: stdNow,
      upper: upperNow,
      lower: lowerNow,
      z: z,
      signal: signal,
      position: position,
      percentileAll: rankPercentile(values, current),
      percentile10y: rankPercentile(values10y, current),
      historyStart: series[0][0],
      historyEnd: lastDate,
      firstDate: series[0][0],
      ma: ma,
      upperSeries: upper,
      lowerSeries: lower,
      fullStart: fullStart,
    };
  }

  /**
   * 当前值严格小于样本中多少比例的值（0~1）。用于“高于约 X% 的历史交易日”。
   */
  function rankPercentile(values, target) {
    if (!Array.isArray(values) || values.length === 0) return null;
    var below = 0;
    for (var i = 0; i < values.length; i++) {
      if (values[i] < target) below += 1;
    }
    return below / values.length;
  }

  function signalFor(z) {
    if (z >= 2) {
      return {
        key: 'very-strong',
        label: '强',
        tone: 'strong',
        title: '股票相对债券吸引力：强',
        text: '利差位于 +2σ 上轨之上，处于历史较高区间，股票相对债券的性价比突出。',
      };
    }
    if (z >= 0.5) {
      return {
        key: 'strong',
        label: '偏强',
        tone: 'positive',
        title: '股票相对债券吸引力：偏强',
        text: '利差位于均线上方，股票相对债券的吸引力高于近期常态水平。',
      };
    }
    if (z > -0.5) {
      return {
        key: 'neutral',
        label: '中性',
        tone: 'neutral',
        title: '股票相对债券吸引力：中性',
        text: '利差处于滚动通道中部，股票相对债券的性价比接近近年的常态水平。',
      };
    }
    if (z > -2) {
      return {
        key: 'weak',
        label: '偏弱',
        tone: 'negative',
        title: '股票相对债券吸引力：偏弱',
        text: '利差位于均线下方，股票相对债券的吸引力弱于近期常态水平。',
      };
    }
    return {
      key: 'very-weak',
      label: '弱',
      tone: 'weak',
      title: '股票相对债券吸引力：弱',
      text: '利差位于 -2σ 下轨之下，处于历史较低区间，股票相对债券的性价比偏弱。',
    };
  }

  function positionFor(z) {
    if (z >= 2) return { key: 'above', label: '上轨之上' };
    if (z >= 1) return { key: 'upper', label: '上轨附近' };
    if (z > -1) return { key: 'middle', label: '通道中部' };
    if (z > -2) return { key: 'lower', label: '下轨附近' };
    return { key: 'below', label: '下轨之下' };
  }

  /** 把 z 映射到 [0,1]，用于轨道位置标尺；轨道范围取 -2.5σ ~ +2.5σ。 */
  function gaugePosition(z) {
    var value = (Number(z) + 2.5) / 5;
    return Math.max(0, Math.min(1, value));
  }

  /** 带符号的 σ 文本。 */
  function formatZ(z) {
    var value = Number(z);
    if (!Number.isFinite(value)) return '—';
    return (value >= 0 ? '+' : '') + value.toFixed(2) + 'σ';
  }

  return {
    parseDate: parseDate,
    shiftMonths: shiftMonths,
    computeMetrics: computeMetrics,
    rankPercentile: rankPercentile,
    signalFor: signalFor,
    positionFor: positionFor,
    gaugePosition: gaugePosition,
    formatZ: formatZ,
  };
});
