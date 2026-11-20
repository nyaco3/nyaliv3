/* ============================================================
   NyaWorkbench.math —— Markdown 里的 LaTeX：$…$ / $$…$$ / \(…\) / \[…\]

   识别放在 marked 的「词法」阶段（独立 Marked 实例 + 扩展，不改全局 marked）：
   - 围栏代码块、行内代码先被 marked 自身的规则吃掉 → 代码里的 $ 永不当公式；
   - 转义的 \$ 不被扩展匹配，交给 marked 的 escape 规则 → 输出字面 $；
   - 单 $ 行内公式按 pandoc 规则：开头 $ 后不能是空白、结尾 $ 前不能是空白、
     结尾 $ 后不能紧跟数字，且不跨行 → 「$5 和 $10」这类金额不会误判。

   公式源码从不进入 HTML：渲染器只输出带一次性 nonce 的空占位节点，
   DOMPurify 净化之后再用 KaTeX（trust:false，有限 maxSize / maxExpand）
   直接写进占位节点；伪造的占位（nonce 不符）只会被清空。
   ============================================================ */
(function (global) {
  "use strict";

  const ns = (global.NyaWorkbench = global.NyaWorkbench || {});

  /* 单次渲染的上限：超出的公式保持原文，不做渲染。 */
  const LIMITS = Object.freeze({ maxItems: 300, maxTexLength: 5000 });

  const KATEX_OPTIONS = Object.freeze({
    throwOnError: false,
    trust: false,          // 禁用 \href / \url / \includegraphics / \html* 等
    strict: "ignore",
    maxSize: 20,           // em：防止超大尺寸撑破布局
    maxExpand: 500,        // 宏展开上限：防止递归宏卡死页面
    output: "htmlAndMathml",
    errorColor: "#d96a63",
  });

  /* 当前正在同步解析的上下文（Marked#parse 是同步的，解析结束立即清空）。 */
  let active = null;
  const instances = new WeakMap();

  function makeNonce() {
    const cryptoApi = global.crypto;
    if (cryptoApi && typeof cryptoApi.getRandomValues === "function") {
      const bytes = new Uint8Array(8);
      cryptoApi.getRandomValues(bytes);
      return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
    }
    return Math.random().toString(36).slice(2) + Date.now().toString(36);
  }

  function escapeHtml(text) {
    return String(text).replace(/[&<>"']/g, (ch) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    }[ch]));
  }

  /* 记录一个候选公式；超出上限或内容为空时拒绝（返回 null，交还 marked 处理）。 */
  function accept(raw, tex, display, block) {
    const ctx = active;
    const body = String(tex || "");
    if (!ctx || !body.trim()) return null;
    if (ctx.count >= ctx.limits.maxItems || body.length > ctx.limits.maxTexLength) {
      ctx.skipped += 1;
      return null;
    }
    ctx.count += 1;
    return { type: block ? "nyaMathBlock" : "nyaMath", raw, tex: body.trim(), display, block };
  }

  /* ---- 行内规则（锚定在 src 开头） ---- */
  const DOUBLE_DOLLAR = /^\$\$(?!\$)([\s\S]+?)\$\$/;
  const BRACKET = /^\\\[([\s\S]+?)\\\]/;
  const PAREN = /^\\\(([\s\S]+?)\\\)/;
  // 内容：转义对（\x）或非 \ $ 换行字符；结尾 $ 后不能是数字或 $。
  const SINGLE_DOLLAR = /^\$(?![\s$])((?:\\[\s\S]|[^\\$\n])+?)\$(?![\d$])/;

  function inlineTokenizer(src) {
    let m = DOUBLE_DOLLAR.exec(src);
    if (m) return accept(m[0], m[1], true, false) || undefined;
    m = BRACKET.exec(src);
    if (m) return accept(m[0], m[1], true, false) || undefined;
    m = PAREN.exec(src);
    if (m) return accept(m[0], m[1], false, false) || undefined;
    m = SINGLE_DOLLAR.exec(src);
    if (m && !/\s$/.test(m[1])) return accept(m[0], m[1], false, false) || undefined;
    return undefined;
  }

  function inlineStart(src) {
    const index = src.search(/\$|\\[([]/);
    return index < 0 ? undefined : index;
  }

  /* ---- 块级规则：独占行的 $$ … $$ 与 \[ … \] ---- */
  // 内容里不能再出现结束分隔符：「$$a$$ 文字 $$b$$」不能被当成一个跨越两段的块。
  const BLOCK_DOLLAR = /^ {0,3}\$\$((?:[^$]|\$(?!\$))+?)\$\$[ \t]*(?:\n+|$)/;
  const BLOCK_BRACKET = /^ {0,3}\\\[((?:[^\\]|\\(?!\]))+?)\\\][ \t]*(?:\n+|$)/;

  function blockTokenizer(src) {
    let m = BLOCK_DOLLAR.exec(src);
    if (!m) m = BLOCK_BRACKET.exec(src);
    if (!m) return undefined;
    return accept(m[0], m[1], true, true) || undefined;
  }

  function blockStart(src) {
    const index = src.search(/^ {0,3}(?:\$\$|\\\[)/m);
    return index < 0 ? undefined : index;
  }

  function placeholder(token) {
    const ctx = active;
    if (!ctx) return escapeHtml(token.raw);
    const index = ctx.items.push({ tex: token.tex, display: !!token.display, raw: token.raw }) - 1;
    const tag = token.block ? "div" : "span";
    const cls = "nya-math" + (token.display ? " nya-math-display" : "");
    return "<" + tag + ' class="' + cls + '" data-nya-math="' + ctx.nonce + ":" + index + '"></' + tag + ">"
      + (token.block ? "\n" : "");
  }

  const EXTENSIONS = [
    { name: "nyaMathBlock", level: "block", start: blockStart, tokenizer: blockTokenizer, renderer: placeholder },
    { name: "nyaMath", level: "inline", start: inlineStart, tokenizer: inlineTokenizer, renderer: placeholder },
  ];

  function instanceFor(markedLib) {
    if (!markedLib || typeof markedLib.Marked !== "function") return null;
    let instance = instances.get(markedLib);
    if (!instance) {
      instance = new markedLib.Marked();
      instance.use({ extensions: EXTENSIONS });
      instances.set(markedLib, instance);
    }
    return instance;
  }

  /* Markdown → HTML（公式为占位）。返回 { html, ctx }；ctx 交给 hydrate。
     marked 版本不支持 Marked 实例时退回普通 parse（不识别公式，行为与改造前一致）。 */
  function render(markedLib, text, options, limits) {
    const ctx = {
      nonce: makeNonce(), items: [], count: 0, skipped: 0,
      limits: Object.assign({}, LIMITS, limits || {}),
    };
    const instance = instanceFor(markedLib);
    if (!instance) return { html: markedLib.parse(text || "", options), ctx };
    const previous = active;
    active = ctx;
    try {
      return { html: instance.parse(text || "", options), ctx };
    } finally {
      active = previous;
    }
  }

  /* 净化之后把占位换成 KaTeX 排版；KaTeX 不可用或排版失败时显示原始分隔符文本。 */
  function hydrate(root, ctx, katex) {
    if (!root || typeof root.querySelectorAll !== "function") return 0;
    const nodes = Array.from(root.querySelectorAll("[data-nya-math]"));
    let rendered = 0;
    nodes.forEach((node) => {
      const value = node.getAttribute("data-nya-math") || "";
      node.removeAttribute("data-nya-math");
      const sep = value.lastIndexOf(":");
      const nonce = sep > 0 ? value.slice(0, sep) : "";
      const index = Number(value.slice(sep + 1));
      const item = ctx && nonce === ctx.nonce && Number.isInteger(index) ? ctx.items[index] : null;
      if (!item) {
        node.textContent = "";
        return;
      }
      if (!katex || typeof katex.render !== "function") {
        node.textContent = item.raw;
        node.classList.add("is-raw");
        return;
      }
      try {
        katex.render(item.tex, node, Object.assign({}, KATEX_OPTIONS, { displayMode: item.display }));
        node.classList.add("is-rendered");
        rendered += 1;
      } catch (_) {
        node.textContent = item.raw;
        node.classList.add("is-raw");
      }
    });
    return rendered;
  }

  ns.math = Object.freeze({ LIMITS, KATEX_OPTIONS, render, hydrate });
})(typeof window !== "undefined" ? window : globalThis);
