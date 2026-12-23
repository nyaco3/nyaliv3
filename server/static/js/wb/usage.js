/* ============================================================
   NyaWorkbench.usage —— 右栏底部上下文用量的纯计算
   - 进度条：最新一轮 hit / miss / out 三段，各自按模型上下文上限折算宽度；
   - 左：会话累计缓存命中率；右：最新一轮 hit + miss + out（不再给出 “= x tokens”）；
   - 不画图例：颜色只做分段，数值经 title / aria-valuetext 提供。
   ============================================================ */
(function (global) {
  "use strict";

  const ns = (global.NyaWorkbench = global.NyaWorkbench || {});

  const SEGMENTS = Object.freeze([
    Object.freeze({ key: "hit", label: "缓存命中", field: "hit" }),
    Object.freeze({ key: "miss", label: "缓存未命中", field: "miss" }),
    Object.freeze({ key: "out", label: "输出", field: "completion" }),
  ]);

  const count = (value) => {
    const n = Number(value);
    return Number.isFinite(n) && n > 0 ? n : 0;
  };

  function formatTokens(value) {
    const n = count(value);
    if (n >= 1_000_000) {
      const v = n / 1_000_000;
      return (v >= 100 ? Math.round(v) : Number(v.toFixed(1))) + "M";
    }
    if (n >= 1_000) {
      const v = n / 1_000;
      return (v >= 100 ? Math.round(v) : Number(v.toFixed(1))) + "K";
    }
    return String(Math.round(n));
  }

  function formatNumber(value) {
    return Math.round(count(value)).toLocaleString("en-US");
  }

  /* UTF-8 字节：B / KB / MB（1024 进制，与工具详情的原始结果大小一致）。 */
  function formatBytes(value) {
    const n = count(value);
    if (n < 1024) return Math.round(n) + " B";
    if (n < 1024 * 1024) return (n / 1024).toFixed(n < 10 * 1024 ? 1 : 0) + " KB";
    return (n / (1024 * 1024)).toFixed(n < 10 * 1024 * 1024 ? 1 : 0) + " MB";
  }

  function hitRate(usage) {
    const hit = count(usage && usage.totalHit);
    const input = hit + count(usage && usage.totalMiss);
    const unknown = count(usage && usage.totalCacheUnknownTokens);
    const note = unknown ? `，另有 ${formatNumber(unknown)} 个输入 tokens 未报告缓存细分，已排除` : "";
    if (!input && (unknown || usage?.cacheKnown === false)) {
      return { value: null, text: "未知", low: false, title: "上游未报告缓存细分" };
    }
    if (!input) return { value: null, text: "—", low: false, title: "尚无输入 tokens" };
    const rate = hit / input;
    return {
      value: rate,
      text: (rate * 100).toFixed(rate >= 0.9995 ? 0 : 1) + "%" + (unknown ? "*" : ""),
      low: rate < 0.3,
      title: "累计命中 " + formatNumber(hit) + " / 已知输入 " + formatNumber(input) + " tokens" + note,
    };
  }

  /* usage：{tokens, hit, miss, completion, totalHit, totalMiss}；limit：上下文上限 tokens。 */
  function contextBar(usage, limit) {
    const u = usage || {};
    const cap = count(limit) || 1;
    let remaining = 100;
    const unknown = u.cacheKnown === false;
    const segments = SEGMENTS.map((seg) => {
      // 缓存细分未知时复用 miss 的 DOM 槽位，用中性色显示总输入。
      const unclassified = unknown && seg.key === "miss";
      const label = unclassified ? "输入（缓存未知）" : seg.label;
      const value = count(unclassified ? u.cacheUnknownTokens : u[seg.field]);
      const width = Math.min(remaining, (value / cap) * 100);
      remaining -= width;
      return {
        key: seg.key,
        label, unclassified,
        value,
        width: Number(width.toFixed(3)),
        title: unknown && seg.key === "hit" ? "缓存命中未知" : label + " " + formatNumber(value) + " tokens",
      };
    });
    const parts = segments.reduce((sum, seg) => sum + seg.value, 0);
    const tokens = count(u.tokens) || parts;
    const ratio = Math.min(1, tokens / cap);
    const rate = hitRate(u);
    const detail = segments.filter((seg) => !unknown || seg.key !== "hit")
      .map((seg) => seg.label + " " + formatNumber(seg.value)).join("，");
    return {
      segments,
      tokens,
      limit: cap,
      ratio,
      warn: ratio > 0.8,
      usedText: formatTokens(tokens) + " / " + formatTokens(cap),
      detailText: unknown ? `缓存未知 · ${formatTokens(u.cacheUnknownTokens)} 入 / ${formatTokens(u.completion)} 出`
        : segments.map((seg) => formatNumber(seg.value)).join(" + "),
      detailTitle: "最新一轮：" + detail,
      hitRate: rate,
      valueText: "上下文 " + formatTokens(tokens) + " / " + formatTokens(cap) + "，" + detail + " tokens",
    };
  }

  ns.usage = Object.freeze({ SEGMENTS, contextBar, hitRate, formatTokens, formatNumber, formatBytes });
})(typeof window !== "undefined" ? window : globalThis);
