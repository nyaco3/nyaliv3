/* mobile.js —— 手机布局的交互层（样式见 css/mobile.css）
 *
 * 只在 PHONE_QUERY 命中时生效；桌面上所有入口都被 CSS 隐藏，本脚本不改变桌面行为。
 *   - 三个面板：rail（左抽屉）/ agent（右抽屉）/ params（底部参数弹层），同一时刻最多开一个
 *   - 打开时：遮罩 + 其余区域 inert + 焦点移入面板；Esc / 点遮罩 / 关闭按钮 / 横滑关闭，焦点归还触发按钮
 *   - 在会话列表里打开会话或新建对话后自动收起左抽屉
 *   - 顶栏镜像：当前对话标题、思考强度档位、上下文占比圆环、后台运行小绿点
 *   - visualViewport：把 .app 托在 iOS 软键盘上方（写入 --m-vvh / --m-vvtop）
 * 不依赖 app.js 内部状态，只读取 DOM，因此 app.js 无需改动。
 */
(function () {
  "use strict";

  /* 与 css/mobile.css 的 @media 条件保持一致 */
  const PHONE_QUERY = "(max-width: 760px), (max-height: 500px) and (pointer: coarse)";
  const mq = window.matchMedia(PHONE_QUERY);
  const byId = (id) => document.getElementById(id);

  const app = document.querySelector(".app");
  const topbar = document.querySelector(".topbar");
  const shell = document.querySelector(".shell");
  const main = document.querySelector(".main");
  const rail = byId("rail");
  const agent = byId("agentRail");
  const controls = byId("topControls");
  const scrim = byId("mScrim");
  const railBtn = byId("mRailBtn");
  const agentBtn = byId("mAgentBtn");
  const paramsBtn = byId("mParamsBtn");
  if (!app || !topbar || !shell || !main || !rail || !agent || !controls || !scrim
      || !railBtn || !agentBtn || !paramsBtn) return;

  const PANELS = {
    rail: { cls: "m-rail-open", el: rail, btn: railBtn, open: "打开会话列表", close: "关闭会话列表" },
    agent: { cls: "m-agent-open", el: agent, btn: agentBtn, open: "打开 Agent 工作台", close: "关闭 Agent 工作台" },
    params: { cls: "m-params-open", el: controls, btn: paramsBtn, open: null, close: null },
  };

  let current = null;
  let returnFocus = null;
  let scrimTimer = null;

  /* 打开某面板时需要置为 inert 的区域（面板之外的一切可交互内容） */
  function inertTargets(name) {
    const topButtons = [railBtn, paramsBtn, agentBtn, byId("mTitle")];
    if (name === "params") return [shell].concat(topButtons);
    if (name === "rail") return [main, agent].concat(topButtons);
    return [main, rail].concat(topButtons);
  }

  function setInert(name, on) {
    inertTargets(name).forEach((node) => {
      if (!node) return;
      if (on) node.setAttribute("inert", "");
      else node.removeAttribute("inert");
    });
  }

  function showScrim() {
    clearTimeout(scrimTimer);
    scrim.hidden = false;
    requestAnimationFrame(() => scrim.classList.add("show"));
  }

  function hideScrim() {
    scrim.classList.remove("show");
    clearTimeout(scrimTimer);
    scrimTimer = setTimeout(() => { if (!current) scrim.hidden = true; }, 240);
  }

  function open(name) {
    if (!mq.matches || !PANELS[name]) return false;
    if (current === name) return true;
    const active = document.activeElement;
    if (current) close(false);
    const panel = PANELS[name];
    current = name;
    returnFocus = active && active !== document.body ? active : panel.btn;
    app.classList.add(panel.cls);
    panel.btn.setAttribute("aria-expanded", "true");
    if (panel.close) panel.btn.setAttribute("aria-label", panel.close);
    setInert(name, true);
    showScrim();
    if (!panel.el.hasAttribute("tabindex")) panel.el.setAttribute("tabindex", "-1");
    /* 聚焦面板容器本身而不是输入框：避免一打开抽屉就弹出软键盘 */
    requestAnimationFrame(() => panel.el.focus({ preventScroll: true }));
    return true;
  }

  function close(restoreFocus = true) {
    if (!current) return;
    const panel = PANELS[current];
    const name = current;
    current = null;
    app.classList.remove(panel.cls);
    panel.btn.setAttribute("aria-expanded", "false");
    if (panel.open) panel.btn.setAttribute("aria-label", panel.open);
    setInert(name, false);
    hideScrim();
    if (restoreFocus) {
      const target = returnFocus && document.contains(returnFocus) && !panel.el.contains(returnFocus)
        ? returnFocus : panel.btn;
      if (target && typeof target.focus === "function") target.focus({ preventScroll: true });
    }
    returnFocus = null;
  }

  function toggle(name) {
    if (current === name) close();
    else open(name);
  }

  railBtn.addEventListener("click", () => toggle("rail"));
  agentBtn.addEventListener("click", () => toggle("agent"));
  paramsBtn.addEventListener("click", (e) => {
    /* 阻止冒泡到 document：参数弹层的「点外部关闭」逻辑不需要处理这次点击 */
    e.stopPropagation();
    toggle("params");
  });
  scrim.addEventListener("click", () => close());
  const paramsClose = byId("mParamsClose");
  const agentClose = byId("mAgentClose");
  if (paramsClose) paramsClose.addEventListener("click", () => close());
  if (agentClose) agentClose.addEventListener("click", () => close());

  /* Esc：只在焦点位于当前面板（或页面本身）时处理，避免抢走上层弹窗的 Esc */
  document.addEventListener("keydown", (e) => {
    if (e.key !== "Escape" || !current) return;
    const panel = PANELS[current];
    if (panel.el.contains(e.target) || e.target === document.body || e.target === panel.el) {
      e.preventDefault();
      close();
    }
  });

  /* 左抽屉：打开会话 / 新建对话后自动收起（多选模式下点击只是勾选，不收起）。
     app.js 的处理器绑定在按钮本身，冒泡到这里时已经执行完毕。 */
  rail.addEventListener("click", (e) => {
    if (current !== "rail") return;
    const target = e.target instanceof Element ? e.target : null;
    if (!target) return;
    const convMain = target.closest(".conv-main");
    if (convMain && !convMain.closest(".conv-item.selectable")) {
      close();
      return;
    }
    if (target.closest("#newChatBtn")) close();
  });

  /* 横滑关闭抽屉：左抽屉向左滑、右抽屉向右滑；纵向滚动列表不受影响 */
  function bindSwipe(panelName, direction) {
    const el = PANELS[panelName].el;
    let x0 = 0;
    let y0 = 0;
    let tracking = false;
    el.addEventListener("touchstart", (e) => {
      if (current !== panelName || e.touches.length !== 1) { tracking = false; return; }
      tracking = true;
      x0 = e.touches[0].clientX;
      y0 = e.touches[0].clientY;
    }, { passive: true });
    el.addEventListener("touchend", (e) => {
      if (!tracking || current !== panelName) return;
      tracking = false;
      const t = e.changedTouches[0];
      const dx = (t.clientX - x0) * direction;
      const dy = Math.abs(t.clientY - y0);
      if (dx > 70 && dx > dy * 2) close();
    }, { passive: true });
  }
  bindSwipe("rail", -1);
  bindSwipe("agent", 1);

  /* 断点切换（旋转屏幕 / 调整窗口）：离开手机布局时收起所有面板并撤销 inert */
  function applyMode() {
    if (mq.matches) {
      controls.setAttribute("role", "dialog");
      controls.setAttribute("aria-label", "模型参数");
    } else {
      close(false);
      Object.keys(PANELS).forEach((name) => setInert(name, false));
      scrim.hidden = true;
      scrim.classList.remove("show");
      controls.removeAttribute("role");
      controls.removeAttribute("aria-label");
    }
    syncViewport();
  }
  if (mq.addEventListener) mq.addEventListener("change", applyMode);
  else if (mq.addListener) mq.addListener(applyMode);

  /* ---------- 顶栏镜像 ---------- */
  function rafBatch(fn) {
    let queued = false;
    return () => {
      if (queued) return;
      queued = true;
      requestAnimationFrame(() => { queued = false; fn(); });
    };
  }

  function observe(node, fn, options) {
    if (!node) return;
    new MutationObserver(fn).observe(node, options);
  }

  /* 标题：在对话中显示对话标题，否则显示品牌名 */
  const mTitle = byId("mTitle");
  const convInfo = byId("conversationInfo");
  const convTitle = byId("conversationTitle");
  const brandText = document.querySelector(".brand-name-text");
  const syncTitle = rafBatch(() => {
    if (!mTitle) return;
    const inConversation = convInfo && !convInfo.hidden && convTitle;
    const text = (inConversation ? convTitle.textContent : (brandText && brandText.textContent)) || "";
    if (mTitle.textContent !== text.trim()) mTitle.textContent = text.trim();
  });
  observe(convInfo, syncTitle, { attributes: true, attributeFilter: ["hidden"] });
  observe(convTitle, syncTitle, { childList: true, characterData: true, subtree: true });
  observe(brandText, syncTitle, { childList: true, characterData: true, subtree: true });

  /* 参数入口：镜像思考强度档位 / 名称 / Fast 标记，以及运行中禁用 */
  const effortBtn = byId("effortBtn");
  const effortName = byId("effortName");
  const fastMark = byId("effortFastMark");
  const mParamsName = byId("mParamsName");
  const mParamsFast = byId("mParamsFast");
  const syncParams = rafBatch(() => {
    if (!effortBtn) return;
    paramsBtn.dataset.step = effortBtn.dataset.step || "1";
    if (mParamsName && effortName) mParamsName.textContent = effortName.textContent;
    if (mParamsFast && fastMark) mParamsFast.hidden = fastMark.hidden;
    const label = effortBtn.getAttribute("aria-label") || "";
    paramsBtn.setAttribute("aria-label", "模型参数（" + label + "）");
  });
  observe(effortBtn, syncParams, { attributes: true, attributeFilter: ["data-step", "aria-label"] });
  observe(effortName, syncParams, { childList: true, characterData: true, subtree: true });
  observe(fastMark, syncParams, { attributes: true, attributeFilter: ["hidden"] });

  /* 工作台入口圆环：上下文占比 */
  const ctxBar = byId("ctxBar");
  const syncCtx = rafBatch(() => {
    if (!ctxBar) return;
    const now = Number(ctxBar.getAttribute("aria-valuenow")) || 0;
    const max = Number(ctxBar.getAttribute("aria-valuemax")) || 0;
    const ratio = max > 0 ? Math.min(1, Math.max(0, now / max)) : 0;
    agentBtn.style.setProperty("--m-ctx", ratio.toFixed(3));
    agentBtn.classList.toggle("is-warn", ctxBar.classList.contains("warn"));
    agentBtn.title = "Agent 工作台 · 上下文 " + Math.round(ratio * 100) + "%";
  });
  observe(ctxBar, syncCtx, { attributes: true, attributeFilter: ["aria-valuenow", "aria-valuemax", "class"] });

  /* 汉堡按钮小绿点：除当前会话外，还有会话在后台运行 / 等待回答 */
  const convList = byId("convList");
  const runDot = byId("mRunDot");
  const syncRunDot = rafBatch(() => {
    if (!convList || !runDot) return;
    runDot.hidden = !convList.querySelector(".conv-item.is-running:not(.active)");
  });
  observe(convList, syncRunDot, { childList: true, subtree: true, attributes: true, attributeFilter: ["class"] });

  /* ---------- iOS：禁止聚焦输入框时自动放大 ----------
     iOS 10+ 的 Safari 会忽略 maximum-scale 对双指缩放的限制（用户仍可手动放大），
     但会遵守它来阻止聚焦时的自动放大；Android 会把它当成禁止缩放，所以只对 iOS 加。 */
  const isIOS = /iP(hone|ad|od)/.test(navigator.userAgent)
    || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
  if (isIOS) {
    const meta = document.querySelector('meta[name="viewport"]');
    if (meta && !/maximum-scale/.test(meta.content)) meta.content += ", maximum-scale=1";
  }

  /* ---------- 视口：软键盘 ---------- */
  const vv = window.visualViewport;
  const root = document.documentElement;
  const rootStyle = root.style;

  function isEditable(node) {
    if (!node || node === document.body) return false;
    if (node.isContentEditable) return true;
    if (node.tagName === "TEXTAREA" || node.tagName === "SELECT") return true;
    return node.tagName === "INPUT"
      && !/^(range|checkbox|radio|button|submit|reset|file|color|image)$/i.test(node.type);
  }

  /* 编辑态（焦点在输入控件上）就直接跟随 visualViewport：不再用「视口差 > 120px」判断键盘——
     iOS 26 主屏幕模式下这个差值不可靠。没有软键盘时 vv.height 等于整屏，跟随也无害。
     缩放：用户可能设了页面缩放（实测 90% 时静止 vv.scale = 0.9），所以和「非编辑态时的缩放」比较，
     只在用户双指放大、偏离静止缩放时才暂停跟随。 */
  let restScale = vv ? (vv.scale || 1) : 1;
  function syncViewport() {
    const focused = !!(mq.matches && vv && isEditable(document.activeElement));
    if (vv && !focused) restScale = vv.scale || 1;
    const editing = focused && Math.abs((vv.scale || 1) - restScale) <= 0.02;
    root.classList.toggle("m-kb", editing);
    if (editing) {
      rootStyle.setProperty("--m-vvh", Math.round(vv.height) + "px");
      rootStyle.setProperty("--m-vvtop", Math.max(0, Math.round(vv.offsetTop)) + "px");
    } else {
      rootStyle.removeProperty("--m-vvh");
      rootStyle.removeProperty("--m-vvtop");
      /* 键盘收起后 iOS 偶尔把文档停在偏移处：复位 */
      if (mq.matches && !focused && (window.scrollY || window.pageYOffset)) window.scrollTo(0, 0);
    }
    if (diag) diag.render();
  }
  const scheduleViewport = rafBatch(syncViewport);
  if (vv) {
    vv.addEventListener("resize", scheduleViewport);
    vv.addEventListener("scroll", scheduleViewport);
  }
  window.addEventListener("resize", scheduleViewport);
  window.addEventListener("orientationchange", () => setTimeout(scheduleViewport, 300));
  /* 键盘升起有动画，部分系统版本只在动画开始时发一次 resize：聚焦后再补几次采样 */
  document.addEventListener("focusin", () => {
    scheduleViewport();
    [120, 300, 600].forEach((ms) => setTimeout(scheduleViewport, ms));
  });
  document.addEventListener("focusout", () => setTimeout(scheduleViewport, 60));

  /* ---------- 临时诊断面板（排查 iOS 26 主屏幕模式底部空白用，定位后删除） ----------
     连续点击顶栏标题 5 次显示 / 隐藏；面板不拦截触摸，只读取尺寸，不发任何请求。 */
  let diag = null;
  function createDiag() {
    const panel = document.createElement("pre");
    panel.setAttribute("aria-hidden", "true");
    panel.style.cssText = "position:fixed;left:6px;right:6px;top:calc(env(safe-area-inset-top,0px) + 52px);"
      + "z-index:99999;margin:0;padding:8px 10px;border-radius:10px;background:rgba(0,0,0,.78);color:#7CFFB2;"
      + "font:11px/1.45 ui-monospace,Menlo,monospace;white-space:pre-wrap;pointer-events:none;";
    /* 探针：各种视口单位与安全区的实际像素值，以及 fixed bottom:0 实际停在哪里 */
    const probe = document.createElement("div");
    probe.style.cssText = "position:fixed;left:0;top:0;width:1px;visibility:hidden;pointer-events:none;";
    const units = {};
    ["100vh", "100svh", "100lvh", "100dvh"].forEach((u) => {
      const d = document.createElement("div");
      d.style.height = u;
      d.style.position = "absolute";
      probe.appendChild(d);
      units[u] = d;
    });
    const safe = document.createElement("div");
    safe.style.cssText = "position:absolute;padding-top:env(safe-area-inset-top,0px);padding-bottom:env(safe-area-inset-bottom,0px);";
    probe.appendChild(safe);
    const bottomProbe = document.createElement("div");
    bottomProbe.style.cssText = "position:fixed;left:0;bottom:0;width:1px;height:1px;visibility:hidden;pointer-events:none;";
    /* 绘制实验：三条色带分别用不同方式贴底，看哪种能画进底部空白区
         红：文档内 absolute，底边 = 100lvh（非 fixed）
         蓝：fixed，底边 = 100lvh
         绿：fixed bottom:0（对照：当前布局的底边） */
    const bar = (css, color, label) => {
      const b = document.createElement("div");
      b.textContent = label;
      b.style.cssText = css + "width:33.3%;height:40px;z-index:99998;pointer-events:none;background:" + color
        + ";color:#fff;font:bold 11px/40px ui-monospace,Menlo,monospace;text-align:center;";
      return b;
    };
    const bars = [
      bar("position:absolute;left:0;top:calc(100lvh - 40px);", "rgba(230,40,40,.9)", "ABS lvh"),
      bar("position:fixed;left:33.3%;top:calc(100lvh - 40px);", "rgba(40,90,230,.9)", "FIX lvh"),
      bar("position:fixed;right:0;bottom:0;", "rgba(30,170,80,.9)", "FIX b:0"),
    ];
    document.body.append(probe, bottomProbe, panel, ...bars);
    const r = (n) => Math.round(n * 10) / 10;
    const rect = (sel) => {
      const node = typeof sel === "string" ? document.querySelector(sel) : sel;
      if (!node) return "-";
      const b = node.getBoundingClientRect();
      return r(b.top) + ".." + r(b.bottom);
    };
    const cs = getComputedStyle(safe);
    const render = () => {
      const a = document.activeElement;
      panel.textContent = [
        "standalone " + navigator.standalone + " / display-mode " + window.matchMedia("(display-mode: standalone)").matches,
        "screen " + screen.width + "x" + screen.height + "  dpr " + window.devicePixelRatio,
        "inner " + window.innerWidth + "x" + window.innerHeight + "  outerH " + window.outerHeight,
        "client " + root.clientWidth + "x" + root.clientHeight + "  scrollY " + r(window.scrollY),
        vv ? "vv " + r(vv.width) + "x" + r(vv.height) + "  offTop " + r(vv.offsetTop) + "  pageTop " + r(vv.pageTop) + "  scale " + r(vv.scale) : "vv -",
        Object.keys(units).map((u) => u + " " + r(units[u].getBoundingClientRect().height)).join("  "),
        "safe top " + cs.paddingTop + "  bottom " + cs.paddingBottom,
        "fixed bottom:0 -> y " + r(bottomProbe.getBoundingClientRect().bottom),
        "app " + rect(".app") + "  composer " + rect("#composer"),
        "focus " + (a ? a.tagName + (a.id ? "#" + a.id : "") : "-") + "  m-kb " + root.classList.contains("m-kb")
          + "  --m-vvh " + (rootStyle.getPropertyValue("--m-vvh") || "-"),
        "ua " + navigator.userAgent.replace(/^Mozilla\/5\.0 /, "").slice(0, 90),
      ].join("\n");
    };
    const timer = setInterval(render, 500);
    render();
    return { render, destroy() { clearInterval(timer); panel.remove(); probe.remove(); bottomProbe.remove(); bars.forEach((b) => b.remove()); } };
  }
  const mTitleEl = byId("mTitle");
  if (mTitleEl) {
    let taps = [];
    mTitleEl.addEventListener("click", () => {
      const now = Date.now();
      taps = taps.filter((t) => now - t < 2000).concat(now);
      if (taps.length < 5) return;
      taps = [];
      if (diag) { diag.destroy(); diag = null; } else { diag = createDiag(); }
    });
  }

  applyMode();
  syncTitle();
  syncParams();
  syncCtx();
  syncRunDot();

  window.NyaliMobile = {
    query: PHONE_QUERY,
    isPhone: () => mq.matches,
    open,
    close,
    get current() { return current; },
  };
})();
