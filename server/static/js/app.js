/* ============================================================
   Nyaliv3 · Agent 控制台 —— 对话控制台交互
   1) 拉取场景列表（GET /api/roles）与历史会话（GET /api/conversations）
   2) 左侧：新建对话按钮 + 搜索框（GET /api/conversations/search）+ 历史会话列表；
      只有新建对话时可以选择场景（ScenarioPrompt），历史会话回到固定场景继续聊
   3) 以 NDJSON 流式对话（POST /api/chat），每次发送自动持久化到
      会话数据库（服务端写回完整历史，含工具消息）
      推理 →「思维流」面板实时涌入，结束后装订成「已深度思考」
      正文 → 直接排版在夜空里
      工具 → 终端日志式 chips；停止显式取消后台 Run，断线仅重连订阅
   ============================================================ */
(function () {
  "use strict";

  // Authentication transport is scoped to this application, never window.fetch.
  const fetch = (...args) => window.NyaliAuth.fetch(...args);
  const authBlocked = () => !window.NyaliAuth || window.NyaliAuth.blocked();
  let eventsBound = false, appInitializing = false, initAgain = false;
  // 计划任务只在进入标签 / 手动刷新 / 操作响应时读取；这里只有本地倒计时，没有轮询定时器。
  let scheduleCountdownTimer = null;
  let pendingAuthDraft = null;
  // 工作台模块（js/wb/*.js，先于本文件加载）：纯函数与可复用组件。
  const WB = window.NyaWorkbench || {};
  let authGeneration = 0; // Invalidates multi-step writes when authentication is interrupted.
  const $ = (sel) => document.querySelector(sel);

  const els = {
    convList: $("#convList"),
    convScroller: $(".rail-convs"), // 历史会话列表的滚动容器（仅列表区滚动）
    convSearch: $("#convSearch"),
    // 会话分组：胶囊条（全部 / 未分组 / 各分组）+ 进入分组后的面包屑
    convGroups: $("#convGroups"),
    convGroupChips: $("#convGroupChips"),
    addGroupBtn: $("#addGroupBtn"),
    convGroupBar: $("#convGroupBar"),
    groupBackBtn: $("#groupBackBtn"),
    groupCurrentName: $("#groupCurrentName"),
    groupCurrentCount: $("#groupCurrentCount"),
    renameGroupBtn: $("#renameGroupBtn"),
    deleteGroupBtn: $("#deleteGroupBtn"),
    railHandle: $("#railHandle"),
    settingsBtn: $("#settingsBtn"),
    multiBtn: $("#multiBtn"),
    cancelMultiBtn: $("#cancelMultiBtn"),
    moveGroupBtn: $("#moveGroupBtn"),
    deleteMultiBtn: $("#deleteMultiBtn"),
    emptyState: $("#emptyState"),
    thread: $("#thread"),
    jumpBottom: $("#jumpBottom"),
    composer: $("#composer"),
    input: $("#input"),
    expandInputBtn: $("#expandInputBtn"),
    composerExpandHint: $("#composerExpandHint"),
    sendBtn: $("#sendBtn"),
    stopBtn: $("#stopBtn"),
    modelSel: null, // 模型选择门面（按钮 + alert 式弹窗），见 makeModelPicker()
    effortSel: null, // 思考强度控件门面（按钮 + 悬浮滑杆），见 makeEffortControl()
    newChatBtn: $("#newChatBtn"),
    liveRegion: $("#liveRegion"),
    // 右栏：Agent 详情 + 状态 + 模型与上下文
    agentName: $("#agentName"),
    agentDesc: $("#agentDesc"),
    agentTools: $("#agentTools"),
    agentAvatarGlyph: $("#agentAvatarGlyph"),
    conversationInfo: $("#conversationInfo"),
    conversationTitle: $("#conversationTitle"),
    conversationCwd: $("#conversationCwd"),
    renameConversationBtn: $("#renameConversationBtn"),
    agentProgressCard: $("#agentProgressCard"),
    agentProgress: $("#agentProgress"),
    ctxBlock: $("#ctxBlock"),
    ctxUsed: $("#ctxUsed"),
    ctxDetail: $("#ctxDetail"),
    ctxCost: $("#ctxCost"),
    ctxHitRate: $("#ctxHitRate"),
    tempSel: null, // 温度控件门面，见 makeSamplingControl()
    topPSel: null, // top_p 控件门面
    fastSel: null, // GPT Fast 可选服务等级
    ctxFill: $("#ctxFill"),
    ctxBar: $("#ctxBar"),
    // 上下文折叠（小按钮 + 小窗）
    foldBtn: $("#foldBtn"),
    foldDot: $("#foldDot"),
    foldPopover: $("#foldPopover"),
    foldClose: $("#foldClose"),
    foldSlider: $("#foldSlider"),
    foldMaxLabel: $("#foldMaxLabel"),
    foldSummary: $("#foldSummary"),
    foldCursor: $("#foldCursor"),
    foldApply: $("#foldApply"),
    foldReset: $("#foldReset"),
    foldStatus: $("#foldStatus"),
    // 工作台：Fast 开关、上下文三段条、分组下拉、附件、右栏标签
    fastToggle: $("#fastToggle"),
    effortFastMark: $("#effortFastMark"),
    ctxSegs: Array.from(document.querySelectorAll("#ctxFill .ctx-seg")),
    ctxHitRateWrap: $("#ctxHitRateWrap"),
    convGroupTrigger: $("#convGroupTrigger"),
    convGroupTriggerName: $("#convGroupTriggerName"),
    convGroupTriggerCount: $("#convGroupTriggerCount"),
    convGroupPop: $("#convGroupPop"),
    composerChips: $("#composerChips"),
    composerAttachments: $("#composerAttachments"),
    attachBtn: $("#attachBtn"),
    attachMenu: $("#attachMenu"),
    attachUploadBtn: $("#attachUploadBtn"),
    attachServerBtn: $("#attachServerBtn"),
    attachFileInput: $("#attachFileInput"),
    conversationReadonly: $("#conversationReadonly"),
    wbTabs: $("#wbTabs"),
    wbBadgeTools: $("#wbBadgeTools"),
    wbBadgeTodo: $("#wbBadgeTodo"),
    wbBadgeSchedule: $("#wbBadgeSchedule"),
    wbToolsStamp: $("#wbToolsStamp"),
    wbToolsRefresh: $("#wbToolsRefresh"),
    wbContextBody: $("#wbContextBody"),
    wbContextRefresh: $("#wbContextRefresh"),
    wbTodoBody: $("#wbTodoBody"),
    wbScheduleBody: $("#wbScheduleBody"),
    wbScheduleStamp: $("#wbScheduleStamp"),
    wbScheduleRefresh: $("#wbScheduleRefresh"),
    wbAsyncBody: $("#wbAsyncBody"),
    wbAsyncStamp: $("#wbAsyncStamp"),
    wbAsyncRefresh: $("#wbAsyncRefresh"),
  };

  /* ---------- 模型单价已迁至后端（server/pricing.py）：开销由后端按实际
     使用模型单价累计并随 usage 段 / 会话记录下发，前端仅展示，不再本地计算 ---------- */

  /* 上下文窗口上限：由 GET /api/models 提供（state.ctxLimit），跟随所选模型切换；
     保留 1M 兜底常量，模型列表未加载 / 未知模型时回退 */
  const DEFAULT_CTX_LIMIT = 1_000_000;

  /* ---------- 思考强度控件：按钮 + 悬浮滑杆 ----------
     对外暴露与原生 <select> 相同的接口（value / addEventListener），
     使既有调用点（effortThinking、createConversation、saveConvSettings 等）
     无需任何改动。 */
  const EFFORT_STEPS = [
    { key: "none", name: "飘絮", full: "飘絮 · none 不思考" },
    { key: "minimal", name: "微澜", full: "微澜 · minimal" },
    { key: "low", name: "流云", full: "流云 · low" },
    { key: "medium", name: "浮光", full: "浮光 · medium" },
    { key: "high", name: "星野", full: "星野 · high" },
    { key: "xhigh", name: "银河", full: "银河 · xhigh" },
    { key: "max", name: "极光", full: "极光 · max" },
    { key: "persistent", name: "星穹", full: "星穹 · persistent" },
  ];
  const EFFORT_THEME_NAMES = {
    dark: ["Non", "Min", "Low", "Med", "Hi", "Ex", "Max", "Persistent"],
    prism: ["Easy", "Basic", "Advanced", "Expert", "Master", "Re: Master", "Strong", "UTAGE"],
  };
  function effortName(i) {
    const names = EFFORT_THEME_NAMES[document.documentElement.dataset.theme];
    return names ? names[i - 1] : EFFORT_STEPS[i - 1].name;
  }
  function effortFull(i) {
    const s = EFFORT_STEPS[i - 1];
    return effortName(i) + s.full.slice(s.name.length);
  }
  function storedEffort(key) {
    return key === "ultra" ? "max" : key;
  }
  function subagentEffortName(key, chip = false) {
    key = storedEffort(key);
    const index = EFFORT_STEPS.findIndex((step) => step.key === key);
    if (index >= 0 && (EFFORT_THEME_NAMES[document.documentElement.dataset.theme] || key === "persistent")) {
      return effortName(index + 1);
    }
    return chip && key === "none" ? "不思考" : key;
  }
  /* 旧五档键别名（旧会话 / 旧缓存）：与服务端 LEGACY_EFFORT_ALIASES 一致 */
  const EFFORT_LEGACY = { fast: "none", turbo: "low" };
  const EFFORT_INDEX = {};
  EFFORT_STEPS.forEach((s, i) => { EFFORT_INDEX[s.key] = i + 1; });
  const prefersReducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  const parameterPopovers = [];

  function makeParameterPopover(root, btn, pop, focusTarget) {
    let closeTimer = null;
    let openFrame = null;

    function close(immediate = false) {
      clearTimeout(closeTimer);
      cancelAnimationFrame(openFrame);
      pop.classList.remove("show");
      btn.setAttribute("aria-expanded", "false");
      if (immediate || prefersReducedMotion) {
        pop.hidden = true;
      } else {
        closeTimer = setTimeout(() => { pop.hidden = true; }, 180);
      }
    }

    function open() {
      if (btn.disabled) return false;
      // 切换参数时立即隐藏其他弹窗，包括尚未结束的出场动画。
      parameterPopovers.forEach((other) => { if (other !== control) other.close(true); });
      clearTimeout(closeTimer);
      cancelAnimationFrame(openFrame);
      pop.hidden = false;
      btn.setAttribute("aria-expanded", "true");
      openFrame = requestAnimationFrame(() => {
        pop.classList.add("show");
        focusTarget.focus();
      });
      return true;
    }

    const control = { close, open };
    parameterPopovers.push(control);
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      if (btn.disabled) return;
      if (btn.getAttribute("aria-expanded") === "true") {
        close();
        return;
      }
      open();
    });
    root.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        close();
        btn.focus();
      }
    });
    document.addEventListener("click", (e) => {
      if (!pop.hidden && !root.contains(e.target)) close();
    });
    return control;
  }

  // 场景使用设备当地时间，不解析用户填写的 deadline，也不模拟上游进度。
  const sky = $(".persistent-sky");
  const skyRoot = document.documentElement;
  let skyTick, skyEntrance;
  function syncSkyClock() {
    clearTimeout(skyTick);
    const enabled = skyRoot.hasAttribute("data-persistent");
    skyRoot.toggleAttribute("data-sky-paused", enabled && document.hidden);
    if (!enabled || document.hidden) {
      clearTimeout(skyEntrance);
      skyRoot.removeAttribute("data-sky-entry");
      return;
    }
    const now = new Date();
    const hour = now.getHours() + now.getMinutes() / 60;
    const ramp = (from, to) => Math.min(1, Math.max(0, (hour - from) / (to - from)));
    const day = ramp(5, 8) - ramp(16, 20);
    const gold = 0.7 * (ramp(5, 6.5) - ramp(6.5, 8)) + ramp(16, 18.5) - ramp(18.5, 23);
    sky.style.setProperty("--sky-day", `${day * 100}%`);
    sky.style.setProperty("--sky-gold", `${gold * 100}%`);
    sky.style.setProperty("--sky-night", 1 - day);
    sky.style.setProperty("--sky-phase", `${hour / 24}turn`);
    skyTick = setTimeout(syncSkyClock, 60000 - now.getSeconds() * 1000 - now.getMilliseconds());
  }
  document.addEventListener("visibilitychange", syncSkyClock);

  function syncSkyRun() {
    const turn = state.activeTurn;
    const live = skyRoot.hasAttribute("data-persistent") && state.busy && state.run.status === "running"
      && !state.run.cancelling && !state.waiting && turn && !turn.terminal && !turn.replaying
      && !turn.subagentResume && (!turn.connectionStatus || turn.connectionStatus.hidden);
    skyRoot.toggleAttribute("data-persistent-live", !!live);
  }

  function makeEffortControl() {
    const btn = $("#effortBtn");
    const pop = $("#effortPop");
    const slider = $("#effortSlider");
    const nameEl = $("#effortName");
    const popName = $("#effortPopName");
    const stops = pop.querySelectorAll(".effort-stops span");
    const deadline = $("#reasoningDeadline");
    const listeners = { input: [], change: [] };
    let step = 1; // 与原生 select 默认选中第一项（none）一致

    function info(i) { return EFFORT_STEPS[i - 1]; }
    function normalizeDeadline(value) { return value?.trim() || deadline.defaultValue; }
    function render(fromUser = false) {
      const full = effortFull(step);
      btn.dataset.step = String(step);
      pop.dataset.step = String(step);
      nameEl.textContent = effortName(step);
      popName.textContent = full;
      stops.forEach((stop, i) => { stop.textContent = effortName(i + 1); });
      const persistent = info(step).key === "persistent";
      deadline.parentElement.hidden = !persistent;
      if (persistent !== skyRoot.hasAttribute("data-persistent")) {
        skyRoot.toggleAttribute("data-persistent", persistent);
        syncSkyClock();
        syncSkyRun();
        if (persistent && fromUser === true && !document.hidden) {
          skyRoot.setAttribute("data-sky-entry", "");
          skyEntrance = setTimeout(() => skyRoot.removeAttribute("data-sky-entry"), 1400);
        }
      }
      const fastOn = !!(els.fastSel && els.fastSel.value === "priority");
      btn.setAttribute("aria-label", "思考强度：" + full + (fastOn ? "，GPT Fast 已开启" : ""));
      slider.setAttribute("aria-label", "思考强度：" + effortName(1) + "最浅，" + effortName(8) + "最深");
      slider.setAttribute("aria-valuetext", full);
    }

    function emit(ev) { listeners[ev].forEach((fn) => fn()); }

    const popover = makeParameterPopover($("#effortCtl"), btn, pop, slider);

    /* 事件绑定 */
    slider.addEventListener("input", () => {
      if (slider.disabled) return;
      step = Number(slider.value);
      render(true);
      emit("input");
    });

    slider.addEventListener("change", () => {
      if (slider.disabled) return;
      step = Number(slider.value);
      render(true);
      emit("change");
    });

    deadline.addEventListener("input", () => emit("input"));
    deadline.addEventListener("change", () => {
      deadline.value = normalizeDeadline(deadline.value);
      emit("change");
    });
    deadline.addEventListener("keydown", (e) => {
      if (e.key !== "Enter" || WB.slash.isComposing(e)) return;
      e.preventDefault();
      slider.focus();
    });
    window.addEventListener("nyali:personalization", render);
    render();

    return {
      get deadline() { return normalizeDeadline(deadline.value); },
      set deadline(value) { deadline.value = normalizeDeadline(value); },
      get value() { return info(step).key; },
      set value(v) {
        const idx = EFFORT_INDEX[EFFORT_LEGACY[v] || storedEffort(v)];
        if (!idx) return;
        step = idx;
        slider.value = String(idx);
        render();
      },
      /* 斜杠命令 /effort：打开弹层，或按用户指定档位设置（与拖动滑杆同样触发保存）。 */
      open() {
        const mobileBtn = $("#mParamsBtn");
        if (mobileBtn.getClientRects().length) mobileBtn.click();
        else requestAnimationFrame(popover.open); // 等斜杠菜单的点击冒泡结束，避免被当成外部点击关闭
      },
      setFromUser(key) {
        const idx = EFFORT_INDEX[EFFORT_LEGACY[key] || key];
        if (!idx || slider.disabled) return false;
        step = idx;
        slider.value = String(idx);
        render(true);
        emit("input");
        emit("change");
        return true;
      },
      addEventListener(ev, fn) {
        if (listeners[ev]) listeners[ev].push(fn);
      },
    };
  }

  els.effortSel = makeEffortControl();

  /* ---------- 采样参数控件：温度 / top_p ----------
     与「强度」同款的按钮 + 悬浮滑杆，连续刻度。value 为 null 表示「默认」
     （不向上游发送该参数）；number 为显式设置值。接口与 effort 门面一致
     （value / addEventListener），并提供 setDisabled 供运行中锁定。 */
  function makeSamplingControl(rootSel, { label, min, max, step, initial, digits }) {
    const root = $(rootSel);
    const btn = root.querySelector('[data-role="btn"]');
    const pop = root.querySelector('[data-role="pop"]');
    const slider = root.querySelector('[data-role="slider"]');
    const nameEl = root.querySelector('[data-role="name"]');
    const popName = root.querySelector('[data-role="popName"]');
    const reset = root.querySelector('[data-role="reset"]');
    const listeners = { input: [], change: [] };
    const popover = makeParameterPopover(root, btn, pop, slider);
    let value = null;
    let disabled = false;

    const fmt = (v) => Number(v).toFixed(digits);

    function render() {
      const shown = value === null ? initial : value;
      slider.value = String(shown);
      pop.style.setProperty("--p", String((shown - min) / (max - min)));
      const text = value === null ? "默认" : fmt(value);
      nameEl.textContent = text;
      popName.textContent = label + " · " + text;
      btn.classList.toggle("is-set", value !== null);
      pop.classList.toggle("is-set", value !== null);
      btn.setAttribute("aria-label", label + "：" + text + (disabled ? "（运行中不可调整）" : ""));
      slider.setAttribute("aria-valuetext", text);
      slider.disabled = disabled;
      reset.disabled = disabled || value === null;
      btn.disabled = disabled;
    }

    function emit(ev) { listeners[ev].forEach((fn) => fn()); }

    slider.addEventListener("input", () => {
      if (disabled) return;
      const v = Math.min(max, Math.max(min, Number(slider.value)));
      value = Math.round(v / step) * step;
      value = Number(value.toFixed(digits + 2));
      render();
      emit("input");
    });
    slider.addEventListener("change", () => { if (!disabled) emit("change"); });
    reset.addEventListener("click", () => {
      if (disabled || value === null) return;
      value = null;
      render();
      emit("input");
      emit("change");
    });
    render();
    return {
      get value() { return value; },
      set value(v) {
        const n = v === null || v === undefined || v === "" ? NaN : Number(v);
        value = Number.isFinite(n) ? Math.min(max, Math.max(min, n)) : null;
        render();
      },
      setDisabled(flag) {
        disabled = !!flag;
        if (disabled) popover.close(true);
        render();
      },
      addEventListener(ev, fn) { if (listeners[ev]) listeners[ev].push(fn); },
    };
  }

  els.tempSel = makeSamplingControl("#tempCtl", {
    label: "温度", min: 0, max: 2, step: 0.05, initial: 1, digits: 2,
  });
  els.topPSel = makeSamplingControl("#topPCtl", {
    label: "top_p", min: 0, max: 1, step: 0.01, initial: 1, digits: 2,
  });

  /* GPT Fast：强度弹层标题左侧的小闪电（aria-pressed）。value 为 "priority" | null：
     null = 不发送 service_tier（默认）；不再有独立下拉。运行中禁用，与其他参数一致。 */
  function makeFastControl() {
    const btn = els.fastToggle;
    const mark = els.effortFastMark;
    const effortBtn = $("#effortBtn");
    const listeners = { input: [], change: [] };
    let value = null;
    let disabled = false;

    function render() {
      const on = value === "priority";
      btn.setAttribute("aria-pressed", String(on));
      btn.classList.toggle("is-on", on);
      btn.disabled = disabled;
      btn.setAttribute("aria-label", "GPT Fast 优先处理：" + (on ? "开启" : "关闭")
        + (disabled ? "（运行中不可调整）" : ""));
      if (mark) mark.hidden = !on;
      if (effortBtn) {
        const base = (effortBtn.getAttribute("aria-label") || "").replace(/，GPT Fast 已开启$/, "");
        effortBtn.setAttribute("aria-label", base + (on ? "，GPT Fast 已开启" : ""));
      }
    }

    function set(next, notify) {
      const normalized = next === "priority" ? "priority" : null;
      if (normalized === value && !notify) return;
      value = normalized;
      render();
      if (notify) ["input", "change"].forEach((ev) => listeners[ev].forEach((fn) => fn()));
    }

    btn.addEventListener("click", (event) => {
      event.stopPropagation(); // 弹层外点击会关闭弹层；开关在弹层内部
      if (disabled) return;
      set(value === "priority" ? null : "priority", true);
      announce(value === "priority" ? "已开启 GPT Fast 优先处理" : "已关闭 GPT Fast，恢复默认");
    });

    render();
    return {
      get value() { return value; },
      set value(v) { set(v, false); },
      get disabled() { return disabled; },
      /* 斜杠命令 /fast 使用：与点击开关同一路径（触发设置保存）。 */
      setFromUser(v) { if (!disabled) set(v ? "priority" : null, true); },
      setDisabled(flag) {
        disabled = !!flag;
        render();
      },
      addEventListener(ev, fn) { if (listeners[ev]) listeners[ev].push(fn); },
    };
  }

  els.fastSel = makeFastControl();

  /* ---------- 模型选择：按钮 + alert 式弹窗（替代原生下拉） ----------
     对外暴露与原生 <select> 相同的接口（value / addEventListener），
     使既有调用点（createConversation、saveConvSettings、applyCtxLimit 等）
     无需任何改动。
     弹窗以表格列出模型明细：模型名（display_name + 注册名）/ 缓存命中 /
     缓存未命中 / 输出 / 缓存写入，点击行即选择并关闭。 */
  function makeModelPicker() {
    const btn = $("#modelSelBtn");
    const nameEl = $("#modelSelName");
    const idEl = $("#modelSelId");
    const dialog = $("#modelDialog");
    const body = $("#modelDialogBody");
    const listeners = { input: [], change: [] };
    let models = [];
    let current = null; // 当前选中模型对象

    const MODEL_GROUP_NAMES = {
      deepseek: "DeepSeek",
      zen: "OpenCode Zen 免费",
    };

    /* 价格格式化：0 元显示「免费」，非 0 保留原值（如 ¥0.02 / ¥1 / ¥0.025） */
    function fmtPrice(v) {
      if (v === undefined || v === null) return "—";
      if (v === 0) return "免费";
      return "¥" + String(v);
    }

    function renderButton() {
      if (!current) {
        nameEl.textContent = "—";
        idEl.textContent = "";
        btn.classList.remove("is-missing");
        return;
      }
      nameEl.textContent = current.display_name || current.id;
      idEl.textContent = current.id;
      btn.title = current.unavailable ? "模型已删除：" + current.id : current.id + " · 点击切换模型";
      btn.classList.toggle("is-missing", !!current.unavailable);
      btn.setAttribute("aria-label", current.unavailable
        ? "当前会话模型已删除，请选择其他模型"
        : "当前模型：" + (current.display_name || current.id) + "，点击打开模型选择");
    }

    function markCurrent() {
      body.querySelectorAll(".model-row").forEach((row) => {
        row.classList.toggle("is-current", !!current && row.dataset.id === current.id);
        row.setAttribute("aria-selected", row.classList.contains("is-current") ? "true" : "false");
      });
      applyReadOnly();
    }

    function emit(ev) { listeners[ev].forEach((fn) => fn()); }

    /* 运行中只读：弹窗可以打开查看，但不允许选择（避免中途切换模型） */
    let readOnly = false;
    const lockNote = $("#modelDialogLock");

    function applyReadOnly() {
      dialog.classList.toggle("is-readonly", readOnly);
      if (lockNote) lockNote.hidden = !readOnly;
      body.querySelectorAll(".model-row").forEach((row) => {
        row.setAttribute("aria-disabled", readOnly && !row.classList.contains("is-current") ? "true" : "false");
      });
    }

    function selectModel(m) {
      if (!m) return;
      if (readOnly) return; // 只读：行点击 / Enter 均不选择
      if (current && current.id === m.id) { close(); return; }
      current = m;
      renderButton();
      markCurrent();
      emit("input");
      emit("change");
      close();
    }

    /* 渲染模型明细表格（数据源：GET /api/models 或降级内置列表） */
    function render(list) {
      models = list || [];
      body.innerHTML = "";
      if (!models.length) {
        current = null;
        renderButton();
        return;
      }

      const table = el("table", "model-table");
      const thead = el("thead");
      const headRow = el("tr");
      ["模型名", "缓存命中", "缓存未命中", "输出", "缓存写入"].forEach((h) => {
        headRow.appendChild(el("th", null, h));
      });
      thead.appendChild(headRow);
      table.appendChild(thead);

      const tbody = el("tbody");
      /* 按供应商（连接源）分组，保持各组首次出现的顺序 */
      const groupKey = (m) => (m.source_id != null ? "s" + m.source_id : "p:" + (m.provider || ""));
      const groups = new Map();
      models.forEach((m) => {
        const key = groupKey(m);
        if (!groups.has(key)) {
          groups.set(key, {
            name: m.source_name || MODEL_GROUP_NAMES[m.provider] || m.provider || "未分组",
            endpoint: m.endpoint || "",
            items: [],
          });
        }
        groups.get(key).items.push(m);
      });
      /* 模型明细行 → <tr>；必须在分组循环内紧随该组标题行插入，
         否则一旦攒成扁平数组再统一 append，所有标题行就会堆到列表顶部。 */
      function modelRow(m) {
        const price = m.price || {};
        const free = !!m.free || (price && Object.values(price).every((v) => v === 0));
        const row = el("tr", "model-row" + (free ? " is-free" : ""));
        row.dataset.id = m.id;
        row.tabIndex = 0;
        row.setAttribute("role", "radio");
        row.setAttribute("aria-checked", "false");

        const nameCell = el("td", "model-cell-name");
        nameCell.appendChild(el("span", "model-name", m.display_name || m.id));
        const regLine = el("span", "model-reg");
        regLine.appendChild(el("span", "model-reg-id", m.id));
        regLine.appendChild(el("span", "model-badge model-badge-prov", m.api_type === "responses" ? "Responses" : "Chat"));
        regLine.appendChild(el(
          "span",
          "model-badge " + (m.supports_vision ? "model-badge-vision" : "model-badge-no-vision"),
          m.supports_vision ? "视觉" : "无视觉",
        ));
        if (free) regLine.appendChild(el("span", "model-badge model-badge-free", "免费"));
        nameCell.appendChild(regLine);
        row.appendChild(nameCell);

        const cell = (v) => el("td", "model-cell-num", fmtPrice(v));
        row.appendChild(cell(price.hit));
        row.appendChild(cell(price.miss));
        row.appendChild(cell(price.out));
        row.appendChild(cell(price.write));
        return row;
      }

      groups.forEach((group) => {
        const head = el("tr", "model-group-row");
        head.setAttribute("role", "presentation");
        const cell = el("td", null, group.name);
        cell.colSpan = 5;
        cell.appendChild(el("small", null, group.items.length + " 个模型" + (group.endpoint ? " · " + group.endpoint : "")));
        head.appendChild(cell);
        tbody.appendChild(head);
        /* 标题行之后立刻接本组模型行，分组归属不落空 */
        group.items.forEach((m) => tbody.appendChild(modelRow(m)));
      });
      table.appendChild(tbody);
      body.appendChild(table);

      /* 当前选中失效（如模型列表刷新后不存在）时回退第一个 */
      if (!current || !models.some((x) => x.id === current.id)) {
        current = models[0];
      }
      renderButton();
      markCurrent();
      applyReadOnly();
    }

    /* 出场过渡时长（CSS transition 0.2s + 余量），供 close 延迟隐藏 DOM */
    const MODEL_FADE_MS = 220;
    let closeTimer = null;

    function open() {
      clearTimeout(closeTimer);
      dialog.hidden = false;
      /* 下一帧再加 .show：display:none → block 后需先让浏览器渲染初始态，入场过渡才生效 */
      requestAnimationFrame(() => dialog.classList.add("show"));
      btn.setAttribute("aria-expanded", "true");
      const row = body.querySelector(".model-row.is-current") || body.querySelector(".model-row");
      if (row) row.focus();
    }

    function close() {
      dialog.classList.remove("show");
      btn.setAttribute("aria-expanded", "false");
      if (prefersReducedMotion) {
        dialog.hidden = true;
        return;
      }
      clearTimeout(closeTimer);
      closeTimer = setTimeout(() => {
        if (!dialog.classList.contains("show")) dialog.hidden = true;
      }, MODEL_FADE_MS);
      btn.focus();
    }

    /* 事件绑定 */
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      if (dialog.hidden) open();
      else close();
    });

    body.addEventListener("click", (e) => {
      const row = e.target.closest(".model-row");
      if (!row) return;
      const m = models.find((x) => x.id === row.dataset.id);
      if (m) selectModel(m);
    });

    body.addEventListener("keydown", (e) => {
      const row = e.target.closest(".model-row");
      if (!row) return;
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        const m = models.find((x) => x.id === row.dataset.id);
        if (m) selectModel(m);
      }
    });

    /* 遮罩 / 关闭按钮 / 取消按钮（均带 data-model-close） */
    dialog.addEventListener("click", (e) => {
      if (e.target.closest("[data-model-close]")) close();
    });

    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && !dialog.hidden) {
        close();
        btn.focus();
      }
    });

    return {
      get value() { return current ? current.id : (models[0] && models[0].id) || ""; },
      set value(v) {
        const m = models.find((x) => x.id === v);
        if (!m) return;
        current = m;
        renderButton();
        markCurrent();
      },
      get current() { return current; },
      get readOnly() { return readOnly; },
      /* 斜杠命令 /model：打开同一个模型明细弹窗（含价格）。 */
      open() { if (dialog.hidden) open(); },
      /* 斜杠命令 /model <名称>：按用户选择切换（只读时拒绝）。 */
      selectById(id) {
        const m = models.find((x) => x.id === id);
        if (!m || readOnly) return false;
        selectModel(m);
        return true;
      },
      setReadOnly(flag) {
        readOnly = !!flag;
        applyReadOnly();
      },
      setMissing(id) {
        current = { id, display_name: "模型已删除", unavailable: true };
        renderButton();
        markCurrent();
      },
      addEventListener(ev, fn) {
        if (listeners[ev]) listeners[ev].push(fn);
      },
      render(list) { render(list); },
    };
  }

  els.modelSel = makeModelPicker();

  /* ---------- Token 组分账本：ctx-block → 屏幕中心 ---------- */
  function makeTokenDetailAlert() {
    const source = els.ctxBlock;
    const dialog = $("#tokenDialog");
    const panel = $("#tokenDialogPanel");
    const closeBtn = $("#tokenDialogClose");
    const body = $("#tokenDialogBody");
    const count = $("#tokenDialogCount");
    const FADE_MS = 380;
    let closeTimer = null;

    const fmtN = (value) => Number(value || 0).toLocaleString("en-US");

    function contextLimitFor(modelId) {
      const model = state.models.find((item) => item.id === modelId);
      return Number((model && model.context) || state.ctxLimit || DEFAULT_CTX_LIMIT);
    }

    function pct(value, limit) {
      if (!limit) return 0;
      return Math.max(0, (Number(value) || 0) / limit * 100);
    }

    function fmtPct(value) {
      if (!value) return "0%";
      if (value < 0.01) return "<0.01%";
      if (value < 1) return value.toFixed(2) + "%";
      if (value < 10) return value.toFixed(1) + "%";
      return Math.round(value) + "%";
    }

    function fmtCost(value) {
      if (value === null || value === undefined || Number.isNaN(Number(value))) return "—";
      const n = Number(value);
      return "¥" + (n >= 1 ? n.toFixed(2) : n.toFixed(4));
    }

    function rows() {
      const history = Array.isArray(state.usage.history) ? state.usage.history : [];
      if (history.length) return history;
      if (!state.usage.tokens && !state.usage.hit && !state.usage.miss && !state.usage.completion) return [];
      // 升级前只保存了最近一轮摘要与全会话累计开销；仅展示可证实的数据，
      // 不把累计费用伪装成本轮费用，也不反推不存在的历史轮次。
      return [{
        index: 1,
        label: "最近一轮（旧记录，仅保留摘要）",
        model: (state.conv && state.conv.model) || els.modelSel.value,
        tokens: state.usage.tokens,
        hit: state.usage.hit,
        miss: state.usage.miss,
        cache_known: state.usage.cacheKnown, cache_unknown_tokens: state.usage.cacheUnknownTokens,
        completion: state.usage.completion,
        write: state.usage.write,
        cost: null,
        legacy: true,
      }];
    }

    function metric(value, percent, note) {
      const cell = el("div", "token-ledger-metric");
      cell.setAttribute("role", "cell");
      cell.appendChild(el("strong", null, value));
      cell.appendChild(el("small", null, percent === null ? note : fmtPct(percent)));
      return cell;
    }

    function render() {
      const items = rows();
      body.textContent = "";
      count.textContent = items.length + " 个模型轮次";
      if (!items.length) {
        const empty = el("div", "token-ledger-empty");
        empty.appendChild(el("span", "token-ledger-empty-mark", "∅"));
        empty.appendChild(el("strong", null, "还没有 Token 记录"));
        empty.appendChild(el("p", null, "发送一条消息后，这里会按模型轮次记录 hit、miss、out、write 与本轮开销。"));
        body.appendChild(empty);
        return;
      }

      const table = el("div", "token-ledger");
      table.setAttribute("role", "table");
      table.setAttribute("aria-label", "本会话逐轮 Token 组分");
      const head = el("div", "token-ledger-grid token-ledger-columns");
      head.setAttribute("role", "row");
      ["回复摘要", "Hit", "Miss", "Out", "Write", "开销"].forEach((label) => {
        const column = el("span", null, label);
        column.setAttribute("role", "columnheader");
        head.appendChild(column);
      });
      table.appendChild(head);

      items.forEach((item, position) => {
        const limit = Number(item.context_limit) || contextLimitFor(item.model);
        const accounted = [item.hit, item.miss, item.cache_unknown_tokens, item.completion]
          .reduce((sum, value) => sum + Math.max(0, Number(value) || 0), 0);
        // 文本百分比只比较实际 token 组分，不把 Free（上下文余量）计入分母。
        const hitPct = pct(item.hit, accounted);
        const missPct = pct(item.miss, accounted);
        const outPct = pct(item.completion, accounted);
        // 背景切片仍按上下文上限计算，保留原有 Free 余量与柱宽逻辑。
        const hitBarPct = pct(item.hit, limit);
        const missBarPct = pct(item.cache_known === false ? item.cache_unknown_tokens : item.miss, limit);
        const outBarPct = pct(item.completion, limit);
        // 上游没给 usage 的那一次请求 token 不可知：只如实标「未知」，
        // 绝不把未知当成 0（那等于宣称这次请求没烧 token）。
        const known = item.tokens_known !== false && item.unknown !== true;
        const cacheKnown = known && item.cache_known !== false;
        const fmtCache = (value) => cacheKnown ? fmtN(value) : "未知";
        const inputNote = known && !cacheKnown ? ` · 输入 ${fmtN(item.cache_unknown_tokens)}，缓存未知` : "";
        const fmtTok = (value) => (known ? fmtN(value) : "未知");
        const row = el("div", "token-ledger-grid token-ledger-row" + (item.legacy ? " is-legacy" : ""));
        row.setAttribute("role", "row");
        row.setAttribute(
          "aria-label",
          `第 ${item.index || position + 1} 轮${inputNote}，Hit ${fmtCache(item.hit)}，Miss ${fmtCache(item.miss)}，` +
          `Out ${fmtTok(item.completion)}，Write ${fmtTok(item.write)}，开销 ${fmtCost(item.cost)}`
        );

        const bars = el("div", "token-ledger-bars");
        bars.setAttribute("aria-hidden", "true");
        [["hit", hitBarPct], [cacheKnown ? "miss" : "unclassified", missBarPct], ["out", outBarPct]].forEach(([kind, width]) => {
          const bar = el("span", "is-" + kind);
          bar.style.width = width + "%";
          bars.appendChild(bar);
        });
        row.appendChild(bars);

        const copy = el("div", "token-ledger-copy");
        copy.setAttribute("role", "cell");
        copy.appendChild(el("strong", null, item.label || `模型调用第 ${item.index || position + 1} 轮`));
        copy.appendChild(el(
          "small",
          null,
          `#${item.index || position + 1} · ${item.model || "未知模型"} · ${formatTokens(limit)} context` + inputNote
          + (known ? "" : " · 用量未知" + (item.unknown_reason ? "（" + item.unknown_reason + "）" : ""))
        ));
        row.appendChild(copy);
        row.appendChild(metric(fmtCache(item.hit), cacheKnown ? hitPct : null, "—"));
        row.appendChild(metric(fmtCache(item.miss), cacheKnown ? missPct : null, "—"));
        row.appendChild(metric(fmtTok(item.completion), known ? outPct : null, "—"));
        row.appendChild(metric(fmtTok(item.write), null, known ? "-" : "—"));
        row.appendChild(metric(fmtCost(item.cost), null, item.legacy ? "历史累计不可拆分" :
          (known && !cacheKnown && item.cost != null ? "按未命中估算" : "本轮")));
        table.appendChild(row);
      });
      body.appendChild(table);
    }

    function setOrigin() {
      if (!source || !source.isConnected) return;
      const rect = source.getBoundingClientRect();
      const x = rect.left + rect.width / 2 - window.innerWidth / 2;
      const y = rect.top + rect.height / 2 - window.innerHeight / 2;
      dialog.style.setProperty("--token-origin-x", x.toFixed(1) + "px");
      dialog.style.setProperty("--token-origin-y", y.toFixed(1) + "px");
    }

    function focusables() {
      return Array.from(panel.querySelectorAll(
        "button:not([disabled]), [href], input:not([disabled]), [tabindex]:not([tabindex='-1'])"
      )).filter((node) => !node.hidden);
    }

    function open() {
      clearTimeout(closeTimer);
      render();
      setOrigin();
      dialog.hidden = false;
      source.setAttribute("aria-expanded", "true");
      requestAnimationFrame(() => {
        dialog.classList.add("show");
        body.scrollTop = body.scrollHeight;
      });
      closeBtn.focus({ preventScroll: true });
      announce("已打开本会话 Token 组分明细");
    }

    function close() {
      if (dialog.hidden) return;
      setOrigin();
      dialog.classList.remove("show");
      source.setAttribute("aria-expanded", "false");
      const finish = () => {
        if (!dialog.classList.contains("show")) dialog.hidden = true;
        if (source.isConnected) source.focus({ preventScroll: true });
      };
      clearTimeout(closeTimer);
      if (prefersReducedMotion) finish();
      else closeTimer = setTimeout(finish, FADE_MS);
    }

    source.addEventListener("click", open);
    source.addEventListener("keydown", (event) => {
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        open();
      }
    });
    dialog.addEventListener("click", (event) => {
      if (event.target.closest("[data-token-close]")) close();
    });
    document.addEventListener("keydown", (event) => {
      if (dialog.hidden) return;
      if (event.key === "Escape") {
        event.preventDefault();
        close();
        return;
      }
      if (event.key !== "Tab") return;
      const items = focusables();
      if (!items.length) return;
      const first = items[0];
      const last = items[items.length - 1];
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    });
    window.addEventListener("resize", () => {
      if (!dialog.hidden) setOrigin();
    });

    return { open, close, render };
  }

  const tokenDetailAlert = makeTokenDetailAlert();

  /* ---------- 工具调用详情：胶囊 → 屏幕中心的光迹 Alert ---------- */
  function makeToolDetailAlert() {
    const dialog = $("#toolDetailDialog");
    const panel = $("#toolDetailPanel");
    const closeBtn = $("#toolDetailClose");
    const title = $("#toolDetailTitle");
    const meta = $("#toolDetailMeta");
    const status = $("#toolDetailStatus");
    const params = $("#toolDetailParams");
    const summary = $("#toolDetailSummary");
    const rawJson = $("#toolDetailJson");
    const rawSize = $("#toolDetailJsonSize");
    const resultTitle = $("#toolDetailJsonTitle");
    const viewToggle = $("#toolDetailViewToggle");
    const toolOutput = WB.toolOutput;
    dialog.setAttribute("aria-describedby", "toolDetailStatus toolDetailSummary");
    status.setAttribute("aria-live", "polite");
    const details = new WeakMap();
    const FADE_MS = 380;
    let source = null;
    let closeTimer = null;

    function displayValue(value) {
      if (typeof value === "string") return value;
      if (value === undefined) return "undefined";
      try { return JSON.stringify(value, null, 2); }
      catch (_) { return String(value); }
    }

    function argumentEntries(raw) {
      const text = String(raw || "").trim();
      if (!text) return [];
      try {
        const parsed = JSON.parse(text);
        if (parsed && typeof parsed === "object") return Object.entries(parsed);
        return [["value", parsed]];
      } catch (_) {
        return [["原始参数", text]];
      }
    }

    function prettyRaw(raw, waiting = true) {
      if (raw === null || raw === undefined) return waiting ? "等待工具返回结果…" : "未收到工具原始结果。";
      const text = String(raw);
      try { return JSON.stringify(JSON.parse(text), null, 2); }
      catch (_) { return text || "（空结果）"; }
    }

    function rawByteSize(raw) {
      if (raw === null || raw === undefined) return "—";
      const bytes = new TextEncoder().encode(String(raw)).length;
      if (bytes < 1024) return bytes + " B";
      if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(bytes < 10 * 1024 ? 1 : 0) + " KB";
      return (bytes / (1024 * 1024)).toFixed(bytes < 10 * 1024 * 1024 ? 1 : 0) + " MB";
    }

    function render(detail) {
      title.textContent = detail.displayName || detail.name || "工具调用";
      meta.textContent = [detail.name, detail.id].filter(Boolean).join(" · ");

      const stateName = source.dataset.prismVerdict;
      const stateChanged = status.dataset.state !== stateName;
      status.dataset.state = stateName;
      if (stateChanged) status.textContent = stateName === "fail" ? "执行失败" : stateName === "success" ? "执行完成"
        : stateName === "unknown" ? "执行结果未知" : "执行中";
      if (stateChanged && !dialog.hidden && !prefersReducedMotion) {
        status.classList.remove("is-updating");
        void status.offsetWidth;
        status.classList.add("is-updating");
      }

      params.textContent = "";
      const entries = argumentEntries(detail.argumentsRaw);
      if (!entries.length) {
        params.appendChild(el("div", "tool-detail-empty", "暂无输入参数"));
      } else {
        entries.forEach(([key, value]) => {
          const row = el("div", "tool-detail-param");
          row.appendChild(el("dt", null, key));
          row.appendChild(el("dd", null, displayValue(value)));
          params.appendChild(row);
        });
      }

      summary.textContent = detail.summaries.length
        ? detail.summaries.join("\n")
        : (stateName === "pending" ? "等待工具返回结果…"
          : stateName === "success"
            ? "工具已执行，未提供结果简述。" : "未提供结果简述。");
      // Only successful grep gets a source projection; rawResult stays untouched.
      const sourceText = stateName === "success" && toolOutput
        ? toolOutput.sourceView(detail.name, detail.rawResult) : null;
      const hasSource = sourceText !== null;
      const showSource = hasSource && !detail.rawView;
      resultTitle.textContent = showSource ? "结果源码" : "结果原始 JSON";
      viewToggle.hidden = !hasSource;
      viewToggle.textContent = showSource ? "原始 JSON" : "源码";
      viewToggle.setAttribute("aria-pressed", String(hasSource && detail.rawView));
      viewToggle.setAttribute("aria-label", showSource ? "切换为原始 JSON" : "切换为源码");
      // The grep raw view is verbatim; read_file business text is never JSON-parsed.
      rawJson.textContent = detail.historyDetail
        ? (detail.historyError || "正在加载完整工具结果…")
        : (showSource ? sourceText
          : ((hasSource || detail.name === "read_file") && detail.rawResult != null
            ? String(detail.rawResult)
            : prettyRaw(detail.rawResult, stateName === "pending")));
      rawSize.textContent = "原始结果：" + rawByteSize(detail.rawResult);
      rawSize.setAttribute("aria-label", "原始结果字节数：" + rawByteSize(detail.rawResult));
    }

    function setOrigin(chip) {
      if (!chip || !chip.isConnected) return;
      const rect = chip.getBoundingClientRect();
      const x = rect.left + rect.width / 2 - window.innerWidth / 2;
      const y = rect.top + rect.height / 2 - window.innerHeight / 2;
      dialog.style.setProperty("--tool-origin-x", x.toFixed(1) + "px");
      dialog.style.setProperty("--tool-origin-y", y.toFixed(1) + "px");
    }

    function focusables() {
      return Array.from(panel.querySelectorAll(
        "button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), " +
        "textarea:not([disabled]), [tabindex]:not([tabindex='-1'])"
      )).filter((node) => !node.hidden);
    }

    function open(chip) {
      const detail = details.get(chip);
      if (!detail) return;
      clearTimeout(closeTimer);
      if (source && source !== chip) source.setAttribute("aria-expanded", "false");
      source = chip;
      render(detail);
      setOrigin(chip);
      dialog.hidden = false;
      chip.setAttribute("aria-expanded", "true");
      requestAnimationFrame(() => dialog.classList.add("show"));
      closeBtn.focus({ preventScroll: true });
      announce("已打开" + (detail.displayName || detail.name || "工具") + "调用详情");
      if (detail.historyDetail) void loadDeferredResult(chip, detail);
    }

    function close() {
      if (dialog.hidden) return;
      const returnTarget = source;
      source = null;
      setOrigin(returnTarget);
      dialog.classList.remove("show");
      if (returnTarget) returnTarget.setAttribute("aria-expanded", "false");
      const finish = () => {
        if (!dialog.classList.contains("show")) dialog.hidden = true;
        if (returnTarget && returnTarget.isConnected) returnTarget.focus({ preventScroll: true });
      };
      clearTimeout(closeTimer);
      if (prefersReducedMotion) finish();
      else closeTimer = setTimeout(finish, FADE_MS);
    }

    viewToggle.addEventListener("click", () => {
      const detail = source && details.get(source);
      if (!detail || viewToggle.hidden) return;
      detail.rawView = !detail.rawView;
      render(detail);
    });

    dialog.addEventListener("click", (event) => {
      if (event.target.closest("[data-tool-detail-close]")) close();
    });

    document.addEventListener("keydown", (event) => {
      if (dialog.hidden) return;
      if (event.key === "Escape") {
        event.preventDefault();
        close();
        return;
      }
      if (event.key !== "Tab") return;
      const items = focusables();
      if (!items.length) return;
      const first = items[0];
      const last = items[items.length - 1];
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    });

    window.addEventListener("resize", () => {
      if (!dialog.hidden) setOrigin(source);
    });

    function register(chip, seed) {
      const detail = {
        id: seed.id || "",
        name: seed.name || "tool",
        displayName: seed.displayName || seed.name || "工具调用",
        argumentsRaw: seed.argumentsRaw || "",
        summaries: Array.isArray(seed.summaries) ? seed.summaries.slice() : [],
        rawResult: seed.rawResult ?? null,
        rawView: false, // Per-call WeakMap state survives result updates/hydration.
      };
      details.set(chip, detail);
      chip.type = "button";
      chip.setAttribute("aria-haspopup", "dialog");
      chip.setAttribute("aria-controls", "toolDetailDialog");
      chip.setAttribute("aria-expanded", "false");
      chip.setAttribute("aria-label", "查看" + detail.displayName + "调用详情");
      chip.addEventListener("click", () => open(chip));
      return detail;
    }

    function appendInput(chip, chunk, replace = false) {
      const detail = details.get(chip);
      if (!detail) return;
      detail.argumentsRaw = replace ? (chunk || "") : detail.argumentsRaw + (chunk || "");
      if (source === chip && !dialog.hidden) render(detail);
    }

    function addResult(chip, result) {
      const detail = details.get(chip);
      if (!detail) return;
      updatePrismToolVerdict(chip, result.ok, result.rawResult, result.missing);
      const text = result.content || (chip.dataset.prismVerdict === "success" ? "已执行" : "未提供结果简述");
      detail.summaries.push(String(text));
      if (Object.prototype.hasOwnProperty.call(result, "rawResult")) {
        detail.rawResult = result.rawResult;
        if (detail.rawResult != null) detail.historyDetail = null;
      }
      if (source === chip && !dialog.hidden) render(detail);
      return text;
    }

    function setRawResult(chip, value) {
      const detail = details.get(chip);
      if (!detail) return;
      detail.rawResult = value;
      if (value != null) detail.historyDetail = null;
      updatePrismToolVerdict(chip, undefined, value);
      if (source === chip && !dialog.hidden) render(detail);
    }

    function setDeferredResult(chip, ref) {
      const detail = details.get(chip);
      // 同步只为缺少原始输出的卡片补定位，不覆盖实时流或先前已展开的结果。
      if (!detail || detail.rawResult != null || sameHistoryDetail(detail.historyDetail, ref)) return;
      detail.historyDetail = ref;
      detail.historyError = "";
      if (source === chip && !dialog.hidden) void loadDeferredResult(chip, detail);
    }

    async function loadDeferredResult(chip, detail) {
      const ref = detail.historyDetail;
      if (!ref || detail.historyLoading === ref) return;
      detail.historyLoading = ref;
      detail.historyError = "";
      if (source === chip && !dialog.hidden) render(detail);
      const isTarget = () => chip.isConnected && detail.historyDetail === ref;
      const requested = historyDetailIsCurrent(ref);
      try {
        const message = await fetchHistoryDetail(ref);
        if (!isTarget() || !historyDetailIsCurrent(ref)) return;
        const result = ref.nestedCallId ? historyNestedToolResult(message, ref) : message;
        if (Array.isArray(result.tool_results) && result.tool_results.length) {
          const summaries = result.tool_results.map((item) => item?.content).filter((item) => typeof item === "string" && item);
          if (summaries.length) detail.summaries = summaries;
        }
        detail.historyDetail = null;
        setRawResult(chip, result.content);
        mountAppBlock(chip, result.content);
      } catch (error) {
        if (!isTarget() || (requested && !historyDetailIsCurrent(ref))) return;
        detail.historyError = historyDetailErrorText(error, "关闭并重新打开详情重试");
        if (source === chip && !dialog.hidden) render(detail);
      } finally {
        if (detail.historyLoading === ref) detail.historyLoading = null;
      }
    }
    function getArguments(chip) {
      const detail = details.get(chip);
      return detail ? detail.argumentsRaw : "";
    }

    return { register, appendInput, addResult, setRawResult, setDeferredResult, getArguments, close };
  }

  const toolDetailAlert = makeToolDetailAlert();

  // 与 tool_result_text.py 的结构化工具保持一致；文本工具及未知工具的正文不解析。
  const STRUCTURED_RESULT_TOOLS = new Set([
    "testest", "list_dir", "glob", "grep", "file_info", "write_file", "edit_file",
    "create_dir", "copy_file", "move_file", "delete_file", "shell_exec", "shell_get_output",
    "shell_kill", "shell_send_input", "http_request", "convert_to_markdown", "generate_image",
    "simple_question", "fold_context", "visualize", "browser_open", "browser_inspect",
    "browser_action", "browser_screenshot", "browser_close", "read_memory", "list_memories",
    "search_memories", "create_memory", "append_memory", "minecraft_get_block",
    "minecraft_set_block", "minecraft_delete_block", "minecraft_fill", "minecraft_copy",
    "minecraft_move", "minecraft_circle", "minecraft_draw",
  ]);

  function prismToolResultState(name, ok, rawResult) {
    if (ok === false) return "fail";
    if (STRUCTURED_RESULT_TOOLS.has(name) && typeof rawResult === "string") {
      let data;
      try { data = JSON.parse(rawResult); } catch (_) {
        // 落盘失败时结果可能是截断文本；与 compaction 的首键判定一致。
        const head = /^\s*\{\s*"ok"\s*:\s*(true|false)\b/.exec(rawResult.slice(0, 200));
        if (head && head[1] === "false") return "fail";
        if (head) {
          const exit = /"exit_code"\s*:\s*(-?\d+)/.exec(rawResult.slice(-200));
          if (exit && Number(exit[1]) !== 0) return "fail";
        }
      }
      if (data && typeof data === "object" && !Array.isArray(data)) {
        if (data.ok === false || data.error) return "fail";
        if (data.ok === true) {
          return Number.isInteger(data.exit_code) && data.exit_code !== 0 ? "fail" : "success";
        }
      }
    }
    return ok === true ? "success" : "unknown";
  }

  function updatePrismResultRow(chip, row, rawResult) {
    const ok = row.dataset.prismResultOk === "true" ? true
      : row.dataset.prismResultOk === "false" ? false : undefined;
    let verdict = row.dataset.prismResultMissing === "true" ? "unknown"
      : prismToolResultState(chip.dataset.toolName, ok, rawResult);
    if (row.dataset.prismResultVerdict === "fail") verdict = "fail";
    else if (verdict === "unknown" && row.dataset.prismResultVerdict === "success") verdict = "success";
    row.dataset.prismResultVerdict = verdict;
    if (verdict === "fail") row.classList.add("fail");
    else row.classList.remove("fail");
    const mark = row.querySelector(".tool-result-mark");
    if (mark) mark.textContent = verdict === "fail" ? "✕" : verdict === "success" ? "✓" : "";
  }

  function updatePrismToolVerdict(chip, ok, rawResult, missing = false) {
    const next = missing ? "unknown" : prismToolResultState(chip.dataset.toolName, ok, rawResult);
    const previous = chip.dataset.prismVerdict;
    const verdict = previous === "fail" || next === "fail" ? "fail"
      : (previous === "success" || next === "success" ? "success" : "unknown");
    chip.dataset.prismVerdict = verdict;
    chip.querySelector(".prism-tool-verdict").dataset.label = verdict === "success" ? "CRITICAL PERFECT"
      : (verdict === "fail" ? "MISS" : "");
    const spoken = verdict === "success" ? "执行成功" : (verdict === "fail" ? "执行失败" : "执行结果未知");
    chip.setAttribute("aria-label", chip.dataset.prismDetailLabel + "，" + spoken);
    if (verdict === "fail") chip.dataset.detailError = "true";
    else delete chip.dataset.detailError;
    if (rawResult !== undefined) {
      chip.querySelectorAll(".tool-result").forEach((row) => updatePrismResultRow(chip, row, rawResult));
    }
  }

  function makeToolChip(seed) {
    const chip = el("button", "tool-chip" + (seed.live ? " is-live" : ""));
    chip.dataset.key = seed.key || "";
    chip.dataset.callId = seed.id || "";
    chip.dataset.toolName = seed.name || "tool";
    chip.dataset.resolved = seed.resolved ? "true" : "false";
    const name = el("span", "tool-name", "→ " + seed.displayName);
    const verdict = el("span", "prism-tool-verdict");
    verdict.setAttribute("aria-hidden", "true");
    name.appendChild(verdict);
    chip.dataset.prismVerdict = "pending";
    chip.appendChild(name);
    toolDetailAlert.register(chip, seed);
    chip.dataset.prismDetailLabel = chip.getAttribute("aria-label");
    if (seed.resolved) updatePrismToolVerdict(chip, seed.ok, seed.rawResult);
    return chip;
  }

  function appendToolResult(chip, content, ok, rawResult, extraClass, missing = false) {
    if (!chip) return;
    chip.dataset.resolved = "true";
    const noResult = missing || extraClass === "fallback";
    const payload = { content, ok, missing: noResult };
    if (rawResult !== undefined) payload.rawResult = rawResult;
    const text = toolDetailAlert.addResult(chip, payload);
    const live = chip.classList.contains("is-live");
    const cls = "tool-result" + (extraClass ? " " + extraClass : "")
      + (live ? " is-entering" : "");
    const res = el("span", cls);
    if (!extraClass) res.appendChild(el("span", "tool-result-mark"));
    res.dataset.prismResultOk = typeof ok === "boolean" ? String(ok) : "";
    res.dataset.prismResultMissing = String(noResult);
    updatePrismResultRow(chip, res, rawResult);
    res.appendChild(el("span", "tool-result-text", text));
    chip.appendChild(res);
    if (live) {
      chip.classList.remove("is-status-updated");
      void chip.offsetWidth;
      chip.classList.add("is-status-updated");
    }
  }

  const APP_BLOCK_RESIZE_MESSAGE = "nyaliv3:app-block-resize";
  // Only resolved visual themes cross the sandbox boundary; "system" is a host preference.
  const APP_BLOCK_THEMES = Object.freeze(["classic", "dark", "neo", "prism"]);
  const APP_BLOCK_MIN_HEIGHT = 1;
  const APP_BLOCK_MAX_HEIGHT = 12000;
  const APP_BLOCK_ID_PATTERN = /^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$/;
  const appBlockRegistry = new Map();
  const appBlockFrameSources = new Map();
  let legacyAppBlockIndex = 0;

  function parseJsonObject(raw) {
    if (raw && typeof raw === "object" && !Array.isArray(raw)) return raw;
    try {
      const parsed = JSON.parse(String(raw || ""));
      return parsed && typeof parsed === "object" && !Array.isArray(parsed) ? parsed : null;
    } catch (_) {
      return null;
    }
  }

  /* Sandbox 内置的是项目实际需要的 Tailwind-compatible utility 子集，不加载 CDN。
     复杂视觉仍由每个 fragment 在唯一 root 下提供作用域化 style。 */
  function appBlockDocument(content, appBlockId) {
    const csp = [
      "default-src 'none'",
      "script-src 'unsafe-inline'",
      "style-src 'unsafe-inline'",
      "img-src data: blob:",
      "font-src data:",
      "connect-src 'none'",
      "media-src 'none'",
      "object-src 'none'",
      "frame-src 'none'",
      "worker-src 'none'",
      "base-uri 'none'",
      "form-action 'none'",
      "navigate-to 'none'",
    ].join("; ");
    const safeId = JSON.stringify(String(appBlockId)).replace(/</g, "\\u003c");
    const theme = appBlockTheme();
    return `<!doctype html>
<html lang="zh-CN" data-theme="${theme}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="${csp}">
<style>
  :root {
    color-scheme: light;
    --viz-text: #5d4e37;
    --viz-muted: #9b8b7a;
    --viz-border: #f0e6d6;
    --viz-card: #fffdf9;
    --viz-panel: #fef8f1;
    --viz-accent: #3d8a7a;
    --viz-accent-bg: #e8f5f0;
    --viz-bg: transparent;
    --viz-surface: var(--viz-card);
    --viz-accent-soft: var(--viz-accent-bg);
    --viz-warm: #ffd699;
    --viz-danger: #d96a63;
    --viz-radius-sm: 0.75rem;
    --viz-radius-md: 1rem;
    --viz-shadow: 0 4px 20px rgba(93, 78, 55, 0.06);
    --viz-font-body: "LXGW ZhenKai", "Noto Sans SC", "PingFang SC", "Microsoft YaHei", system-ui, sans-serif;
    --viz-font-mono: "JetBrains Mono", "Cascadia Code", Consolas, monospace;
  }
  :root[data-theme="dark"] {
    color-scheme: dark;
    --viz-text: #f0e8dc;
    --viz-muted: #c2b8aa;
    --viz-border: #514d46;
    --viz-card: #302e2a;
    --viz-panel: #393631;
    --viz-accent: #a8dec8;
    --viz-accent-bg: #30463e;
    --viz-warm: #e2c58d;
    --viz-danger: #f0a69e;
    --viz-shadow: 0 4px 20px rgba(0, 0, 0, 0.24);
  }
  :root[data-theme="neo"] {
    color-scheme: light;
    --viz-text: #4a4050;
    --viz-muted: #675a6d;
    --viz-border: #dcd0e3;
    --viz-card: #fffcff;
    --viz-panel: #f1e5f9;
    --viz-accent: #804451;
    --viz-accent-bg: #fae0dc;
    --viz-warm: #ffe5ba;
    --viz-danger: #962f43;
    --viz-shadow: 0 4px 16px rgba(73, 48, 89, .12);
  }
  :root[data-theme="prism"] {
    color-scheme: light;
    --viz-text: #16205c;
    --viz-muted: #1b2e7a;
    --viz-border: #bccff0;
    --viz-card: #fff;
    --viz-panel: #f7f9fe;
    --viz-accent: #2856a8;
    --viz-accent-bg: #ddf7ff;
    --viz-warm: #ffc91e;
    --viz-danger: #a13242;
    --viz-shadow: 0 4px 16px rgba(27, 46, 122, .12);
  }
  html, body {
    min-width: 0;
    margin: 0;
    overflow: hidden;
    background: transparent;
  }
  body {
    overflow-wrap: anywhere;
    color: var(--viz-text);
    font-family: var(--viz-font-body);
    line-height: 1.5;
  }
  *, *::before, *::after { box-sizing: border-box; }
  button, input, select, textarea { color: inherit; font: inherit; accent-color: var(--viz-accent); }
  button, select { touch-action: manipulation; }
  :focus-visible { outline: 2px solid var(--viz-accent); outline-offset: 3px; }
  svg { display: block; max-width: 100%; }
  img { display: block; max-width: 100%; height: auto; }
  #app-block-main { width: 100%; min-width: 0; overflow: hidden; }

  /* Tailwind-compatible layout / spacing / type utilities used by App Blocks. */
  .block { display: block; }
  .inline-block { display: inline-block; }
  .flex { display: flex; }
  .inline-flex { display: inline-flex; }
  .grid { display: grid; }
  .hidden { display: none; }
  .relative { position: relative; }
  .absolute { position: absolute; }
  .w-full { width: 100%; }
  .h-full { height: 100%; }
  .max-w-full { max-width: 100%; }
  .min-w-0 { min-width: 0; }
  .min-h-11 { min-height: 2.75rem; }
  .flex-1 { flex: 1 1 0%; }
  .flex-none { flex: none; }
  .shrink-0 { flex-shrink: 0; }
  .flex-row { flex-direction: row; }
  .flex-col { flex-direction: column; }
  .flex-wrap { flex-wrap: wrap; }
  .items-start { align-items: flex-start; }
  .items-center { align-items: center; }
  .items-end { align-items: flex-end; }
  .justify-start { justify-content: flex-start; }
  .justify-center { justify-content: center; }
  .justify-end { justify-content: flex-end; }
  .justify-between { justify-content: space-between; }
  .overflow-hidden { overflow: hidden; }
  .overflow-auto { overflow: auto; }
  .overflow-x-auto { overflow-x: auto; }
  .grid-cols-1 { grid-template-columns: repeat(1, minmax(0, 1fr)); }
  .grid-cols-2 { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .grid-cols-3 { grid-template-columns: repeat(3, minmax(0, 1fr)); }
  .col-span-full { grid-column: 1 / -1; }
  .gap-1 { gap: 0.25rem; }
  .gap-2 { gap: 0.5rem; }
  .gap-3 { gap: 0.75rem; }
  .gap-4 { gap: 1rem; }
  .gap-5 { gap: 1.25rem; }
  .gap-6 { gap: 1.5rem; }
  .space-y-1 > :not([hidden]) ~ :not([hidden]) { margin-top: 0.25rem; }
  .space-y-2 > :not([hidden]) ~ :not([hidden]) { margin-top: 0.5rem; }
  .space-y-3 > :not([hidden]) ~ :not([hidden]) { margin-top: 0.75rem; }
  .space-y-4 > :not([hidden]) ~ :not([hidden]) { margin-top: 1rem; }
  .space-y-5 > :not([hidden]) ~ :not([hidden]) { margin-top: 1.25rem; }
  .space-y-6 > :not([hidden]) ~ :not([hidden]) { margin-top: 1.5rem; }
  .p-2 { padding: 0.5rem; }
  .p-3 { padding: 0.75rem; }
  .p-4 { padding: 1rem; }
  .p-5 { padding: 1.25rem; }
  .p-6 { padding: 1.5rem; }
  .px-2 { padding-inline: 0.5rem; }
  .px-3 { padding-inline: 0.75rem; }
  .px-4 { padding-inline: 1rem; }
  .px-5 { padding-inline: 1.25rem; }
  .px-6 { padding-inline: 1.5rem; }
  .py-1 { padding-block: 0.25rem; }
  .py-2 { padding-block: 0.5rem; }
  .py-3 { padding-block: 0.75rem; }
  .py-4 { padding-block: 1rem; }
  .m-0 { margin: 0; }
  .mt-1 { margin-top: 0.25rem; }
  .mt-2 { margin-top: 0.5rem; }
  .mt-3 { margin-top: 0.75rem; }
  .mt-4 { margin-top: 1rem; }
  .mb-1 { margin-bottom: 0.25rem; }
  .mb-2 { margin-bottom: 0.5rem; }
  .mb-3 { margin-bottom: 0.75rem; }
  .mb-4 { margin-bottom: 1rem; }
  .rounded { border-radius: 0.25rem; }
  .rounded-lg { border-radius: 0.5rem; }
  .rounded-xl { border-radius: 0.75rem; }
  .rounded-2xl { border-radius: 1rem; }
  .rounded-full { border-radius: 9999px; }
  .border { border: 1px solid var(--viz-border); }
  .border-0 { border: 0; }
  .border-t { border-top: 1px solid var(--viz-border); }
  .border-b { border-bottom: 1px solid var(--viz-border); }
  .shadow-sm { box-shadow: var(--viz-shadow); }
  .text-left { text-align: left; }
  .text-center { text-align: center; }
  .text-right { text-align: right; }
  .text-xs { font-size: 0.75rem; line-height: 1rem; }
  .text-sm { font-size: 0.875rem; line-height: 1.25rem; }
  .text-base { font-size: 1rem; line-height: 1.5rem; }
  .text-lg { font-size: 1.125rem; line-height: 1.75rem; }
  .text-xl { font-size: 1.25rem; line-height: 1.75rem; }
  .text-2xl { font-size: 1.5rem; line-height: 2rem; }
  .text-3xl { font-size: 1.875rem; line-height: 2.25rem; }
  .font-normal { font-weight: 400; }
  .font-medium { font-weight: 500; }
  .font-semibold { font-weight: 600; }
  .font-bold { font-weight: 700; }
  .leading-tight { line-height: 1.25; }
  .leading-relaxed { line-height: 1.625; }
  .whitespace-nowrap { white-space: nowrap; }
  .break-words { overflow-wrap: break-word; }
  .cursor-pointer { cursor: pointer; }
  .select-none { user-select: none; }
  .bg-viz-card, [class~="bg-[var(--viz-card)]"] { background: var(--viz-card); }
  .bg-viz-panel, [class~="bg-[var(--viz-panel)]"] { background: var(--viz-panel); }
  .bg-viz-accent, [class~="bg-[var(--viz-accent-bg)]"] { background: var(--viz-accent-bg); }
  .text-viz, [class~="text-[var(--viz-text)]"] { color: var(--viz-text); }
  .text-viz-muted, [class~="text-[var(--viz-muted)]"] { color: var(--viz-muted); }
  .text-viz-accent, [class~="text-[var(--viz-accent)]"] { color: var(--viz-accent); }
  .border-viz, [class~="border-[var(--viz-border)]"] { border-color: var(--viz-border); }

  @media (min-width: 640px) {
    .sm\\:grid-cols-2 { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    .sm\\:grid-cols-3 { grid-template-columns: repeat(3, minmax(0, 1fr)); }
    .sm\\:flex-row { flex-direction: row; }
  }
  @media (min-width: 768px) {
    .md\\:grid-cols-2 { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    .md\\:grid-cols-3 { grid-template-columns: repeat(3, minmax(0, 1fr)); }
    .md\\:flex-row { flex-direction: row; }
  }
  @media (max-width: 640px) {
    input, textarea, select { font-size: 1rem; }
  }
  @media (prefers-reduced-motion: reduce) {
    *, *::before, *::after {
      scroll-behavior: auto !important;
      animation-duration: 0.01ms !important;
      animation-iteration-count: 1 !important;
      transition-duration: 0.01ms !important;
    }
  }
</style>
</head>
<body>
<main id="app-block-main">${content}</main>
<script data-app-block-host-bridge>
(() => {
  const appBlockId = ${safeId};
  const main = document.getElementById('app-block-main');
  if (!main) return;
  window.addEventListener('message', (event) => {
    const data = event.data;
    if (event.source !== parent || !data || data.type !== 'nyaliv3:app-block-theme' ||
        !${JSON.stringify(APP_BLOCK_THEMES)}.includes(data.theme)) return;
    document.documentElement.dataset.theme = data.theme;
  });
  const reportSize = () => {
    const height = Math.max(
      main.scrollHeight,
      document.body ? document.body.scrollHeight : 0,
      document.documentElement ? document.documentElement.scrollHeight : 0
    );
    parent.postMessage({
      type: '${APP_BLOCK_RESIZE_MESSAGE}',
      app_block_id: appBlockId,
      height: Math.ceil(height)
    }, '*');
  };
  main.addEventListener('click', (event) => {
    const anchor = event.target && event.target.closest ? event.target.closest('a[href]') : null;
    const href = anchor ? (anchor.getAttribute('href') || '') : '';
    if (anchor && href && !href.startsWith('#')) event.preventDefault();
  });
  if (typeof ResizeObserver === 'function') {
    const observer = new ResizeObserver(reportSize);
    observer.observe(main);
  }
  window.addEventListener('load', reportSize, { once: true });
  requestAnimationFrame(reportSize);
  setTimeout(reportSize, 80);
})();
</script>
</body>
</html>`;
  }

  function appBlockTheme() {
    const theme = window.NyaliPersonalization?.theme();
    return APP_BLOCK_THEMES.includes(theme) ? theme : "classic";
  }

  function sendAppBlockTheme(frame, theme) {
    // The iframe has an opaque sandbox origin. This message carries only a theme enum.
    frame.contentWindow?.postMessage({ type: "nyaliv3:app-block-theme", theme }, "*");
  }

  let lastAppBlockTheme = appBlockTheme();
  window.addEventListener("nyali:personalization", () => {
    const theme = appBlockTheme();
    if (theme === lastAppBlockTheme) return;
    lastAppBlockTheme = theme;
    for (const { frame } of appBlockRegistry.values()) sendAppBlockTheme(frame, theme);
  });

  function removeAppBlockFrameSource(record) {
    for (const [source, candidate] of appBlockFrameSources.entries()) {
      if (candidate === record) appBlockFrameSources.delete(source);
    }
  }

  function resetAppBlocks() {
    if (window.NyaGenUI) window.NyaGenUI.reset();
    for (const record of appBlockRegistry.values()) removeAppBlockFrameSource(record);
    appBlockRegistry.clear();
    appBlockFrameSources.clear();
  }

  function appBlockFlowFor(chip) {
    const scope = chip && chip.parentElement;
    if (!scope) return null;
    if (!chip.appBlockFlow || chip.appBlockFlow.parentElement !== scope) {
      chip.appBlockFlow = el("div", "app-block-flow");
      chip.appBlockFlow.setAttribute("data-app-block-flow", "true");
      scope.insertBefore(chip.appBlockFlow, chip.nextSibling);
    }
    return chip.appBlockFlow;
  }

  function setAppBlockFrameContent(record, content) {
    removeAppBlockFrameSource(record);
    record.frame.classList.add("is-loading");
    record.frame.style.height = "1px";
    record.frame.srcdoc = appBlockDocument(content, record.id);
    if (record.frame.contentWindow) appBlockFrameSources.set(record.frame.contentWindow, record);
  }

  function createAppBlockRecord(flow, bundle) {
    const frame = el("iframe", "app-block-card is-loading");
    frame.dataset.appBlockId = bundle.id;
    frame.title = "App Block";
    frame.loading = "lazy";
    frame.referrerPolicy = "no-referrer";
    frame.scrolling = "no";
    frame.setAttribute("scrolling", "no");
    frame.setAttribute("sandbox", "allow-scripts");
    frame.setAttribute("allow", "camera 'none'; microphone 'none'; geolocation 'none'; clipboard-read 'none'; clipboard-write 'none'; fullscreen 'none'");
    flow.appendChild(frame);

    const record = { id: bundle.id, frame };
    frame.addEventListener("load", () => {
      if (frame.contentWindow) appBlockFrameSources.set(frame.contentWindow, record);
      sendAppBlockTheme(frame, appBlockTheme());
    });
    appBlockRegistry.set(bundle.id, record);
    setAppBlockFrameContent(record, bundle.content);
    return record;
  }

  function updateAppBlockRecord(record, bundle) {
    setAppBlockFrameContent(record, bundle.content);
    return record;
  }

  function legacyAppBlockId(chip, index = 0) {
    const callId = chip && chip.dataset.callId ? chip.dataset.callId : "";
    const safeCallId = callId.replace(/[^A-Za-z0-9._:-]/g, "-").slice(0, 88);
    if (safeCallId) return "legacy-" + safeCallId + (index ? "-" + index : "");
    return "legacy-app-block-" + (++legacyAppBlockIndex) + (index ? "-" + index : "");
  }

  function collectAppBlockBundles(args, result, chip) {
    const language = result.language || (args && args.language) || "html";
    const entrypoint = result.entrypoint || (args && args.entrypoint) || "index.html";
    const bundleVersion = result.bundle_version || (args && args.bundle_version) || 1;
    if (language !== "html" || entrypoint !== "index.html" || Number(bundleVersion) !== 1) return [];

    if (args && Array.isArray(args.blocks)) {
      const results = Array.isArray(result.blocks) ? result.blocks : [];
      if (results.length !== args.blocks.length) return [];
      const bundles = [];
      for (let index = 0; index < args.blocks.length; index++) {
        const input = args.blocks[index];
        const output = results[index];
        if (!input || typeof input !== "object" || !output || typeof output !== "object") return [];
        const content = typeof input.content === "string" ? input.content : "";
        const rawId = typeof output.app_block_id === "string" ? output.app_block_id.trim() : "";
        if (!content.trim() || !APP_BLOCK_ID_PATTERN.test(rawId)) return [];
        bundles.push({ id: rawId, content });
      }
      return bundles;
    }

    /* 兼容旧历史：旧版 visualize 使用顶层 title/content，并只返回一个 ID。 */
    const legacyContent = args && typeof args.content === "string" ? args.content : "";
    if (!legacyContent.trim()) return [];
    const resultId = typeof result.app_block_id === "string" ? result.app_block_id.trim() : "";
    return [{
      id: APP_BLOCK_ID_PATTERN.test(resultId) ? resultId : legacyAppBlockId(chip),
      content: legacyContent,
    }];
  }

  function mountAppBlock(chip, rawResult) {
    if (!chip || chip.dataset.toolName !== "visualize") return;
    if (chip.dataset.appBlockMounted === "true") return;

    const result = parseJsonObject(rawResult);
    if (!result || result.rendered !== true || result.ok !== true) return;
    const args = parseJsonObject(toolDetailAlert.getArguments(chip));
    const bundles = collectAppBlockBundles(args, result, chip);
    if (!bundles.length) return;

    let flow = null;
    for (const bundle of bundles) {
      const existing = appBlockRegistry.get(bundle.id);
      if (existing) {
        updateAppBlockRecord(existing, bundle);
        continue;
      }
      flow = flow || appBlockFlowFor(chip);
      if (flow) createAppBlockRecord(flow, bundle);
    }
    chip.dataset.appBlockMounted = "true";
  }

  window.addEventListener("message", (event) => {
    const data = event.data;
    if (!data || data.type !== APP_BLOCK_RESIZE_MESSAGE) return;
    const record = appBlockFrameSources.get(event.source);
    if (!record || data.app_block_id !== record.id || event.source !== record.frame.contentWindow) return;
    const requested = Number(data.height);
    if (!Number.isFinite(requested)) return;
    const height = Math.min(APP_BLOCK_MAX_HEIGHT, Math.max(APP_BLOCK_MIN_HEIGHT, Math.ceil(requested)));
    record.frame.style.height = height + "px";
    record.frame.classList.remove("is-loading");
  });

  /* 每个场景（角色）的开场白建议（key → 提示语列表） */
  const SUGGEST = {
    scenario_designer: [
      "帮我设计一个「深夜电台主持人」的场景",
      "给我的项目设计一个新的角色 Prompt",
    ],
    game_quiz_design: [
      "做一个关于城市的风格小测验",
      "设计一套关于音乐的小测验",
    ],
    frontend_designer: [
      "帮我设计一个诗集网站的视觉方向",
      "给一个旧页面做一次视觉升级",
    ],
    test: ["测试一下你的工具能力", "你能做点什么？"],
    nyaliv3_frontend_designer: [
      "帮我设计一个诗集网站的视觉方向",
      "给一个旧页面做一次视觉升级",
    ],
    backend_designer: [
      "帮我设计一个后端 API 的结构",
      "给一个旧接口做一次性能优化",
    ],
    scena_designer: [
      "我们来写一个新的角色设定吧~",
      "我将发送一段角色设定的描述，让我们基于此来扩充~",
    ],
    ctf_web: [
      "帮我设计一个 CTF Web 题目",
      "我将发送一段题目描述，让我们来解决题目~",
      "请根据我即将发送的靶机链接，分析靶机的漏洞点"
    ],
    one_shot_builder: [
      "生成一个Minecraft x 无人深空的网页游戏",
      "请实现一个自我介绍网站"
    ],
    minecraft_player: [
      "请按照我接下来的要求建造一个红石装置",
      "帮我设计一个Minecraft的生存基地",
    ]
  };

  const state = {
    roles: {},          // 场景元信息（key → {name, description}）
    roleKeys: [],
    cwdOptions: null,   // 新建对话的工作目录选项：{current, desktop, desktop_exists, recent}（GET /api/cwd-options）
    conversations: [],  // 历史会话列表（当前已加载的分页数据，按最近更新倒序）
    groups: [],         // 会话分组列表（GET /api/groups）：{id, name, conversation_count}
    ungroupedCount: 0,  // 未分组会话数量（分组条「未分组」胶囊的计数）
    groupView: "all",   // 当前左栏视图：all 全部 / none 未分组 / 具体分组 id
    convPage: 1,        // 当前已加载到的页码
    convPageSize: 50,   // 每页条数
    convHasMore: false, // 是否还有下一页（滚动到底部时继续加载）
    convLoading: false, // 会话列表分页请求进行中
    followBottom: false, // 「保持底部」开关：激活时流式内容自动跟随到底；用户主动上滚自动取消
    convId: null,       // 当前会话 id（null = 未进入任何会话，显示场景选择）
    conv: null,         // 当前会话元信息（含 role/model/effort/thinking）
    role: null,         // 当前会话的场景 key
    messages: [],       // 当前会话消息历史（含 tool 消息，与数据库一致）
    historyRevision: null, // 与最后一次可信历史快照绑定，不能从设置响应更新
    // 历史分页窗口：state.messages 只是会话尾部的一段（可信持久化前缀 + 乐观尾部）。
    historyStart: 0,    // 窗口首条（state.messages[0]）在整段历史中的绝对序号
    historyBase: null,  // 与 historyRevision 绑定的可信持久化窗口（null = 不可信，如 recovery 前缀）
    historyTotal: null, // 该版本下历史总条数（= historyStart + historyBase.length）
    historySeq: 0,      // 窗口替换代数（前插更早分页不递增），用于丢弃过期的分页 / 同步响应
    historyOlderLoading: false, // 更早分页请求进行中（同一时刻最多一页）
    busy: false,
    readOnly: false,    // 当前会话只读（服务端 read_only：已退役角色的历史会话）
    usage: {            // 右栏「模型与上下文」统计：tokens 为最新一轮 total_tokens
      tokens: 0,        // （上下文占用，含先前全部内容）；hit/miss/completion 为
      hit: 0,           // 最新一轮细分；total_* 为全会话累计（随会话持久化，
      miss: 0,          // 刷新/重进后恢复）；cost 由后端按实际使用模型单价
      completion: 0,    // 累计（真实计费，切模型不影响历史金额），随 usage 段下发
      write: 0,
      cacheKnown: true, cacheUnknownTokens: 0, totalCacheUnknownTokens: 0,
      totalHit: 0,
      totalMiss: 0,
      totalCompletion: 0,
      totalWrite: 0,
      cost: 0,
      history: [],      // 每个模型请求轮次的 hit/miss/out/write/开销账本
    },
    waiting: false,     // 模型在等待用户回答挂起的问题（question 段）
    models: [],         // 可用模型列表（GET /api/models）：{id, provider, context, free, display_name, price}
    sources: [],        // 设置弹窗按连接源分组的数据（GET /api/model-sources）；仅打开设置时异步读取
    skills: [],         // 用户级 Skill Frontmatter 索引（GET /api/skills）
    skillsRoot: "",     // 服务端当前 Skill 目录（随设置中的数据目录名变化）
    ctxLimit: 1_000_000, // 当前所选模型的最大上下文长度（tokens），跟随模型切换
    controller: null,
    epoch: 0,          // 订阅/视图身份：即使切走再回同一 cid，旧异步任务也失效
    navigationSeq: 0,  // 打开/新建请求仅最新一次能采用
    activeTurn: null,
    activeConversations: new Set(),
    // 后台 Run（Runtime v1）：执行不再绑定 HTTP 连接，断开/刷新后可重连续看。
    // runId 尚未获知时先查 recovery；不能把缺失响应头或网络 EOF 当作完成。
    run: {
      runId: null,      // 当前订阅的执行段 id
      rootRunId: null,  // 同一根回合跨挂起 / 续跑保持不变，用于追加消息
      cursor: 0,        // 已消费的最大事件 seq（同一会话内单调递增）
      status: "idle",   // idle | running | waiting_input | done | failed | cancelled
      cancelling: false,
    },
    scheduleLatestRunAt: 0, // 计划任务后台完成水位；读取计划任务（非轮询）时据此同步该会话新增消息
    segments: [],       // 历史回放构建的完整问答回合（旧→新，HTML 仅挂载部分）
    segmentStart: 0,    // 已挂载的最早 segment 索引（渐进加载游标）
    deferredActions: null, // 打开会话时暂缓挂载的最后回答操作条（运行状态查证后补挂）
  };

  /* ---------- 小工具 ---------- */

  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  /* 读取 JSON；非 2xx 时抛出带服务端 error 文案的异常（状态码挂在 error.status）。 */
  async function fetchJsonOrThrow(url, options) {
    const resp = await fetch(url, options);
    let data = null;
    try { data = await resp.json(); } catch (_) { /* 204 或非 JSON 错误体 */ }
    if (!resp.ok) {
      const error = new Error((data && (data.error || data.message)) || ("HTTP " + resp.status));
      error.status = resp.status;
      throw error;
    }
    return data || {};
  }

  const RESPONSE_ACTION_ICONS = {
    copy: '<rect x="5" y="5" width="8" height="8" rx="1.5"></rect><path d="M3 10V4.5A1.5 1.5 0 014.5 3H10"></path>',
    edit: '<path d="M11.1 2.9a1.5 1.5 0 012.1 2.1L6.5 11.7l-2.8.7.7-2.8z"></path><path d="M10 4.2l1.8 1.8"></path>',
    retry: '<path d="M13 5V2.5L11.2 4.3A5.2 5.2 0 103 11.5"></path><path d="M9.8 4.3H13"></path>',
    branch: '<path d="M4 3v5.2A2.8 2.8 0 006.8 11H12"></path><path d="M9.5 8.5L12 11l-2.5 2.5"></path><circle cx="4" cy="3" r="1.4"></circle>',
  };

  function responseActionButton(action, label, handler) {
    const button = el("button", "response-action response-action-" + action);
    button.type = "button";
    button.setAttribute("aria-label", label);
    button.dataset.tooltip = label;
    button.dataset.action = action;
    button.disabled = (state.busy || state.readOnly) && action !== "copy";
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("viewBox", "0 0 16 16");
    svg.setAttribute("width", "16");
    svg.setAttribute("height", "16");
    svg.setAttribute("fill", "none");
    svg.setAttribute("stroke", "currentColor");
    svg.setAttribute("stroke-width", "1.4");
    svg.setAttribute("stroke-linecap", "round");
    svg.setAttribute("stroke-linejoin", "round");
    svg.setAttribute("aria-hidden", "true");
    svg.innerHTML = RESPONSE_ACTION_ICONS[action];
    button.appendChild(svg);
    button.addEventListener("click", handler);
    return button;
  }

  /* start / end 为绝对序号（与服务端历史一致），按当前窗口换算。 */
  function responseMarkdown(start, end) {
    const base = state.historyStart || 0;
    return state.messages
      .slice(Math.max(0, start - base), Math.max(0, end - base + 1))
      .filter((m) => m.role === "assistant" && m.content)
      .map((m) => m.content)
      .join("\n\n");
  }

  /* 写剪贴板：优先 async Clipboard API，非安全上下文回落到隐藏 textarea + execCommand */
  async function writeClipboard(text) {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
      return;
    }
    const area = el("textarea", "clipboard-fallback");
    area.value = text;
    area.setAttribute("readonly", "");
    document.body.appendChild(area);
    area.select();
    const copied = document.execCommand("copy");
    area.remove();
    if (!copied) throw new Error("copy failed");
  }

  /* 复制成功反馈：图标短暂变绿 + tooltip 改写，1.2s 后复原 */
  function flashCopied(button, message) {
    const oldTip = button.dataset.tooltip;
    button.dataset.tooltip = "已复制";
    button.classList.add("copied");
    announce(message);
    window.setTimeout(() => {
      button.dataset.tooltip = oldTip;
      button.classList.remove("copied");
    }, 1200);
  }

  async function copyResponseMarkdown(start, end, button) {
    try {
      await writeClipboard(responseMarkdown(start, end));
      flashCopied(button, "已复制原始 Markdown");
    } catch (_) {
      announce("复制失败，请检查浏览器剪贴板权限");
    }
  }

  async function copyUserText(text, button) {
    try {
      await writeClipboard(text);
      flashCopied(button, "已复制消息原文");
    } catch (_) {
      announce("复制失败，请检查浏览器剪贴板权限");
    }
  }

  /* 绝对序号 → 当前窗口下标；不在窗口（或不在可信持久化前缀）内返回 -1。 */
  function historyLocalIndex(absolute, persistedOnly = false) {
    if (!Number.isSafeInteger(absolute)) return -1;
    const local = absolute - (state.historyStart || 0);
    const limit = persistedOnly ? (state.historyBase ? state.historyBase.length : 0) : state.messages.length;
    return local >= 0 && local < Math.min(limit, state.messages.length) ? local : -1;
  }

  /* searchStart / searchEnd / 返回值均为绝对序号。 */
  function findResponseBounds(searchStart, searchEnd = (state.historyStart || 0) + state.messages.length) {
    const base = state.historyStart || 0;
    let start = -1;
    let end = -1;
    for (let i = Math.max(0, searchStart - base); i < Math.min(searchEnd - base, state.messages.length); i++) {
      const role = state.messages[i].role;
      if (role === "user" && start >= 0) break;
      if (start < 0 && (role === "assistant" || role === "subagent")) start = i;
      if (start >= 0) end = i;
    }
    return start >= 0 ? { start: base + start, end: base + end } : null;
  }

  async function retryResponse(conversationId, responseStart) {
    if (state.busy || state.readOnly || state.convId !== conversationId || !hasHistoryRevision()) return;
    // 操作条捕获的是绝对序号：分页前插后仍指向同一条消息；不在可信窗口内则拒绝。
    const local = historyLocalIndex(responseStart, true);
    const target = local >= 0 ? state.messages[local] : null;
    if (!target || (target.role !== "assistant" && target.role !== "subagent")) {
      announce("该回复已不在当前历史中，请刷新会话后再试");
      return;
    }
    cancelInlineEdit("replace");
    const snapshot = state.messages.slice();
    state.messages = state.messages.slice(0, local);
    replayHistory(state.messages);
    setFollowBottom(true);
    announce("正在请求重新生成");
    await runTurn(null, { operation: "regenerate", messageIndex: responseStart, snapshot });
  }

  async function branchResponse(conversationId, responseEnd) {
    if (state.busy || state.readOnly || state.convId !== conversationId || !hasHistoryRevision()) return;
    if (historyLocalIndex(responseEnd, true) < 0) {
      announce("该回复已不在当前历史中，请刷新会话后再试");
      return;
    }
    const epoch = state.epoch;
    const navigation = ++state.navigationSeq;
    setBusyUI(true);
    try {
      const resp = await fetch("/api/conversations/" + encodeURIComponent(conversationId) + "/branch?window=1", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ message_index: responseEnd, expected_history_revision: state.historyRevision }),
      });
      const data = await resp.json();
      if (navigation !== state.navigationSeq || epoch !== state.epoch) return;
      if (resp.status === 409 && data.code === "history_conflict") {
        const synced = await syncMessages(conversationId, epoch);
        if (navigation !== state.navigationSeq || epoch !== state.epoch) return;
        if (!synced) state.historyRevision = null;
        else { replayHistory(state.messages); if (!state.messages.length) renderEmpty(); }
        renderError("历史已发生变化", synced ? "已同步最新历史，请核对后手动创建分支。" : "同步失败，请重新打开会话。");
        return;
      }
      if (!resp.ok) throw new Error(data.error || ("HTTP " + resp.status));
      // 刚创建的分支不可能已有 Run：响应里的历史即最终态
      adoptConversation(data.conversation, false, { status: "idle" });
      scrollToBottom();
      announce("已从该回复创建并打开分支会话");
      await refreshConvs();
    } catch (error) {
      if (navigation === state.navigationSeq && epoch === state.epoch) renderError("无法创建分支", error.message);
    } finally {
      if (epoch === state.epoch && conversationId === state.convId) setBusyUI(false);
    }
  }

  function mountResponseActions(turn, responseStart, responseEnd, before = null) {
    if (responseStart == null || responseEnd == null || (!before && turn.actions)) return;
    const conversationId = state.convId;
    const actions = el("div", "response-actions");
    actions.setAttribute("role", "group");
    actions.setAttribute("aria-label", "回复操作");
    const copy = responseActionButton("copy", "复制 Markdown", () => {
      copyResponseMarkdown(responseStart, responseEnd, copy);
    });
    actions.append(
      copy,
      responseActionButton("retry", "重新生成", () => retryResponse(conversationId, responseStart)),
      responseActionButton("branch", "从此处分支", () => branchResponse(conversationId, responseEnd)),
    );
    turn.inner.insertBefore(actions, before);
    if (!before) turn.actions = actions;
  }

  /* ---------- 原地编辑用户消息 ----------
     打开 / 修改 / 取消只动编辑器自己的 DOM：不改 state.messages，不发任何请求。
     「确定」先展开确认区（截断范围 + 外部操作不可撤销），再点「确认发送」才截断并提交；
     服务端 4xx 拒绝时恢复原历史并在原气泡重新打开编辑器；运行开始 / 切换会话则安全作废。 */
  let inlineEdit = null; // { editor, cid, index, epoch }

  function cancelInlineEdit(reason) {
    if (!inlineEdit) return;
    const current = inlineEdit;
    inlineEdit = null;
    current.editor.close(reason || "cancel");
    if (reason === "busy" || reason === "navigation") {
      announce("未提交的消息编辑已作废，历史保持原样");
    }
  }

  function userBubbleFor(messageIndex) {
    const selector = '.msg-user[data-message-index="' + messageIndex + '"]';
    let node = els.thread.querySelector(selector);
    // 被编辑的消息可能在渐进加载范围之外：向上补载（有上限）直到找到。
    for (let guard = 0; !node && state.segmentStart > 0 && guard < 500; guard++) {
      loadOlderSegments();
      node = els.thread.querySelector(selector);
    }
    return node;
  }

  /* messageIndex 为绝对序号；只允许编辑可信持久化窗口内的用户消息。 */
  function openInlineEdit(conversationId, messageIndex, restore = null) {
    if (authBlocked() || state.busy || state.readOnly || state.convId !== conversationId) return;
    const local = historyLocalIndex(messageIndex, true);
    const message = local >= 0 ? state.messages[local] : null;
    if (!message || message.role !== "user") return;
    const wrap = userBubbleFor(messageIndex);
    const inner = wrap && wrap.querySelector(".msg-inner");
    if (!inner) return;
    cancelInlineEdit("replace");
    const meta = userMetaView(message);
    const extras = [];
    if (meta && meta.files.some((f) => f.id)) {
      extras.push({ key: "keepFiles", label: "沿用原消息的 " + meta.files.length + " 个附件", checked: true });
    }
    if (meta && meta.skill && meta.skill.name) {
      extras.push({ key: "reloadSkill", label: "重新使用 Skill「" + meta.skill.name + "」（按当前安装的版本加载）", checked: true });
    }
    const epoch = state.epoch;
    const editor = WB.edit.createEditor({
      el,
      inner,
      bubble: inner.querySelector(".msg-bubble"),
      text: restore ? restore.text : stripRoundTime(message.content),
      extras,
      describeLines: WB.edit.describe(WB.edit.impact(state.messages, local), toolDisplayName),
      onCancel() {
        if (inlineEdit && inlineEdit.editor === editor) inlineEdit = null;
      },
      onSubmit: (text, flags) => submitInlineEdit({ conversationId, messageIndex, epoch, text, flags, meta, message }),
    });
    inlineEdit = { editor, cid: conversationId, index: messageIndex, epoch };
    if (restore && restore.error) editor.showError(restore.error);
    editor.focus();
    wrap.scrollIntoView({ block: "nearest" });
  }

  async function submitInlineEdit({ conversationId, messageIndex, epoch, text, flags, meta, message }) {
    if (authBlocked()) throw new Error("认证已失效，未提交");
    if (state.busy || state.readOnly || state.convId !== conversationId || state.epoch !== epoch) {
      throw new Error("会话状态已变化（运行中或已切换），未提交；历史保持原样");
    }
    if (!hasHistoryRevision()) throw new Error("历史版本不可用，请重新打开会话后再试");
    // 绝对序号在分页前插后仍有效；窗口被重置（消息对象不同）则拒绝，避免编辑错位。
    const local = historyLocalIndex(messageIndex, true);
    const original = local >= 0 ? state.messages[local] : null;
    if (!original || original.role !== "user" || (message && original !== message)) {
      throw new Error("原消息已不存在或历史已更新，未提交");
    }
    if (!state.models.some((model) => model.id === els.modelSel.value)) {
      throw new Error("当前会话的模型源不可用，请先选择其他模型");
    }
    const snapshot = state.messages.slice();
    const attachments = flags.keepFiles && meta ? meta.files.filter((f) => f.id) : [];
    const manualSkill = flags.reloadSkill && meta && meta.skill && meta.skill.name ? { name: meta.skill.name } : null;
    inlineEdit = null;
    state.messages = state.messages.slice(0, local);
    state.messages.push({
      role: "user", content: text,
      localMeta: { skill: manualSkill, files: attachments },
    });
    replayHistory(state.messages);
    setFollowBottom(true);
    els.emptyState.classList.add("hidden");
    announce("已提交修改后的消息，正在重新生成");
    void runTurn(manualSkill, {
      operation: "edit", messageIndex, attachments,
      editRestore: { snapshot, index: messageIndex, text, conversationId },
    });
    return true;
  }

  /* 用户气泡的操作条：复制原文 / 原地编辑。复用 .response-action 样式与
     setBusyUI 的统一禁用（生成中、只读会话不可编辑）。 */
  function mountUserActions(inner, messageIndex, text) {
    const conversationId = state.convId;
    const actions = el("div", "response-actions user-actions");
    actions.setAttribute("role", "group");
    actions.setAttribute("aria-label", "消息操作");
    const copy = responseActionButton("copy", "复制原文", () => copyUserText(text, copy));
    actions.append(
      copy,
      responseActionButton("edit", "编辑这条消息", () => openInlineEdit(conversationId, messageIndex)),
    );
    inner.appendChild(actions);
  }

  /* 用户消息附带信息的展示视图：优先服务端冻结的 user_meta；刚发送尚未同步时用本地记录。 */
  function userMetaView(message) {
    if (!message) return null;
    const meta = message.user_meta && message.user_meta.version === 1 ? message.user_meta : message.localMeta;
    if (!meta || typeof meta !== "object") return null;
    const rawSkill = meta.skill && typeof meta.skill === "object" ? meta.skill : null;
    const skill = rawSkill && (rawSkill.name || rawSkill.title)
      ? { name: String(rawSkill.name || rawSkill.title), title: String(rawSkill.title || rawSkill.name) }
      : null;
    const files = (Array.isArray(meta.files) ? meta.files : [])
      .filter((f) => f && typeof f === "object")
      .map((f) => ({
        id: typeof f.id === "string" ? f.id : "",
        name: String(f.name || f.path || "附件"),
        path: String(f.path || ""),
        size: Number(f.size) || 0,
        mime: f.mime || "",
        is_image: !!f.is_image,
        inline: !!f.inline,
        preview_url: f.preview_url || "",
      }));
    if (!skill && !files.length) return null;
    return { skill, files };
  }

  /* 气泡下方的 Skill / 附件挂牌（只读展示；图片可点开授权预览）。 */
  function renderUserMeta(meta, conversationId) {
    const row = el("div", "user-meta");
    if (meta.skill) {
      const skill = el("span", "user-meta-skill", meta.skill.name);
      skill.title = "本条消息使用的 Skill：" + meta.skill.title;
      row.appendChild(skill);
    }
    meta.files.forEach((file) => {
      const preview = file.preview_url || (file.is_image && file.id && conversationId
        ? "/api/conversations/" + encodeURIComponent(conversationId) + "/attachments/" + encodeURIComponent(file.id) + "/preview"
        : "");
      const chip = el("button", "user-meta-file" + (file.is_image ? " is-image" : ""));
      chip.type = "button";
      chip.title = (file.path || file.name) + " · " + WB.attachments.sizeLabel(file.size);
      chip.setAttribute("aria-label", "查看附件 " + file.name);
      if (file.is_image && preview) {
        const thumb = el("img", "user-meta-thumb");
        thumb.alt = "";
        thumb.loading = "lazy";
        thumb.decoding = "async";
        thumb.src = preview;
        thumb.addEventListener("error", () => thumb.remove(), { once: true });
        chip.appendChild(thumb);
      }
      chip.appendChild(el("span", null, file.name));
      chip.addEventListener("click", () => WB.attachments.openPreview({ el, item: { ...file, preview_url: preview } }));
      row.appendChild(chip);
    });
    return row;
  }

  /* 思考轨迹头栏箭头图标 */
  function chevronIcon(down) {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("viewBox", "0 0 16 16");
    svg.setAttribute("width", "11");
    svg.setAttribute("height", "11");
    svg.setAttribute("aria-hidden", "true");
    const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
    path.setAttribute("d", down ? "M3 6l5 5 5-5" : "M3 10l5-5 5 5");
    path.setAttribute("fill", "none");
    path.setAttribute("stroke", "currentColor");
    path.setAttribute("stroke-width", "1.8");
    path.setAttribute("stroke-linecap", "round");
    path.setAttribute("stroke-linejoin", "round");
    svg.appendChild(path);
    return svg;
  }

  function stripPrompt(name) {
    return name.replace(/Prompt$/, "");
  }

  function announce(text) {
    els.liveRegion.textContent = "";
    requestAnimationFrame(() => {
      els.liveRegion.textContent = text;
    });
  }

  /* 「保持底部」跟随：唯一的自动滚动入口。仅当开关激活（state.followBottom）时
     才无条件滚到底；未激活时内容增长/重排一律停留原地。
     不再做“是否接近底部”的距离判断——思考结束后收尾重排可能一次撑高很多，
     距离判断会在那一刻失效而丢失跟随。 */
  function followBottom() {
    if (!state.followBottom) return;
    scrollToBottom();
  }

  /* 切换「保持底部」开关；激活时立刻滚到底 */
  function setFollowBottom(on) {
    state.followBottom = !!on;
    els.jumpBottom.classList.toggle("active", state.followBottom);
    els.jumpBottom.setAttribute("aria-pressed", String(state.followBottom));
    const label = state.followBottom ? "已保持滚动到底部，点击取消" : "保持滚动到底部";
    els.jumpBottom.setAttribute("aria-label", label);
    els.jumpBottom.title = label;
    if (state.followBottom) scrollToBottom();
  }

  /* 一次性滚到正文底部（打开历史会话 / 重试 / 发送消息等用户操作使用；不改变开关状态） */
  function scrollToBottom() {
    const t = els.thread;
    // 临时覆盖 CSS 的 scroll-behavior: smooth，保证「一打开/一发送即到底部」而非动画延迟
    const prev = t.style.scrollBehavior;
    t.style.scrollBehavior = "auto";
    t.scrollTop = t.scrollHeight;
    t.style.scrollBehavior = prev;
  }

  function isComposerExpanded() {
    return els.composer.classList.contains("is-expanded");
  }

  function setComposerExpanded(expanded, focus = false) {
    const input = els.input;
    const start = input.selectionStart, end = input.selectionEnd, direction = input.selectionDirection;
    const scroll = input.scrollTop;
    els.composer.classList.toggle("is-expanded", expanded);
    els.expandInputBtn.setAttribute("aria-expanded", String(expanded));
    els.expandInputBtn.setAttribute("aria-label", expanded ? "收起长文本输入" : "展开长文本输入");
    els.expandInputBtn.title = expanded ? "收起长文本输入（保留草稿）" : "展开长文本输入";
    els.composerExpandHint.hidden = !expanded;
    if (expanded) input.setAttribute("aria-describedby", "composerExpandHint");
    else input.removeAttribute("aria-describedby");
    if (focus) {
      input.focus({ preventScroll: true });
      input.setSelectionRange(start, end, direction);
      input.scrollTop = scroll;
    }
  }

  function autosize() {
    // 复用同一个 textarea：展开/收起不会复制草稿、附件或改变发送链路。
    const input = els.input;
    input.style.height = "";
    const longText = input.value.length >= 200 || input.value.split("\n", 4).length >= 4;
    const overflow = input.clientHeight > 0 && input.scrollHeight > input.clientHeight + 2;
    els.expandInputBtn.hidden = !isComposerExpanded() && !(input.value && (longText || overflow));
    syncComposerButtons();
  }

  function note(text) {
    els.thread.appendChild(el("div", "note", text));
    followBottom();
  }

  function renderError(title, detail, onRetry) {
    const card = el("div", "err");
    card.appendChild(el("div", "err-title", title));
    card.appendChild(el("div", "err-detail", detail || ""));
    if (onRetry) {
      const btn = el("button", "err-retry", "重试");
      btn.type = "button";
      btn.addEventListener("click", onRetry);
      card.appendChild(btn);
    }
    els.thread.appendChild(card);
    followBottom();
  }

  function setBusyUI(busy) {
    state.busy = busy;
    if (window.NyaGenUI) window.NyaGenUI.setBusy(busy);
    // 导航和复制与本会话的写操作分离；发送尚未返回 runId 也可离开。
    const lockNav = false;
    els.newChatBtn.disabled = lockNav;
    els.multiBtn.disabled = lockNav; // 多选/移动与当前会话执行互不阻塞
    els.convList.querySelectorAll(".conv-main").forEach((b) => (b.disabled = lockNav));
    if (busy) {
      parameterPopovers.forEach((popover) => popover.close(true));
      cancelInlineEdit("busy"); // 运行开始：未提交的原地编辑安全作废，不改历史
    }
    syncWriteLocks();
    syncOlderHistoryBar(); // 运行中暂停更早分页（顶部条给出原因）
    renderConversationInfo();
    foldOnBusyChange(busy);
    syncConvRunMarks();
    state.subagentResumeCards?.forEach((sa) => sa.controls.refresh());
    if (!busy && !state.readOnly) els.input.focus();
  }

  /* 离开会话（新建对话 / 当前会话被删除）：清空与会话绑定的临时状态。 */
  function leaveConversationState() {
    cancelInlineEdit("navigation");
    detachRun();
    switchComposerDraft(null);
    state.navigationSeq += 1;
    state.convId = null;
    state.conv = null;
    els.effortSel.deadline = null;
    state.role = null;
    state.readOnly = false;
    setHistoryWindow(0, null, null, null);
    syncOlderHistoryBar();
    state.subagentResumeCards?.clear();
    selectedManualSkill = null;
    renderSelectedManualSkill();
    attachTray.setConversation(null);
    railReset();
  }

  /* 写操作锁 = 运行中 或 只读会话（已退役角色）。复制、查看、切换会话不受影响。 */
  function syncWriteLocks() {
    const locked = state.busy || state.readOnly;
    els.input.disabled = state.readOnly;
    els.input.placeholder = state.readOnly
      ? "该角色已退役，这段历史只读，不能继续发送"
      : state.busy ? (state.activeTurn?.subagentResume ? "子代理正在继续，等待结束后可发送" : "追加消息……")
      : "说点什么…（输入 / 使用命令或 Skill）";
    syncComposerButtons();
    els.thread.querySelectorAll(".response-action").forEach((b) => (b.disabled = locked && b.dataset.action !== "copy"));
    // 模型选择：运行中仍可打开查看，只是不允许选择（见 makeModelPicker.setReadOnly）
    els.modelSel.setReadOnly(locked);
    const lockNote = $("#modelDialogLock");
    if (lockNote) {
      lockNote.textContent = state.readOnly
        ? "这段会话已只读（角色已退役），不能切换模型。"
        : "当前会话正在运行，暂不能切换模型（可查看，运行结束后再选择）。";
    }
    ["#effortBtn", "#effortSlider", "#reasoningDeadline"].forEach((selector) => {
      const control = $(selector);
      if (control) control.disabled = locked;
    });
    els.tempSel.setDisabled(locked);
    els.topPSel.setDisabled(locked);
    els.fastSel.setDisabled(locked);
    els.attachBtn.disabled = locked || !state.convId;
    if (locked) closeAttachMenu();
    if (locked && slashMenu) slashMenu.close();
    if (state.readOnly) {
      selectedManualSkill = null;
      renderSelectedManualSkill();
    }
    renderToolsPanelLocks();
  }

  function roleName(key) {
    if (!key) return "未选择";
    const info = state.roles[key] || {};
    return info.display_name || (info.name ? stripPrompt(info.name) : "历史角色");
  }

  /* 工具注册名 → 前端展示名（display_name）：
     优先取引擎流段附带的 display_name，其次按当前场景的
     tool_display_names 映射查询，最后回退为注册名。 */
  function toolDisplayName(name) {
    if (!name) return "tool";
    const info = state.roles[state.role] || {};
    const map = info.tool_display_names || {};
    return map[name] || name;
  }

  /* 八档强度 → 是否思考：仅飘絮(none) 不思考 */
  function effortThinking() {
    const v = els.effortSel.value;
    return v !== "none";
  }

  /* 底部说明文字已移除（composer-hint 不再渲染）；保留空函数以兼容既有调用点 */
  function updateHint() {}

  /* ---------- 右栏：Agent 详情 + 模型与上下文 ---------- */

  /* 大数字转人类易读单位：123 → 123，4567 → 4.6K，123456 → 123.5K，3000000 → 3M */
  function formatTokens(n) {
    n = Number(n) || 0;
    if (n >= 1_000_000) {
      const v = n / 1_000_000;
      return (v >= 100 ? Math.round(v) : v.toFixed(1)) + "M";
    }
    if (n >= 1_000) {
      const v = n / 1_000;
      return (v >= 100 ? Math.round(v) : v.toFixed(1)) + "K";
    }
    return String(n);
  }

  /* ---------- 模型选择（数据源：GET /api/models，渲染为按钮 + alert 式弹窗） ---------- */

  /* 从后端拉取持久化模型源；运行时不保留任何前端预设。 */

  /* 渲染模型选择：门面接管（按钮文案 + 弹窗表格），
     渲染后同步当前选中模型的上下文上限。 */
  function renderModelSel(models) {
    els.modelSel.render(models);
    if (state.conv && state.conv.model && !models.some((m) => m.id === state.conv.model)) {
      els.modelSel.setMissing(state.conv.model);
    }
    applyCtxLimit(els.modelSel.value);
  }

  /* 按模型 id 更新上下文上限（进度条分母 / 文本 / aria-valuemax） */
  function applyCtxLimit(modelId) {
    const m = state.models.find((x) => x.id === modelId);
    state.ctxLimit = m ? m.context : DEFAULT_CTX_LIMIT;
    renderCtx();
  }

  /* 从后端拉取模型源并渲染选择器；空列表允许进入设置页添加首个模型。 */
  async function loadModels() {
    const resp = await fetch("/api/models");
    if (!resp.ok) throw new Error("无法读取模型源：HTTP " + resp.status);
    const data = await resp.json();
    const models = data.models || [];
    state.models = models;
    renderModelSel(state.models);
  }

  /* ---------- 模型连接源管理（左栏设置） ---------- */
  const sourceUI = {
    dialog: $("#sourceDialog"),
    panel: $("#sourceDialog .source-dialog-panel"),
    list: $("#sourceList"),
    count: $("#sourceCount"),
    form: $("#sourceForm"),
    formTitle: $("#sourceFormTitle"),
    formHint: $("#sourceFormHint"),
    createFields: $("#sourceCreateFields"),
    connectionFields: $("#sourceConnectionFields"),
    apiKeyHint: $("#sourceApiKeyHint"),
    clearKeyField: $("#sourceClearKeyField"),
    appendSummary: $("#sourceAppendSummary"),
    newMode: $("#sourceNewMode"),
    modelEditor: $("#sourceModelEditor"),
    cards: $("#sourceModelCards"),
    modelCount: $("#sourceModelCount"),
    addModel: $("#sourceAddModel"),
    fetchModels: $("#sourceFetchModels"),
    status: $("#sourceFormStatus"),
    submit: $("#sourceSubmit"),
    tabs: Array.from(document.querySelectorAll("[data-settings-tab]")),
    modelsPanel: $("#settingsModelsPanel"),
    skillsPanel: $("#settingsSkillsPanel"),
    permissionPanel: $("#settingsPermissionPanel"),
    highlightPanel: $("#settingsHighlightPanel"),
    subagentPanel: $("#settingsSubagentPanel"),
    securityPanel: $("#auth-security-panel"),
    personalizationPanel: $("#settingsPersonalizationPanel"),
    rolesPanel: $("#settingsRolesPanel"),
  };
  /* 权限管理面板（GET / PUT /api/settings/permission）：
     allow_all（完全放行）/ ask（每次询问，默认）/ auto（审批模型自动批准） */
  const permUI = {
    form: $("#permForm"),
    badge: $("#permStateBadge"),
    modelField: $("#permModelField"),
    modelSel: $("#permApprovalModel"),
    submit: $("#permSubmit"),
    status: $("#permFormStatus"),
  };
  const PERM_LABELS = { allow_all: "⚠ 完全放行", ask: "每次询问", auto: "自动批准" };
  const skillUI = {
    list: $("#skillList"),
    count: $("#skillCount"),
    form: $("#skillInstallForm"),
    package: $("#skillPackage"),
    submit: $("#skillInstallSubmit"),
    status: $("#skillFormStatus"),
    slashMenu: $("#skillSlashMenu"),
    selectedChip: $("#composerSkillChip"),
    selectedName: $("#composerSkillName"),
    clearSelected: $("#composerSkillClear"),
  };
  let activeSettingsTab = "models";
  let selectedManualSkill = null; // 本次草稿的 Skill：切换会话即清除，不跨会话保留
  const MAX_SOURCE_MODELS = 50;
  // type: create（新建连接源）| append（追加模型）| edit-source（改连接）| edit-proxy（仅网络）| edit-model（改单个模型）
  const sourceMode = { type: "create", sourceId: null, modelId: null };
  let sourceCloseTimer = null;
  let sourceLastFocus = null;
  let sourceCardSerial = 0;

  function sourceProtocolLabel(apiType) {
    return apiType === "responses" ? "Responses" : "Chat Completions";
  }

  function setSourceStatus(message, stateName) {
    sourceUI.status.classList.toggle("is-ok", stateName === "success");
    sourceUI.status.classList.toggle("is-loading", stateName === "loading");
    sourceUI.status.textContent = message || "";
  }

  async function sourceRequest(url, options) {
    const resp = await fetch(url, options);
    let data = null;
    try { data = await resp.json(); } catch (_) { /* 204 或非 JSON 错误体 */ }
    if (!resp.ok) {
      throw new Error((data && (data.error || data.message)) || ("HTTP " + resp.status));
    }
    return data;
  }

  function setSettingsTab(tab) {
    const known = ["models", "roles", "skills", "permission", "highlight", "subagent", "title", "security", "personalization"];
    activeSettingsTab = known.includes(tab) ? tab : "models";
    sourceUI.modelsPanel.hidden = activeSettingsTab !== "models";
    sourceUI.rolesPanel.hidden = activeSettingsTab !== "roles";
    sourceUI.skillsPanel.hidden = activeSettingsTab !== "skills";
    sourceUI.permissionPanel.hidden = activeSettingsTab !== "permission";
    sourceUI.highlightPanel.hidden = activeSettingsTab !== "highlight";
    sourceUI.subagentPanel.hidden = activeSettingsTab !== "subagent";
    titleUI.panel.hidden = activeSettingsTab !== "title";
    sourceUI.securityPanel.hidden = activeSettingsTab !== "security";
    if (sourceUI.personalizationPanel) {
      sourceUI.personalizationPanel.hidden = activeSettingsTab !== "personalization";
      if (activeSettingsTab === "personalization" && !window.NyaliPersonalization) {
        const status = $("#personalizationStatus");
        if (status) {
          status.classList.add("is-error");
          status.textContent = "个性化组件未加载，设置尚不可编辑。请刷新页面后重试。";
        }
      }
    }
    if (activeSettingsTab !== "security") window.NyaliAuth.stopCamera();
    else if (!authBlocked()) window.NyaliAuth.refreshSecurity().catch(() => {});
    sourceUI.tabs.forEach((button) => {
      const active = button.dataset.settingsTab === activeSettingsTab;
      button.classList.toggle("is-active", active);
      button.setAttribute("aria-selected", String(active));
      button.tabIndex = active ? 0 : -1;
    });
    if (activeSettingsTab === "roles") loadRoleCatalog(true).catch(() => {});
    if (activeSettingsTab === "skills") loadSkills(true).catch(() => {});
    if (activeSettingsTab === "permission") loadPermission().catch(() => {});
    if (activeSettingsTab === "highlight") openHighlightPanel().catch(() => {});
    if (activeSettingsTab === "subagent") openSubagentPanel().catch(() => {});
    if (activeSettingsTab === "title") loadTitleSettings().catch(() => {});
  }

  /* ---------- 对话标题模型（GET / PUT /api/settings/title） ----------
     未设置时服务端沿用会话当前模型；接口只接受存在的模型，不能写回空值，
     因此已保存后不再提供「未设置」选项。 */
  const titleUI = {
    panel: $("#settingsTitlePanel"),
    form: $("#titleForm"),
    select: $("#titleModelSelect"),
    badge: $("#titleModelBadge"),
    submit: $("#titleSubmit"),
    status: $("#titleFormStatus"),
  };
  let titleSaved = "";

  function setTitleStatus(message, stateName = "") {
    titleUI.status.classList.toggle("is-ok", stateName === "success");
    titleUI.status.classList.toggle("is-loading", stateName === "loading");
    titleUI.status.textContent = message || "";
  }

  function renderTitleModels(selected) {
    const select = titleUI.select;
    select.textContent = "";
    if (!selected) {
      const unset = el("option", "", "未设置（沿用各会话当前模型）");
      unset.value = "";
      select.appendChild(unset);
    }
    const groups = new Map();
    state.models.forEach((m) => {
      const key = m.source_id != null ? "s" + m.source_id : "p:" + (m.provider || "");
      if (!groups.has(key)) groups.set(key, { name: m.source_name || m.provider || "未分组", items: [] });
      groups.get(key).items.push(m);
    });
    groups.forEach((group) => {
      const optgroup = document.createElement("optgroup");
      optgroup.label = group.name;
      group.items.forEach((m) => {
        const opt = el("option", "", `${m.display_name || m.id}（${m.id}）`);
        opt.value = m.id;
        optgroup.appendChild(opt);
      });
      select.appendChild(optgroup);
    });
    if (selected && !state.models.some((m) => m.id === selected)) {
      const stale = el("option", "", `${selected}（当前不可用，生成时会回退默认标题）`);
      stale.value = selected;
      select.appendChild(stale);
    }
    select.value = selected || "";
    titleUI.badge.textContent = selected ? "当前：" + modelDisplayName(selected) : "未设置";
  }

  async function loadTitleSettings() {
    setTitleStatus("正在读取标题设置…", "loading");
    try {
      if (!state.models.length) await loadModels().catch(() => {});
      const data = await sourceRequest("/api/settings/title");
      titleSaved = (data && data.model) || "";
      renderTitleModels(titleSaved);
      setTitleStatus("");
    } catch (error) {
      setTitleStatus("无法读取标题设置：" + error.message, "error");
      throw error;
    }
  }

  async function saveTitleSettings(event) {
    event.preventDefault();
    const model = titleUI.select.value;
    if (!model) {
      setTitleStatus("请选择一个模型。", "error");
      titleUI.select.focus();
      return;
    }
    titleUI.submit.disabled = true;
    setTitleStatus("正在保存…", "loading");
    try {
      const data = await sourceRequest("/api/settings/title", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ model }),
      });
      titleSaved = (data && data.model) || model;
      renderTitleModels(titleSaved);
      setTitleStatus("已保存，之后新会话的首条消息会用它生成标题。", "success");
      announce("标题生成模型已更新");
    } catch (error) {
      setTitleStatus("保存失败：" + error.message, "error");
    } finally {
      titleUI.submit.disabled = false;
    }
  }

  /* ---------- 角色管理（设置 → 角色管理；GET /api/settings/roles） ----------
     内置角色可覆盖 / 重置；自定义角色可新建 / 编辑 / 归档 / 恢复。
     写入响应可能只有 {key}：不本地回显，统一重载管理列表与 /api/roles（新对话选择器）。 */
  const ROLE_PROMPT_FIELDS = [
    { key: "self_identity", label: "身份定义", hint: "角色是谁、名字与定位" },
    { key: "capability", label: "能力范围", hint: "角色能做什么、负责什么" },
    { key: "behavior", label: "行为准则", hint: "任务中的做法与流程" },
    { key: "chat_rules", label: "对话规则", hint: "表达风格与交互约定" },
    { key: "boundaries", label: "边界限制", hint: "不做什么、安全与拒绝边界" },
    { key: "output_format", label: "输出格式", hint: "回复结构与排版要求" },
  ];
  const ROLE_FLAG_LABELS = {
    needs_cwd: { name: "选择工作目录", desc: "新建对话前先挑选文件夹" },
    enable_visualization: { name: "可视化卡片", desc: "允许渲染交互式图表卡片" },
    enable_genui: { name: "GenUI 界面", desc: "允许生成动态界面组件" },
    enable_context_fold: { name: "上下文折叠", desc: "允许折叠旧回合的大体积输出" },
    enable_read_image: { name: "读取图片", desc: "允许查看本地与网络图片" },
    enable_image_generation: { name: "图片生成", desc: "允许调用图片生成能力" },
    enable_document_conversion: { name: "文档转换", desc: "允许把文档转换为 Markdown" },
    enable_browser: { name: "浏览器", desc: "允许浏览器自动化操作" },
    enable_subagent: { name: "子代理", desc: "允许委派子代理执行任务" },
  };
  // A running Flask worker can serve its cached pre-tabs template alongside new static assets.
  // Upgrade only that markup, retaining existing controls and their ids.
  if (!$('#roleTabs') && $('#rolesListTitle')) {
    const make = (tag, cls, id) => {
      const node = el(tag, cls);
      node.id = id;
      return node;
    };
    const search = (id, text) => {
      const node = make('input', 'role-search', id);
      node.type = 'search';
      node.placeholder = text;
      node.setAttribute('aria-label', text);
      return node;
    };
    const heading = $('#rolesListTitle').parentElement;
    heading.parentElement.removeAttribute('aria-labelledby');
    heading.parentElement.setAttribute('aria-label', '角色列表');
    heading.replaceWith(search('roleSearch', '搜索名称、描述或 ID'));
    const tabs = make('div', 'role-tabs', 'roleTabs');
    tabs.setAttribute('role', 'tablist');
    tabs.setAttribute('aria-label', '角色编辑');
    const basic = make('div', 'role-pane', 'roleBasicPane');
    const note = $('#roleEditorNote');
    note.before(tabs, basic);
    basic.append(note, $('#roleDisplayName').closest('.role-basic-grid'));
    $('#rolePromptSections').classList.add('role-pane');
    const tools = make('div', 'role-pane', 'roleToolPane');
    const flags = make('div', 'role-pane', 'roleFlagPane');
    const filters = el('div', 'role-filters');
    const stateSelect = make('select', '', 'roleToolFilter');
    stateSelect.setAttribute('aria-label', '工具状态');
    stateSelect.append(new Option('全部工具', 'all'), new Option('已启用', 'on'), new Option('未启用', 'off'));
    const category = make('select', '', 'roleToolCategory');
    category.setAttribute('aria-label', '工具分类');
    const empty = make('p', 'role-fieldset-hint', 'roleToolEmpty');
    empty.textContent = '没有匹配的工具';
    filters.append(search('roleToolSearch', '搜索工具名或调用名'), stateSelect, category, make('span', '', 'roleToolCount'));
    const toolGrid = $('#roleToolsBox'), flagGrid = $('#roleFlagsBox');
    toolGrid.closest('fieldset').replaceWith(tools);
    flagGrid.closest('fieldset').replaceWith(flags);
    tools.append(filters, empty, toolGrid);
    flags.append(flagGrid);
    const more = make('details', 'role-more', 'roleMore');
    const actions = el('div');
    actions.append($('#roleArchiveBtn'), $('#roleResetBtn'));
    more.append(el('summary', '', '更多'), actions);
    $('#roleCancelBtn').after(make('span', 'role-dirty', 'roleDirty'));
    $('#roleRestoreBtn').after(more);
  }
  const rolesUI = {
    badge: $("#rolesCountBadge"),
    list: $("#rolesList"),
    create: $("#roleCreateBtn"),
    form: $("#roleEditorForm"),
    title: $("#roleEditorTitle"),
    keyBadge: $("#roleEditorKey"),
    badges: $("#roleEditorBadges"),
    note: $("#roleEditorNote"),
    displayName: $("#roleDisplayName"),
    description: $("#roleDescription"),
    prompts: $("#rolePromptSections"),
    tools: $("#roleToolsBox"),
    flags: $("#roleFlagsBox"),
    status: $("#roleFormStatus"),
    save: $("#roleSaveBtn"),
    cancel: $("#roleCancelBtn"),
    archive: $("#roleArchiveBtn"),
    restore: $("#roleRestoreBtn"),
    reset: $("#roleResetBtn"),
  };
  let rolesCatalog = { roles: [], tools: [], default_flags: {} };
  let rolesSelectedKey = null; // 列表当前选中的角色 key
  let roleEditorKey = null;    // 正在编辑的角色 key；null = 新建
  let rolesBusy = false;       // 角色写入进行中（防重复提交）

  const ROLE_CARD_LIMIT = 1024 * 1024;
  const cardFile = el("input");
  cardFile.type = "file";
  cardFile.accept = ".nyrole";
  cardFile.hidden = true;
  const cardOpen = el("button", "hl-add", "导入 .nyrole");
  const cardExport = el('button', 'source-edit source-edit-group role-export', '导出 .nyrole');
  cardExport.title = '仅导出已保存的版本';
  const cardPanel = el("section", "roles-editor");
  const cardContent = el('div', 'role-card-content');
  const cardStatus = el("div", "source-form-status");
  cardStatus.setAttribute("role", "status");
  const cardActions = el("div", "role-editor-actions");
  const cardConfirm = el("button", "source-submit", "确认导入为新角色");
  const cardCancel = el("button", "source-edit source-edit-group", "取消导入");
  for (const button of [cardOpen, cardExport, cardConfirm, cardCancel]) button.type = "button";
  cardOpen.hidden = cardExport.hidden = cardPanel.hidden = true;
  rolesUI.create.after(cardOpen, cardFile);
  $('#roleDirty').after(cardExport);
  cardActions.append(cardConfirm, cardCancel);
  cardPanel.append(cardContent, cardStatus, cardActions);
  rolesUI.form.after(cardPanel);
  let previewCard = null;
  let catalogVersion = 0;

  function closeCardPreview() {
    previewCard = null;
    cardContent.replaceChildren();
    cardStatus.textContent = "";
    cardPanel.hidden = true;
    rolesUI.form.hidden = false;
  }

  function showCardPreview(role, card) {
    const title = el("h4", "", "导入预览（只读）");
    title.tabIndex = -1;
    cardContent.replaceChildren(title, el("p", "role-editor-note",
      "请核对来源、提示词及工具权限。确认后生成新 ID，不覆盖已有角色；当前未保存的编辑将丢失。"));
    const section = (label, value) => {
      const box = el("fieldset", "role-fieldset");
      const text = el("div", "", value || "（空）");
      text.style.whiteSpace = "pre-wrap";
      text.style.overflowWrap = "anywhere";
      box.append(el("legend", "", label), text);
      cardContent.appendChild(box);
    };
    section("显示名称", role.display_name);
    section("描述", role.description);
    section("授权工具", role.tools.map((id) => {
      const tool = rolesCatalog.tools.find((item) => item.id === id);
      return tool ? `${tool.display_name || tool.name || id} · ${id}` : `${id}（当前不可用）`;
    }).join("\n") || "无");
    section("功能开关", Object.entries(role.flags).map(([key, on]) =>
      `${ROLE_FLAG_LABELS[key]?.name || key} (${key})：${on ? "开" : "关"}`).join("\n"));
    for (const field of ROLE_PROMPT_FIELDS) section(field.label, role[field.key]);
    previewCard = card;
    rolesUI.form.hidden = true;
    cardPanel.hidden = false;
    title.focus();
  }

  function postRoleCard(action, card) {
    return sourceRequest("/api/settings/role-cards/" + action, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ card }),
    });
  }

  async function runCardAction(action) {
    if (rolesBusy || !rolesCatalog.cards_enabled) return;
    rolesBusy = true;
    const controls = [cardOpen, cardExport, cardCancel, cardConfirm, rolesUI.create];
    controls.forEach((button) => { button.disabled = true; });
    try {
      await action();
    } catch (error) {
      if (previewCard) cardStatus.textContent = "导入未确认成功，请先检查角色列表：" + error.message;
      else setRoleStatus("角色卡操作失败：" + error.message, "error");
    } finally {
      rolesBusy = false;
      controls.forEach((button) => { button.disabled = false; });
    }
  }

  cardOpen.addEventListener("click", () => {
    if (!rolesBusy && rolesCatalog.cards_enabled) cardFile.click();
  });
  cardFile.addEventListener("change", () => {
    const file = cardFile.files[0];
    cardFile.value = "";
    if (!file) return;
    return runCardAction(async () => {
      closeCardPreview();
      if (!/\.nyrole$/i.test(file.name) || !file.size || file.size > ROLE_CARD_LIMIT)
        throw new Error("请选择非空且不超过 1 MiB 的 .nyrole 文件。");
      setRoleStatus("正在校验角色卡…", "loading");
      const card = await new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(reader.result.split(",")[1]);
        reader.onerror = reader.onabort = () => reject(new Error("文件读取失败。"));
        reader.readAsDataURL(file);
      });
      const { role } = await postRoleCard("preview", card);
      setRoleStatus("");
      showCardPreview(role, card);
    });
  });
  cardCancel.addEventListener("click", () => {
    if (rolesBusy) return;
    closeCardPreview();
    cardOpen.focus();
  });
  cardConfirm.addEventListener("click", () => {
    if (!previewCard) return;
    return runCardAction(async () => {
      cardStatus.textContent = "正在导入…";
      const { key } = await postRoleCard("import", previewCard);
      closeCardPreview();
      try {
        await refreshRolesAfterWrite(key);
        setRoleStatus("已导入为新的自定义角色。", "success");
        announce("角色已导入");
      } catch (error) {
        setRoleStatus("角色已导入，请重新打开角色管理刷新列表，勿重复导入：" + error.message, "error");
      }
    });
  });
  cardExport.addEventListener("click", () => {
    const key = roleEditorKey;
    if (!key || previewCard) return;
    return runCardAction(async () => {
      setRoleStatus("正在导出…", "loading");
      const { card } = await sourceRequest("/api/settings/roles/" + encodeURIComponent(key) + "/export");
      if (!card || typeof card !== "string" || card.length > Math.ceil(ROLE_CARD_LIMIT / 3) * 4)
        throw new Error("导出数据无效或过大。");
      const raw = atob(card);
      if (!raw.length || raw.length > ROLE_CARD_LIMIT) throw new Error("导出文件为空或超过 1 MiB。");
      const bytes = Uint8Array.from(raw, (c) => c.charCodeAt(0));
      const link = el("a");
      link.download = key.replace(/[^a-zA-Z0-9_-]/g, "_") + ".nyrole";
      link.href = URL.createObjectURL(new Blob([bytes], { type: "application/octet-stream" }));
      try { link.click(); } finally { setTimeout(() => URL.revokeObjectURL(link.href), 30000); }
      setRoleStatus("已发起角色卡下载。", "success");
    });
  });
  function setRoleStatus(message, stateName = "") {
    rolesUI.status.classList.toggle("is-ok", stateName === "success");
    rolesUI.status.classList.toggle("is-loading", stateName === "loading");
    rolesUI.status.textContent = message || "";
  }

  function findCatalogRole(key) {
    return rolesCatalog.roles.find((r) => r.key === key) || null;
  }

  /* 内置在前、活跃自定义居中、归档垫底；同组内保持服务端顺序 */
  function sortedCatalogRoles() {
    const rank = (r) => (r.archived ? 2 : r.builtin ? 0 : 1);
    return rolesCatalog.roles.slice().sort((a, b) => rank(a) - rank(b));
  }

  function roleBadges(role) {
    const badges = [role.builtin
      ? { cls: "role-badge-builtin", text: "内置" }
      : { cls: "role-badge-custom", text: "自定义" }];
    if (role.overridden) badges.push({ cls: "role-badge-overridden", text: "已覆盖" });
    if (role.archived) badges.push({ cls: "role-badge-archived", text: "已归档" });
    return badges;
  }

  function renderRoleBadges(container, role) {
    container.textContent = "";
    roleBadges(role).forEach((b) => container.appendChild(el("span", "role-badge " + b.cls, b.text)));
  }

  const roleSearch = $('#roleSearch'), toolSearch = $('#roleToolSearch');
  const toolFilter = $('#roleToolFilter'), moreActions = $('#roleMore');
  roleSearch.addEventListener('input', renderRoleList);
  function renderRoleList() {
    const query = (roleSearch.value || '').trim().toLowerCase();
    const group = el('details', 'role-archives');
    group.open = !!query || !!rolesUI.list.querySelector('details[open]');
    rolesUI.list.textContent = "";
    const roles = sortedCatalogRoles();
    const archived = roles.filter((r) => r.archived).length;
    rolesUI.badge.textContent = `${roles.length} 个角色 · ${archived} 个已归档`;
    if (!roles.length) {
      rolesUI.list.appendChild(el("div", "source-list-empty", "还没有角色，点上方「新建角色」开始。"));
      return;
    }
    const matches = roles.filter(r => [r.display_name, r.key, r.description].join(' ').toLowerCase().includes(query));
    if (!matches.length) rolesUI.list.appendChild(el('p', 'source-list-empty', '没有匹配的角色'));
    const past = matches.filter(r => r.archived).length;
    if (past) group.appendChild(el('summary', '', `已归档 · ${past}`));
    matches.forEach((role) => {
      const active = role.key === rolesSelectedKey;
      const item = el("button", "role-item" + (role.archived ? " is-archived" : "") + (active ? " is-active" : ""));
      item.type = "button";
      item.dataset.key = role.key;
      item.setAttribute("aria-pressed", String(active));
      const head = el("span", "role-item-head");
      head.appendChild(el("span", "role-item-name", role.display_name || role.key));
      roleBadges(role).forEach((b) => head.appendChild(el("span", "role-badge " + b.cls, b.text)));
      item.appendChild(head);
      if (role.description) item.appendChild(el("span", "role-item-desc", role.description));
      item.title = role.key;
      item.addEventListener('click', () => {
        if (rolesBusy || (role.key === rolesSelectedKey && !previewCard)) return;
        if (allowRoleSwitch()) openRoleEditor(role.key);
      });
      (role.archived ? group : rolesUI.list).appendChild(item);
    });
    if (past) rolesUI.list.appendChild(group);
  }

  /* 选中态只改类名与 aria，不重建列表（避免 aria-live 重复播报整列） */
  function syncRoleListSelection() {
    rolesUI.list.querySelectorAll(".role-item").forEach((item) => {
      const active = item.dataset.key === rolesSelectedKey;
      item.classList.toggle("is-active", active);
      item.setAttribute("aria-pressed", String(active));
    });
  }

  // Both tab levels keep their panels mounted, including selection and unsaved inputs.
  function roleTabSet(bar, names, panels) {
    function select(index, focus = false) {
      panels.forEach((pane, i) => {
        pane.hidden = index !== i;
        buttons[i].tabIndex = pane.hidden ? -1 : 0;
        buttons[i].setAttribute('aria-selected', String(!pane.hidden));
      });
      if (focus) buttons[index].focus();
    }
    const buttons = names.map((name, i) => {
      const button = el('button', '', name);
      button.type = 'button';
      button.id = panels[i].id + 'Tab';
      button.setAttribute('role', 'tab');
      button.setAttribute('aria-controls', panels[i].id);
      panels[i].setAttribute('role', 'tabpanel');
      panels[i].setAttribute('aria-labelledby', button.id);
      button.addEventListener('click', () => select(i));
      button.addEventListener('keydown', e => {
        const n = names.length;
        const next = {Home: 0, End: n - 1, ArrowLeft: (i + n - 1) % n, ArrowRight: (i + 1) % n}[e.key];
        if (!Number.isInteger(next)) return;
        e.preventDefault();
        e.stopPropagation();
        select(next, true);
      });
      bar.appendChild(button);
      return button;
    });
    select(0);
    return {select, buttons};
  }
  const editorTabs = roleTabSet($('#roleTabs'), ['基本信息', '提示词', '可用工具', '功能开关'],
    [$('#roleBasicPane'), rolesUI.prompts, $('#roleToolPane'), $('#roleFlagPane')]);
  const dirtyHint = $('#roleDirty');
  let initialRoleDraft = '';
  function allowRoleSwitch() {
    return !dirtyHint.textContent || window.confirm('放弃当前角色未保存的更改？');
  }
  function resetEditorView() {
    editorTabs.select(0);
    rolesUI.form.querySelectorAll('.role-pane').forEach(pane => { pane.scrollTop = 0; });
    dirtyHint.textContent = '';
    initialRoleDraft = JSON.stringify(collectRolePayload());
  }
  rolesUI.form.addEventListener('input', event => {
    if (!event.target.name) return;
    dirtyHint.textContent = initialRoleDraft !== JSON.stringify(collectRolePayload()) ? '未保存' : '';
    setRoleStatus('');
  });
  rolesUI.displayName.addEventListener('invalid', () => editorTabs.select(0));
  moreActions.addEventListener('focusout', e => {
    if (!moreActions.contains(e.relatedTarget)) moreActions.open = false;
  });
  moreActions.addEventListener('keydown', e => {
    if (e.key !== 'Escape') return;
    e.stopPropagation();
    moreActions.open = false;
    moreActions.querySelector('summary').focus();
  });
  function buildRolePromptSections(role) {
    const bar = el('div', 'role-segments');
    bar.setAttribute('role', 'tablist');
    bar.setAttribute('aria-label', '提示词分段');
    rolesUI.prompts.replaceChildren(bar);
    const bodies = ROLE_PROMPT_FIELDS.map(field => {
      const body = el('div', 'role-prompt-body');
      body.id = 'rolePrompt_' + field.key;
      rolesUI.prompts.appendChild(body);
      return body;
    });
    const segments = roleTabSet(bar, ROLE_PROMPT_FIELDS.map(f => f.label), bodies);
    ROLE_PROMPT_FIELDS.forEach((field, index) => {
      const meta = el('div', 'role-prompt-meta');
      const counter = el('span');
      meta.append(el('span', '', field.hint), counter);
      const ta = el("textarea", "role-prompt-input");
      ta.name = field.key;
      ta.rows = 6;
      ta.value = (role && role[field.key]) || "";
      ta.placeholder = `填写角色的${field.label}设定…`;
      ta.setAttribute("aria-label", field.label + "提示词");
      const original = ta.value;
      ta.addEventListener('invalid', () => {
        editorTabs.select(1);
        segments.select(index);
      });
      function update() {
        const size = Array.from(ta.value).length;
        ta.setCustomValidity(size > 24000 ? '本段提示词不能超过 24000 字。' : '');
        counter.textContent = `${size} / 24000`;
        segments.buttons[index].classList.toggle('is-dirty', original !== ta.value);
      }
      update();
      ta.addEventListener('input', update);
      bodies[index].append(meta, ta);
    });
  }

  /* 工具开关：已有角色按 role.tools 原顺序渲染已选项（写回时保持选择与顺序），
     未选项目录顺序追加；目录中已不存在的已选工具保留占位，避免静默丢配置。 */
  const toolCategory = $('#roleToolCategory');
  function categoryOf(id) {
    if (/^(read_file|list_dir|glob|grep|file_info|write_file|edit_file|create_dir|copy_file|move_file|delete_file)$/.test(id)) return '文件操作';
    if (/^(shell_|http_|browser_)/.test(id)) return '终端与网络';
    if (/^(todo|schedule|simple_question|subagent|fold_context)$/.test(id)) return '协作与任务';
    if (/^(read_image|convert_to_markdown|visualize)$/.test(id)) return '内容处理';
    return '扩展与其他';
  }
  function filterRoleTools() {
    const query = (toolSearch.value || '').trim().toLowerCase();
    const labels = rolesUI.tools.querySelectorAll('label');
    let checked = 0, visible = 0;
    labels.forEach(label => {
      const on = label.querySelector('input').checked;
      if (on) checked++;
      label.hidden = !label.dataset.search.includes(query)
        || (!!toolCategory.value && label.dataset.category !== toolCategory.value)
        || (toolFilter.value === 'on' && !on) || (toolFilter.value === 'off' && on);
      if (!label.hidden) visible++;
    });
    $('#roleToolCount').textContent = `已选 ${checked} / ${labels.length}`;
    $('#roleToolEmpty').hidden = !!visible;
  }
  toolSearch.addEventListener('input', filterRoleTools);
  toolSearch.addEventListener('keydown', e => { if (e.key === 'Enter') e.preventDefault(); });
  toolFilter.addEventListener('change', filterRoleTools);
  toolCategory.addEventListener('change', filterRoleTools);
  rolesUI.tools.addEventListener('change', filterRoleTools);
  function buildRoleToolSwitches(role) {
    toolSearch.value = '';
    toolFilter.value = 'all';
    rolesUI.tools.textContent = "";
    const catalog = rolesCatalog.tools || [];
    const selected = (role && Array.isArray(role.tools)) ? role.tools : [];
    const ordered = [];
    selected.forEach((id) => {
      const tool = catalog.find((t) => t.id === id);
      if (tool && !ordered.includes(tool)) ordered.push(tool);
      else if (!tool && !ordered.some((t) => t.id === id)) ordered.push({ id, name: id, display_name: id + "（当前不可用）" });
    });
    catalog.forEach((tool) => { if (!ordered.includes(tool)) ordered.push(tool); });
    ordered.forEach((tool) => {
      const label = el("label", "role-switch");
      label.dataset.search = [tool.display_name, tool.id, tool.name].join(' ').toLowerCase();
      label.dataset.category = categoryOf(tool.id);
      const input = el('input');
      input.type = "checkbox";
      input.name = "tools";
      input.value = tool.id;
      input.checked = selected.includes(tool.id);
      label.appendChild(input);
      const body = el("span", "role-switch-body");
      body.appendChild(el("span", "role-switch-name", tool.display_name || tool.name || tool.id));
      body.appendChild(el("code", "role-switch-id", tool.id));
      label.appendChild(body);
      rolesUI.tools.appendChild(label);
    });
    const categories = new Set(ordered.map(tool => categoryOf(tool.id)));
    toolCategory.replaceChildren(...['', ...categories].map(value => {
      const option = el('option', '', value || '全部分类');
      option.value = value;
      return option;
    }));
    filterRoleTools();
  }

  function buildRoleFlagSwitches(role) {
    rolesUI.flags.textContent = "";
    const defaults = rolesCatalog.default_flags || {};
    const values = (role && role.flags) || {};
    Object.keys(defaults).forEach((key) => {
      const meta = ROLE_FLAG_LABELS[key] || { name: key, desc: "" };
      const label = el("label", "role-switch");
      const input = el("input");
      input.type = "checkbox";
      input.setAttribute('role', 'switch');
      input.name = 'flags';
      input.value = key;
      input.checked = values[key] !== undefined ? !!values[key] : !!defaults[key];
      label.appendChild(input);
      const body = el("span", "role-switch-body");
      body.appendChild(el("span", "role-switch-name", meta.name));
      if (meta.desc) body.appendChild(el("span", "role-switch-desc", meta.desc));
      label.appendChild(body);
      rolesUI.flags.appendChild(label);
    });
  }

  /* 按角色状态同步操作按钮与只读态：归档只读（仅可恢复）；内置不可归档；
     重置仅对已覆盖的内置角色开放。 */
  function syncRoleEditorActions(role) {
    closeCardPreview();
    cardExport.hidden = !rolesCatalog.cards_enabled || !role;
    const creating = roleEditorKey === null;
    const archived = !!(role && role.archived);
    const builtin = !!(role && role.builtin);
    rolesUI.save.hidden = archived;
    rolesUI.save.textContent = creating ? "创建角色" : "保存更改";
    rolesUI.cancel.hidden = archived;
    rolesUI.archive.hidden = creating || !role || builtin || archived;
    rolesUI.restore.hidden = !archived;
    rolesUI.reset.hidden = creating || !builtin || !(role && role.overridden);
    moreActions.open = false;
    moreActions.hidden = rolesUI.archive.hidden && rolesUI.reset.hidden;
    rolesUI.form.querySelectorAll('input[name], textarea').forEach(node => { node.disabled = archived; });
    rolesUI.save.disabled = archived;
    rolesUI.cancel.disabled = archived;
  }

  function openRoleEditor(key) {
    const role = findCatalogRole(key);
    if (!role) return;
    rolesSelectedKey = key;
    roleEditorKey = key;
    rolesUI.title.textContent = role.display_name || role.key;
    rolesUI.keyBadge.textContent = role.key;
    renderRoleBadges(rolesUI.badges, role);
    rolesUI.note.textContent = role.archived
      ? "该角色已归档，内容为只读；历史会话仍可使用。点「恢复角色」重新启用。"
      : role.builtin
        ? (role.overridden
          ? "内置角色已被自定义设定覆盖：保存更新覆盖内容，「重置为出厂设定」丢弃覆盖。"
          : "内置角色：保存后将以下方内容覆盖出厂设定，可随时重置。")
        : "自定义角色：保存后立即生效；归档后不再能新建对话，历史会话不受影响。";
    rolesUI.displayName.value = role.display_name || "";
    rolesUI.description.value = role.description || "";
    buildRolePromptSections(role);
    buildRoleToolSwitches(role);
    buildRoleFlagSwitches(role);
    syncRoleEditorActions(role);
    resetEditorView();
    setRoleStatus('');
    syncRoleListSelection();
  }

  function startRoleCreate() {
    rolesSelectedKey = null;
    roleEditorKey = null;
    rolesUI.title.textContent = "新建角色";
    rolesUI.keyBadge.textContent = "保存后由服务端生成 key";
    rolesUI.badges.textContent = "";
    rolesUI.note.textContent = "填写名称与各段提示词，勾选工具和功能开关，然后点「创建角色」。";
    rolesUI.displayName.value = "";
    rolesUI.description.value = "";
    buildRolePromptSections(null);
    buildRoleToolSwitches(null);
    buildRoleFlagSwitches(null);
    syncRoleEditorActions(null);
    resetEditorView();
    setRoleStatus('');
    syncRoleListSelection();
  }

  async function loadRoleCatalog(showLoading = false) {
    if (showLoading && rolesBusy) return rolesCatalog;
    const version = ++catalogVersion;
    rolesCatalog.cards_enabled = false;
    cardOpen.hidden = cardExport.hidden = true;
    closeCardPreview();
    if (showLoading) {
      rolesUI.badge.textContent = "读取中…";
      rolesUI.list.replaceChildren(el("div", "source-list-empty is-loading", "正在读取角色列表…"));
    }
    try {
      const data = await sourceRequest("/api/settings/roles");
      if (version !== catalogVersion) return rolesCatalog;
      rolesCatalog = {
        cards_enabled: data?.cards_enabled === true,
        roles: (data && data.roles) || [],
        tools: (data && data.tools) || [],
        default_flags: (data && data.default_flags) || {},
      };
      cardOpen.hidden = !rolesCatalog.cards_enabled;
      renderRoleList();
      // 保留当前编辑 / 选中项；失效时退回第一个角色
      const keep = (roleEditorKey && findCatalogRole(roleEditorKey)) ? roleEditorKey
        : (rolesSelectedKey && findCatalogRole(rolesSelectedKey)) ? rolesSelectedKey : null;
      if (keep) openRoleEditor(keep);
      else if (rolesCatalog.roles.length) openRoleEditor(sortedCatalogRoles()[0].key);
      else startRoleCreate();
      return rolesCatalog;
    } catch (error) {
      if (version !== catalogVersion) return rolesCatalog;
      rolesUI.badge.textContent = "读取失败";
      rolesUI.list.replaceChildren(el("div", "source-list-empty is-error", "无法读取角色列表：" + error.message));
      setRoleStatus("无法读取角色列表：" + error.message, "error");
      throw error;
    }
  }

  /* 写入后刷新 /api/roles 与新对话选择器；正在进行的会话不打扰，只更新右栏详情 */
  async function refreshRolePicker() {
    try {
      const data = await sourceRequest("/api/roles");
      state.roles = data.roles || {};
      state.roleKeys = Object.keys(state.roles);
      if (!state.convId && els.emptyState.querySelector(".pick-manage")) renderPickerRoles();
      renderAgentRail();
    } catch (_) { /* 静默：下次打开时自然校正 */ }
  }

  async function refreshRolesAfterWrite(preferKey) {
    await loadRoleCatalog(false);
    if (preferKey && findCatalogRole(preferKey)) openRoleEditor(preferKey);
    await refreshRolePicker();
  }

  function collectRolePayload() {
    const payload = {
      display_name: rolesUI.displayName.value.trim(),
      description: rolesUI.description.value.trim(),
      tools: Array.from(rolesUI.tools.querySelectorAll('input[name="tools"]:checked')).map((i) => i.value),
      flags: {},
    };
    ROLE_PROMPT_FIELDS.forEach((field) => {
      const ta = rolesUI.prompts.querySelector(`textarea[name="${field.key}"]`);
      payload[field.key] = ta ? ta.value : "";
    });
    rolesUI.flags.querySelectorAll('input[name="flags"]').forEach((i) => { payload.flags[i.value] = i.checked; });
    return payload;
  }

  async function submitRoleEditor(event) {
    event.preventDefault();
    if (rolesBusy || previewCard) return;
    const editing = roleEditorKey !== null ? findCatalogRole(roleEditorKey) : null;
    if (roleEditorKey !== null && (!editing || editing.archived)) return;
    if (!rolesUI.form.reportValidity()) return;
    const payload = collectRolePayload();
    if (!payload.display_name) {
      setRoleStatus("请填写角色显示名称。", "error");
      editorTabs.select(0);
      rolesUI.displayName.focus();
      return;
    }
    const creating = roleEditorKey === null;
    const url = creating ? "/api/settings/roles"
      : "/api/settings/roles/" + encodeURIComponent(roleEditorKey);
    const busyControls = Array.from(rolesUI.form.querySelectorAll("button, input, textarea"))
      .filter((node) => !node.disabled);
    busyControls.forEach((node) => { node.disabled = true; });
    rolesBusy = true;
    rolesUI.form.setAttribute("aria-busy", "true");
    setRoleStatus(creating ? "正在创建角色…" : "正在保存更改…", "loading");
    try {
      const data = await sourceRequest(url, {
        method: creating ? "POST" : "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const savedKey = (data && data.key) || roleEditorKey;
      await refreshRolesAfterWrite(savedKey);
      setRoleStatus(creating ? "角色已创建，可在新对话中选择。" : "已保存，从下一次请求起生效。", "success");
      announce(creating ? "角色已创建" : "角色已保存");
    } catch (error) {
      setRoleStatus("保存失败：" + error.message, "error");
    } finally {
      rolesBusy = false;
      rolesUI.form.removeAttribute("aria-busy");
      busyControls.forEach((node) => { if (node.isConnected) node.disabled = false; });
      syncRoleEditorActions(roleEditorKey === null ? null : findCatalogRole(roleEditorKey));
    }
  }

  /* 归档 / 恢复 / 重置：归档与重置需确认；完成后重载列表与选择器 */
  async function roleLifecycleAction(action) {
    const role = findCatalogRole(roleEditorKey);
    if (!role || rolesBusy) return;
    const name = role.display_name || role.key;
    if (action === "archive") {
      if (!window.confirm(`归档角色「${name}」？\n归档后不能再用它开始新对话；已有历史会话仍可查看与继续。`)) return;
    } else if (action === "reset") {
      if (!window.confirm(`重置内置角色「${name}」为出厂设定？\n你覆盖的提示词、工具与开关设置将被丢弃。`)) return;
    }
    const url = "/api/settings/roles/" + encodeURIComponent(role.key)
      + (action === "restore" ? "/restore" : action === "reset" ? "/reset" : "");
    const controls = [rolesUI.save, rolesUI.cancel, rolesUI.archive, rolesUI.restore, rolesUI.reset];
    controls.forEach((button) => { button.disabled = true; });
    rolesBusy = true;
    setRoleStatus(action === "archive" ? "正在归档…" : action === "restore" ? "正在恢复…" : "正在重置…", "loading");
    try {
      await sourceRequest(url, { method: action === "archive" ? "DELETE" : "POST" });
      await refreshRolesAfterWrite(role.key);
      const message = action === "archive" ? `角色「${name}」已归档，历史会话不受影响。`
        : action === "restore" ? `角色「${name}」已恢复，可在新对话中选择。`
        : `内置角色「${name}」已重置为出厂设定。`;
      setRoleStatus(message, "success");
      announce(message);
    } catch (error) {
      setRoleStatus("操作失败：" + error.message, "error");
    } finally {
      rolesBusy = false;
      controls.forEach((button) => { button.disabled = false; });
      syncRoleEditorActions(findCatalogRole(roleEditorKey));
    }
  }

  function cancelRoleEdit() {
    if (rolesBusy) return;
    const fallback = rolesSelectedKey || (sortedCatalogRoles()[0] || {}).key;
    if (fallback) openRoleEditor(fallback);
    else startRoleCreate();
  }

  /* ---------- 权限管理：工具授权放行机制（全局设置） ---------- */

  function setPermStatus(message, stateName = "") {
    permUI.status.classList.toggle("is-ok", stateName === "success");
    permUI.status.classList.toggle("is-loading", stateName === "loading");
    permUI.status.textContent = message || "";
  }

  function currentPermMode() {
    const checked = permUI.form.querySelector('input[name="permMode"]:checked');
    return (checked && checked.value) || "ask";
  }

  /* 审批模型下拉：按供应商（连接源）分组列出全部模型；Chat Completions 与 Responses 均可 */
  function renderPermModels(selected) {
    const usable = state.models;
    permUI.modelSel.textContent = "";
    const placeholder = el("option", "", usable.length ? "请选择审批模型…" : "还没有可用模型，请先添加模型源");
    placeholder.value = "";
    permUI.modelSel.appendChild(placeholder);
    const groups = new Map();
    usable.forEach((m) => {
      const key = m.source_id != null ? "s" + m.source_id : "p:" + (m.provider || "");
      if (!groups.has(key)) groups.set(key, { name: m.source_name || m.provider || "未分组", items: [] });
      groups.get(key).items.push(m);
    });
    groups.forEach((group) => {
      const optgroup = document.createElement("optgroup");
      optgroup.label = group.name;
      group.items.forEach((m) => {
        const proto = m.api_type === "responses" ? "Responses" : "Chat";
        const opt = el("option", "", `${m.display_name || m.id}（${m.id}） · ${proto}`);
        opt.value = m.id;
        optgroup.appendChild(opt);
      });
      permUI.modelSel.appendChild(optgroup);
    });
    // 已保存的模型若已被删除，仍保留一条占位项以免静默丢配置
    if (selected && !usable.some((m) => m.id === selected)) {
      const stale = el("option", "", `${selected}（当前不可用）`);
      stale.value = selected;
      permUI.modelSel.appendChild(stale);
    }
    permUI.modelSel.value = selected || "";
  }

  /* 模式切换时同步审批模型下拉的可用性与徽章文案 */
  function syncPermForm() {
    const mode = currentPermMode();
    const needModel = mode === "auto";
    permUI.modelField.classList.toggle("is-active", needModel);
    permUI.modelSel.disabled = !needModel;
    permUI.badge.textContent = "当前：" + (PERM_LABELS[mode] || mode);
    permUI.badge.classList.toggle("is-danger", mode === "allow_all");
  }

  async function loadPermission() {
    setPermStatus("正在读取权限设置…", "loading");
    try {
      if (!state.models.length) await loadModels().catch(() => {});
      const data = await sourceRequest("/api/settings/permission");
      const mode = (data && data.mode) || "ask";
      const radio = permUI.form.querySelector(`input[name="permMode"][value="${mode}"]`);
      if (radio) radio.checked = true;
      renderPermModels((data && data.approval_model) || "");
      syncPermForm();
      setPermStatus("");
      return data;
    } catch (error) {
      setPermStatus("无法读取权限设置：" + error.message, "error");
      throw error;
    }
  }

  async function savePermission(event) {
    event.preventDefault();
    const mode = currentPermMode();
    const approvalModel = permUI.modelSel.value || "";
    if (mode === "auto" && !approvalModel) {
      setPermStatus("自动批准模式必须选择权限审批模型。", "error");
      permUI.modelSel.focus();
      return;
    }
    if (mode === "allow_all") {
      const ok = window.confirm(
        "确认开启「完全放行」？\n\n" +
        "Agent 将无需你的任何确认，直接执行命令、删除文件、发送 HTTP 请求等不可逆操作。\n" +
        "请仅在完全信任当前任务时开启。",
      );
      if (!ok) return;
    }
    permUI.submit.disabled = true;
    setPermStatus("正在保存…", "loading");
    try {
      const data = await sourceRequest("/api/settings/permission", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ mode, approval_model: approvalModel }),
      });
      renderPermModels((data && data.approval_model) || "");
      syncPermForm();
      setPermStatus("已保存，立即对下一次授权请求生效。", "success");
      announce("权限授予机制已更新为 " + (PERM_LABELS[mode] || mode));
    } catch (error) {
      setPermStatus("保存失败：" + error.message, "error");
    } finally {
      permUI.submit.disabled = false;
    }
  }

  /* ---------- 思维链关键词高亮 ----------
     规则：[{ color: "#rrggbb", keywords: [...] }]，一种颜色对应多个关键词，纯文本匹配
     （不区分大小写；纯英文数字词做词边界判断，bug 不会命中 debugging）。
     只在分点收束 / 回放渲染完成后着色，流式裸文本阶段不处理（关键词可能被拆在两个 delta 间）。 */
  const HL_PRESETS = [
    { name: "珊瑚红", color: "#e5707a" },
    { name: "蜜桃橙", color: "#f0a060" },
    { name: "奶油黄", color: "#d9a520" }, // 纯文字着色，比背景色方案略深以保证可读
    { name: "薄荷绿", color: "#4fae8f" },
    { name: "天空蓝", color: "#6a9fd8" },
    { name: "薰衣紫", color: "#a98bd8" },
    { name: "樱花粉", color: "#f08cb4" },
    { name: "可可棕", color: "#a68a6a" },
  ];
  const HL_DEFAULT_LIMITS = { max_groups: 12, max_keywords: 50, max_keyword_len: 40 };
  const hlUI = {
    form: $("#hlForm"),
    groups: $("#hlGroups"),
    add: $("#hlAddGroup"),
    badge: $("#hlCountBadge"),
    submit: $("#hlSubmit"),
    status: $("#hlFormStatus"),
  };
  let hlRules = [];
  let hlLimits = HL_DEFAULT_LIMITS;
  let hlMatcher = null; // { re, colors: Map(小写关键词 → 颜色) }；无规则时为 null

  function buildHlMatcher(rules) {
    const colors = new Map();
    (rules || []).forEach((rule) => {
      (rule.keywords || []).forEach((kw) => {
        const key = String(kw).trim().toLowerCase();
        if (key && !colors.has(key)) colors.set(key, rule.color); // 靠前的组优先
      });
    });
    if (!colors.size) return null;
    const pattern = Array.from(colors.keys())
      .sort((a, b) => b.length - a.length) // 长词优先，避免被短词截断
      .map((w) => w.replace(/[.*+?^${}()|[\]\\\/]/g, "\\$&")) // u 标志下不能转义 "-"
      .join("|");
    return { re: new RegExp(pattern, "giu"), colors };
  }

  function setHlRules(rules) {
    hlRules = Array.isArray(rules) ? rules : [];
    hlMatcher = buildHlMatcher(hlRules);
  }

  const HL_WORD_CH = /[A-Za-z0-9_]/;

  function clearHighlights(root) {
    const marks = root.querySelectorAll("mark.kw");
    if (!marks.length) return;
    marks.forEach((mark) => mark.replaceWith(document.createTextNode(mark.textContent)));
    root.normalize();
  }

  /* 遍历 root 内文本节点，把命中的关键词包成 <mark class="kw">。幂等：已有 mark 内部不再处理。 */
  function highlightKeywords(root) {
    if (!hlMatcher || !root) return;
    const { re, colors } = hlMatcher;
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
      acceptNode(node) {
        if (!node.nodeValue || !node.nodeValue.trim()) return NodeFilter.FILTER_REJECT;
        const parent = node.parentElement;
        // 公式（KaTeX 排版树）不着色：拆开其文本节点会破坏公式布局。
        return parent && parent.closest("mark.kw, .nya-math, .katex")
          ? NodeFilter.FILTER_REJECT
          : NodeFilter.FILTER_ACCEPT;
      },
    });
    const nodes = [];
    while (walker.nextNode()) nodes.push(walker.currentNode);
    nodes.forEach((node) => {
      const text = node.nodeValue;
      let last = 0;
      let frag = null;
      re.lastIndex = 0;
      let m;
      while ((m = re.exec(text))) {
        const word = m[0];
        const start = m.index;
        const end = start + word.length;
        const wordLeft = HL_WORD_CH.test(word[0]) && start > 0 && HL_WORD_CH.test(text[start - 1]);
        const wordRight = HL_WORD_CH.test(word[word.length - 1]) && end < text.length && HL_WORD_CH.test(text[end]);
        if (wordLeft || wordRight) { re.lastIndex = start + 1; continue; }
        const color = colors.get(word.toLowerCase());
        if (!color) continue;
        if (!frag) frag = document.createDocumentFragment();
        if (start > last) frag.appendChild(document.createTextNode(text.slice(last, start)));
        const mark = document.createElement("mark");
        mark.className = "kw";
        mark.style.setProperty("--kw", color);
        mark.textContent = word;
        frag.appendChild(mark);
        last = end;
      }
      if (!frag) return;
      if (last < text.length) frag.appendChild(document.createTextNode(text.slice(last)));
      node.replaceWith(frag);
    });
  }

  /* 轨迹分点的最终渲染：Markdown → 关键词着色（摘要 / 深度思考共用） */
  function renderTraceBody(body, text) {
    body.textContent = "";
    renderContent(body, text);
    highlightKeywords(body);
  }

  /* 规则变更后，对页面上已落地的轨迹重新着色；仍在流式输出的裸文本分点跳过 */
  function rehighlightTraces() {
    document.querySelectorAll(".reasoning-summary-text").forEach((body) => {
      const streaming = !!body.closest(".reasoning-summary.live") && !body.classList.contains("rendered");
      if (streaming) return;
      clearHighlights(body);
      highlightKeywords(body);
    });
  }

  function setHlStatus(message, stateName = "") {
    hlUI.status.classList.toggle("is-ok", stateName === "success");
    hlUI.status.classList.toggle("is-loading", stateName === "loading");
    hlUI.status.textContent = message || "";
  }

  function updateHlBadge() {
    const groups = hlUI.groups.querySelectorAll(".hl-group").length;
    let words = 0;
    hlUI.groups.querySelectorAll(".hl-keywords").forEach((ta) => { words += parseHlKeywords(ta.value).length; });
    hlUI.badge.textContent = groups ? `${groups} 组 · ${words} 个关键词` : "未配置";
    hlUI.add.disabled = groups >= (hlLimits.max_groups || HL_DEFAULT_LIMITS.max_groups);
  }

  function parseHlKeywords(raw) {
    return String(raw || "").split(/[,，、;；\n]+/).map((s) => s.trim()).filter(Boolean);
  }

  function setHlGroupColor(row, color) {
    row.dataset.color = color;
    row.style.setProperty("--hl-color", color);
    row.querySelectorAll(".hl-swatch").forEach((sw) => {
      sw.setAttribute("aria-checked", String(sw.dataset.color === color));
    });
    const picker = row.querySelector(".hl-picker");
    if (picker) picker.value = color;
  }

  function addHlGroup(rule, focus = false) {
    const used = new Set(Array.from(hlUI.groups.querySelectorAll(".hl-group")).map((r) => r.dataset.color));
    const color = (rule && rule.color)
      || (HL_PRESETS.find((p) => !used.has(p.color)) || HL_PRESETS[0]).color;
    const row = el("div", "hl-group");

    const head = el("div", "hl-group-head");
    const swatches = el("div", "hl-swatches");
    swatches.setAttribute("role", "radiogroup");
    swatches.setAttribute("aria-label", "预设颜色");
    HL_PRESETS.forEach((preset) => {
      const sw = el("button", "hl-swatch");
      sw.type = "button";
      sw.dataset.color = preset.color;
      sw.title = preset.name;
      sw.setAttribute("role", "radio");
      sw.setAttribute("aria-label", preset.name);
      sw.style.setProperty("--sw", preset.color);
      sw.addEventListener("click", () => setHlGroupColor(row, preset.color));
      swatches.appendChild(sw);
    });
    const custom = el("label", "hl-custom");
    custom.title = "自定义颜色";
    custom.appendChild(el("span", "", "自定义"));
    const picker = el("input", "hl-picker");
    picker.type = "color";
    picker.setAttribute("aria-label", "自定义颜色");
    picker.addEventListener("input", () => setHlGroupColor(row, picker.value.toLowerCase()));
    custom.appendChild(picker);
    const remove = el("button", "source-delete source-delete-group hl-del", "删除分组");
    remove.type = "button";
    remove.addEventListener("click", () => {
      row.remove();
      updateHlBadge();
      setHlStatus("");
    });
    head.append(swatches, custom, remove);

    const area = el("textarea", "hl-keywords");
    area.rows = 2;
    area.spellcheck = false;
    area.placeholder = "关键词，用逗号或换行分隔，例如：错误, 失败, error";
    area.setAttribute("aria-label", "该颜色的关键词");
    area.value = ((rule && rule.keywords) || []).join(", ");
    area.addEventListener("input", () => { updateHlBadge(); setHlStatus(""); });

    row.append(head, area);
    hlUI.groups.appendChild(row);
    setHlGroupColor(row, color);
    updateHlBadge();
    if (focus) area.focus();
    return row;
  }

  function renderHlGroups(rules) {
    hlUI.groups.textContent = "";
    (rules || []).forEach((rule) => addHlGroup(rule));
    updateHlBadge();
  }

  function collectHlRules() {
    return Array.from(hlUI.groups.querySelectorAll(".hl-group")).map((row) => ({
      color: row.dataset.color,
      keywords: parseHlKeywords(row.querySelector(".hl-keywords").value),
    })).filter((rule) => rule.keywords.length);
  }

  async function loadHighlight() {
    const data = await sourceRequest("/api/settings/highlight");
    hlLimits = (data && data.limits) || HL_DEFAULT_LIMITS;
    setHlRules(data && data.rules);
    return data;
  }

  async function openHighlightPanel() {
    setHlStatus("正在读取高亮设置…", "loading");
    try {
      await loadHighlight();
      renderHlGroups(hlRules);
      setHlStatus("");
    } catch (error) {
      setHlStatus("无法读取高亮设置：" + error.message, "error");
      throw error;
    }
  }

  async function saveHighlight(event) {
    event.preventDefault();
    const rules = collectHlRules();
    hlUI.submit.disabled = true;
    setHlStatus("正在保存…", "loading");
    try {
      const data = await sourceRequest("/api/settings/highlight", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ rules }),
      });
      setHlRules(data && data.rules);
      renderHlGroups(hlRules); // 回显服务端归一化结果（去重 / 去空组）
      rehighlightTraces();
      setHlStatus("已保存，已显示的思考内容已重新着色。", "success");
      announce("思维链关键词高亮已更新");
    } catch (error) {
      setHlStatus("保存失败：" + error.message, "error");
    } finally {
      hlUI.submit.disabled = false;
    }
  }

  /* ---------- 子代理模型列表（GET / PUT /api/settings/subagent） ----------
     每行：模型（按连接源分组）+ 推理强度（默认沿用主代理）+ 适用说明。
     整个列表与说明写入主模型系统提示词，主模型据此为 read / work 子代理挑选模型；
     fork 子代理固定沿用主模型与强度（继承上下文的缓存才能命中），不受本列表影响。 */
  const SA_DEFAULT_LIMITS = { max_models: 12, max_note_len: 500 };
  const saUI = {
    form: $("#saForm"),
    rows: $("#saRows"),
    add: $("#saAddRow"),
    badge: $("#saCountBadge"),
    submit: $("#saSubmit"),
    status: $("#saFormStatus"),
  };
  let saLimits = SA_DEFAULT_LIMITS;
  const nativeEfforts = EFFORT_STEPS.map((s) => s.key).filter((key) => key !== "persistent");
  let saEfforts = nativeEfforts;

  function setSaStatus(message, stateName = "") {
    saUI.status.classList.toggle("is-ok", stateName === "success");
    saUI.status.classList.toggle("is-loading", stateName === "loading");
    saUI.status.textContent = message || "";
  }

  function saRowsList() {
    return Array.from(saUI.rows.querySelectorAll(".sa-row"));
  }

  function updateSaBadge() {
    const rows = saRowsList();
    saUI.badge.textContent = rows.length ? `${rows.length} 个模型` : "未配置";
    saUI.add.disabled = rows.length >= (saLimits.max_models || SA_DEFAULT_LIMITS.max_models);
    rows.forEach((row, index) => {
      row.querySelector(".sa-up").disabled = index === 0;
      row.querySelector(".sa-down").disabled = index === rows.length - 1;
    });
  }

  /* 模型下拉：与权限审批模型一致，按连接源分组；已保存但模型源被删除的条目保留占位 */
  function fillSaModelSelect(select, selected) {
    select.textContent = "";
    const placeholder = el("option", "", state.models.length ? "请选择模型…" : "还没有可用模型，请先添加模型源");
    placeholder.value = "";
    select.appendChild(placeholder);
    const groups = new Map();
    state.models.forEach((m) => {
      const key = m.source_id != null ? "s" + m.source_id : "p:" + (m.provider || "");
      if (!groups.has(key)) groups.set(key, { name: m.source_name || m.provider || "未分组", items: [] });
      groups.get(key).items.push(m);
    });
    groups.forEach((group) => {
      const optgroup = document.createElement("optgroup");
      optgroup.label = group.name;
      group.items.forEach((m) => {
        const opt = el("option", "", `${m.display_name || m.id}（${m.id}）`);
        opt.value = m.id;
        optgroup.appendChild(opt);
      });
      select.appendChild(optgroup);
    });
    if (selected && !state.models.some((m) => m.id === selected)) {
      const stale = el("option", "", `${selected}（当前不可用，不会展示给主模型）`);
      stale.value = selected;
      select.appendChild(stale);
    }
    select.value = selected || "";
  }

  function fillSaEffortSelect(select, selected) {
    select.textContent = "";
    const inherit = el("option", "", "沿用主代理强度");
    inherit.value = "";
    select.appendChild(inherit);
    saEfforts.forEach((key) => {
      const index = EFFORT_STEPS.findIndex((step) => step.key === key);
      const opt = el("option", "", index >= 0 ? effortFull(index + 1) : key);
      opt.value = key;
      select.appendChild(opt);
    });
    selected = storedEffort(selected);
    select.value = selected && saEfforts.includes(selected) ? selected : "";
  }

  let lastSubagentEffortTheme = document.documentElement.dataset.theme;
  window.addEventListener("nyali:personalization", () => {
    const theme = document.documentElement.dataset.theme;
    if (theme === lastSubagentEffortTheme) return;
    lastSubagentEffortTheme = theme;
    saUI.rows.querySelectorAll(".sa-effort").forEach((select) => {
      Array.from(select.options).forEach((option) => {
        const index = EFFORT_STEPS.findIndex((step) => step.key === option.value);
        if (index >= 0) option.textContent = effortFull(index + 1);
      });
    });
    WB.subagent.refreshEffortLabels(els.thread, subagentEffortName);
    (state.segments || []).forEach((segment) => {
      if (!segment.mounted) segment.els.forEach((node) => WB.subagent.refreshEffortLabels(node, subagentEffortName));
    });
    state.subagentResumeCards?.forEach(({ card }) => WB.subagent.refreshEffortLabels(card, subagentEffortName));
  });

  function addSaRow(entry, focus = false) {
    const row = el("div", "sa-row");
    const head = el("div", "sa-row-head");

    const modelField = el("label", "sa-field sa-field-model");
    modelField.appendChild(el("span", "", "模型"));
    const modelSel = el("select", "sa-model");
    fillSaModelSelect(modelSel, entry && entry.model);
    modelField.appendChild(modelSel);

    const effortField = el("label", "sa-field sa-field-effort");
    effortField.appendChild(el("span", "", "推理强度"));
    const effortSel = el("select", "sa-effort");
    fillSaEffortSelect(effortSel, entry && entry.effort);
    effortField.appendChild(effortSel);

    const actions = el("div", "sa-row-actions");
    const up = el("button", "sa-move sa-up", "↑");
    up.type = "button";
    up.setAttribute("aria-label", "上移");
    up.addEventListener("click", () => {
      const prev = row.previousElementSibling;
      if (prev) saUI.rows.insertBefore(row, prev);
      updateSaBadge();
      setSaStatus("");
    });
    const down = el("button", "sa-move sa-down", "↓");
    down.type = "button";
    down.setAttribute("aria-label", "下移");
    down.addEventListener("click", () => {
      const next = row.nextElementSibling;
      if (next) saUI.rows.insertBefore(next, row);
      updateSaBadge();
      setSaStatus("");
    });
    const remove = el("button", "source-delete source-delete-group sa-del", "删除");
    remove.type = "button";
    remove.addEventListener("click", () => {
      row.remove();
      updateSaBadge();
      setSaStatus("");
    });
    actions.append(up, down, remove);
    head.append(modelField, effortField, actions);

    const note = el("textarea", "sa-note");
    note.rows = 2;
    note.maxLength = saLimits.max_note_len || SA_DEFAULT_LIMITS.max_note_len;
    note.placeholder = "适用说明（主模型据此选择），例如：当仅为简单的探索任务，使用此模型";
    note.setAttribute("aria-label", "该模型的适用说明");
    note.value = (entry && entry.note) || "";

    [modelSel, effortSel, note].forEach((control) => {
      control.addEventListener("input", () => setSaStatus(""));
    });
    row.append(head, note);
    saUI.rows.appendChild(row);
    updateSaBadge();
    if (focus) modelSel.focus();
    return row;
  }

  function renderSaRows(models) {
    saUI.rows.textContent = "";
    (models || []).forEach((entry) => addSaRow(entry));
    updateSaBadge();
  }

  function collectSaModels() {
    return saRowsList().map((row) => ({
      model: row.querySelector(".sa-model").value,
      effort: row.querySelector(".sa-effort").value || null,
      note: row.querySelector(".sa-note").value.trim(),
    }));
  }

  async function openSubagentPanel() {
    setSaStatus("正在读取子代理设置…", "loading");
    try {
      if (!state.models.length) await loadModels().catch(() => {});
      const data = await sourceRequest("/api/settings/subagent");
      saLimits = (data && data.limits) || SA_DEFAULT_LIMITS;
      saEfforts = Array.isArray(data?.efforts) && data.efforts.length
        ? data.efforts.filter((key) => nativeEfforts.includes(key)) : nativeEfforts;
      renderSaRows((data && data.models) || []);
      setSaStatus("");
      return data;
    } catch (error) {
      setSaStatus("无法读取子代理设置：" + error.message, "error");
      throw error;
    }
  }

  async function saveSubagent(event) {
    event.preventDefault();
    const rows = saRowsList();
    const models = collectSaModels();
    const seen = new Set();
    for (let i = 0; i < models.length; i++) {
      if (!models[i].model) {
        setSaStatus(`第 ${i + 1} 行还没有选择模型。`, "error");
        rows[i].querySelector(".sa-model").focus();
        return;
      }
      if (!models[i].note) {
        setSaStatus(`第 ${i + 1} 行需要填写适用说明——它是主模型选择子代理模型的依据。`, "error");
        rows[i].querySelector(".sa-note").focus();
        return;
      }
      if (seen.has(models[i].model)) {
        setSaStatus(`模型 ${models[i].model} 重复出现，每个模型只能配置一条说明。`, "error");
        rows[i].querySelector(".sa-model").focus();
        return;
      }
      seen.add(models[i].model);
    }
    saUI.submit.disabled = true;
    setSaStatus("正在保存…", "loading");
    try {
      const data = await sourceRequest("/api/settings/subagent", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ models }),
      });
      renderSaRows((data && data.models) || []); // 回显服务端归一化结果
      setSaStatus("已保存，从下一次请求起主模型即可按说明选择子代理模型。", "success");
      announce("子代理模型列表已更新");
    } catch (error) {
      setSaStatus("保存失败：" + error.message, "error");
    } finally {
      saUI.submit.disabled = false;
    }
  }

  function setSkillStatus(message, stateName = "") {
    skillUI.status.classList.toggle("is-ok", stateName === "success");
    skillUI.status.classList.toggle("is-loading", stateName === "loading");
    skillUI.status.textContent = message || "";
  }

  function renderSkillList() {
    skillUI.list.textContent = "";
    skillUI.count.textContent = `${state.skills.length} 个 Skill`;
    if (!state.skills.length) {
      const empty = el("div", "source-list-empty", `尚未安装 Skill。\n可上传 ZIP 包，或手动放入 ${state.skillsRoot || "~/.nyaliv3/skills"}/<name>/SKILL.md。`);
      empty.setAttribute("role", "status");
      skillUI.list.appendChild(empty);
      return;
    }
    const fragment = document.createDocumentFragment();
    state.skills.forEach((skill) => {
      const card = el("article", "skill-item");
      const head = el("header", "skill-item-head");
      const info = el("div", "skill-item-info");
      info.appendChild(el("strong", "skill-item-name", skill.name));
      info.appendChild(el("span", "skill-item-description", skill.description || "未提供描述"));
      head.appendChild(info);
      const remove = el("button", "source-delete source-delete-group", "卸载");
      remove.type = "button";
      remove.addEventListener("click", () => uninstallSkill(skill, remove));
      head.appendChild(remove);
      card.appendChild(head);
      const meta = skill.frontmatter || {};
      const metaText = Object.entries(meta)
        .filter(([key]) => key !== "description")
        .map(([key, value]) => `${key}: ${typeof value === "string" ? value : JSON.stringify(value)}`)
        .join(" · ");
      if (metaText) card.appendChild(el("p", "skill-item-meta", metaText));
      fragment.appendChild(card);
    });
    skillUI.list.appendChild(fragment);
  }

  async function loadSkills(showLoading = false) {
    if (showLoading) {
      skillUI.count.textContent = "读取中…";
      skillUI.list.replaceChildren(el("div", "source-list-empty is-loading", "正在扫描 Skills…"));
    }
    const data = await sourceRequest("/api/skills");
    state.skills = (data && data.skills) || [];
    state.skillsRoot = (data && data.root) || state.skillsRoot;
    const rootHint = document.getElementById("skillRootHint");
    if (rootHint && state.skillsRoot) rootHint.textContent = state.skillsRoot;
    renderSkillList();
    return state.skills;
  }

  async function uninstallSkill(skill, button) {
    if (!window.confirm(`卸载 Skill“${skill.name}”？\n这会删除 ${skill.path || skill.name} 中的文件。`)) return;
    button.disabled = true;
    setSkillStatus("正在卸载 Skill…", "loading");
    try {
      await sourceRequest("/api/skills/" + encodeURIComponent(skill.name), { method: "DELETE" });
      await loadSkills(false);
      setSkillStatus(`已卸载 Skill“${skill.name}”。`, "success");
      announce("已卸载 Skill " + skill.name);
    } catch (error) {
      setSkillStatus(error.message, "error");
      button.disabled = false;
    }
  }

  async function installSkill(event) {
    event.preventDefault();
    const file = skillUI.package.files && skillUI.package.files[0];
    if (!file) {
      setSkillStatus("请选择 .zip Skill 安装包。", "error");
      return;
    }
    const form = new FormData();
    form.append("package", file);
    skillUI.submit.disabled = true;
    setSkillStatus("正在校验并安装 Skill…", "loading");
    try {
      await sourceRequest("/api/skills", { method: "POST", body: form });
      skillUI.form.reset();
      await loadSkills(false);
      setSkillStatus("Skill 安装成功。", "success");
      announce("Skill 安装成功");
    } catch (error) {
      setSkillStatus(error.message, "error");
    } finally {
      skillUI.submit.disabled = false;
    }
  }

  /* ---------- 「/」命令与 Skill（控制器见 js/wb/slash.js） ----------
     菜单：前缀筛选内置命令与 Skill；Esc 只关菜单不清草稿；组字期间不处理按键。
     发送：/model /effort /fast /fold 只改界面设置；“/skill 余下文字” 发送余文并附带 manual_skill。 */
  const slashMenu = WB.slash.createController({
    input: els.input,
    menu: skillUI.slashMenu,
    el,
    loadSkills: async () => {
      const data = await sourceRequest("/api/skills");
      state.skills = (data && data.skills) || [];
      return state.skills;
    },
    isDisabled: () => state.busy || state.readOnly,
    onChoose: chooseSlashItem,
  });

  let composerStatusTimer = null;
  /* 输入框上缘的一行临时提示（命令结果 / 错误），6 秒后淡出。 */
  function flashComposerStatus(text, isError = false) {
    let node = els.composerChips.querySelector(".composer-status");
    if (!node) {
      node = el("div", "composer-status");
      node.setAttribute("role", "status");
      els.composerChips.appendChild(node);
    }
    node.textContent = text;
    node.classList.toggle("is-error", !!isError);
    node.hidden = !text;
    announce(text);
    clearTimeout(composerStatusTimer);
    composerStatusTimer = setTimeout(() => { node.hidden = true; }, 6000);
  }

  function chooseSlashItem(item, parsed) {
    if (item.kind === "skill") {
      selectedManualSkill = item.skill || { name: item.name };
      renderSelectedManualSkill();
      // 只替换命令词元：已经写下的其余草稿原样保留
      els.input.value = parsed.rest;
      autosize();
      els.input.focus();
      els.input.setSelectionRange(els.input.value.length, els.input.value.length);
      flashComposerStatus("本次使用 Skill「" + item.name + "」");
      return;
    }
    runSlashCommand(item.name, parsed.rest.trim());
  }

  /* 内置命令：只改界面设置（与手动操作走同一条保存路径），不发送消息、不调用工具。
     失败时保留草稿，便于修正。返回 true 表示已处理。 */
  function runSlashCommand(name, args) {
    if (state.busy || state.readOnly) {
      flashComposerStatus(state.readOnly ? "只读会话不能修改设置" : "运行中不能修改设置，请等待本轮结束", true);
      return true;
    }
    let ok = true;
    if (name === "model") {
      const r = WB.slash.modelArgument(args, state.models);
      if (r.mode === "set" && els.modelSel.selectById(r.model.id)) {
        flashComposerStatus("模型已切换为 " + (r.model.display_name || r.model.id));
      } else {
        els.modelSel.open();
        if (r.message) flashComposerStatus(r.message, true);
      }
    } else if (name === "effort") {
      let r = WB.slash.effortArgument(args, EFFORT_STEPS, EFFORT_LEGACY);
      if (r.mode === "error") {
        r = WB.slash.effortArgument(args, EFFORT_STEPS.map((s, i) => ({ ...s, name: effortName(i + 1) })), EFFORT_LEGACY);
      }
      if (r.mode === "set" && els.effortSel.setFromUser(r.key)) {
        flashComposerStatus("思考强度已设为 " + effortFull(EFFORT_INDEX[els.effortSel.value]));
      } else if (r.mode === "open") {
        els.effortSel.open();
      } else {
        ok = false;
        flashComposerStatus(r.message || "无法设置思考强度", true);
      }
    } else if (name === "fast") {
      const r = WB.slash.fastArgument(args);
      if (r.mode === "error") {
        ok = false;
        flashComposerStatus(r.message, true);
      } else {
        const next = r.mode === "toggle" ? els.fastSel.value !== "priority" : r.value;
        els.fastSel.setFromUser(next);
        flashComposerStatus(next ? "GPT Fast 已开启（service_tier=priority）" : "GPT Fast 已关闭（不发送该参数）");
      }
    } else if (name === "fold") {
      if (!state.convId) {
        ok = false;
        flashComposerStatus("进入会话后才能折叠上下文", true);
      } else {
        foldSetOpen(true);
      }
    }
    if (ok) {
      els.input.value = "";
      autosize();
    }
    return true;
  }

  /* ---------- 输入框附件（组件见 js/wb/attachments.js） ----------
     本地上传 / 粘贴图片 / 服务器文件都先登记到当前会话，只把返回的附件 ID 随消息发送。 */
  function attachGate() {
    if (!state.convId) return { ok: false, reason: "请先进入一个会话再添加附件" };
    if (state.readOnly) return { ok: false, reason: "只读会话不能添加附件" };
    if (state.busy) return { ok: false, reason: "运行中不能添加附件，请等待本轮结束" };
    return { ok: true };
  }

  const attachTray = WB.attachments.createTray({
    el,
    container: els.composerAttachments,
    fetch,
    announce,
    canAttach: attachGate,
    onChange: () => els.composer.classList.toggle("has-attachments", attachTray.count() > 0),
    onPreview: (item) => WB.attachments.openPreview({ el, item }),
  });

  function openAttachMenu() {
    const gate = attachGate();
    if (!gate.ok) {
      attachTray.setError(gate.reason);
      return;
    }
    els.attachMenu.hidden = false;
    els.attachBtn.setAttribute("aria-expanded", "true");
    els.attachUploadBtn.focus();
  }

  function closeAttachMenu(restoreFocus = false) {
    if (els.attachMenu.hidden) return;
    els.attachMenu.hidden = true;
    els.attachBtn.setAttribute("aria-expanded", "false");
    if (restoreFocus) els.attachBtn.focus();
  }

  function openServerFilePicker() {
    const gate = attachGate();
    if (!gate.ok) {
      attachTray.setError(gate.reason);
      return;
    }
    const room = WB.attachments.LIMITS.maxFiles - attachTray.count();
    if (room <= 0) {
      attachTray.setError("一条消息最多 " + WB.attachments.LIMITS.maxFiles + " 个附件");
      return;
    }
    const opts = state.cwdOptions || {};
    const convCwd = (state.conv && state.conv.cwd) || "";
    WB.files.openFilePicker({
      el,
      fetchJson: fetchJsonOrThrow,
      maxSelect: room,
      startPath: convCwd || opts.current || "",
      places: [
        { label: "会话目录", path: convCwd, glyph: "⌂", disabled: !convCwd },
        { label: "服务目录", path: opts.current, glyph: "◈", disabled: !opts.current },
        { label: "桌面", path: opts.desktop, glyph: "□", disabled: !opts.desktop_exists },
      ],
      onConfirm: (paths) => attachTray.registerPaths(paths),
    });
  }

  /* 发送前解析斜杠形态；返回 true 表示已处理（不再按普通文本发送）。 */
  async function handleSlashOnSend(raw) {
    const parsed = WB.slash.parse(raw);
    if (!parsed || !parsed.token) return false;
    const lower = parsed.token.toLowerCase();
    if (WB.slash.BUILTINS.some((cmd) => cmd.name === lower)) return runSlashCommand(lower, parsed.rest.trim());
    let skills = slashMenu.skills;
    if (!skills) {
      const before = els.input.value;
      skills = await slashMenu.ensureSkills(false);
      if (els.input.value !== before) return true; // 等待期间草稿已变：放弃这次 Enter，不发送
      if (!skills) {
        flashComposerStatus("无法读取 Skill 列表，未发送；请稍后重试或删去开头的 “/”", true);
        return true;
      }
    }
    const resolved = WB.slash.resolve(raw, skills);
    if (!resolved || resolved.kind !== "skill") return false; // 未知名称：按普通文本发送
    selectedManualSkill = resolved.skill;
    renderSelectedManualSkill();
    if (!parsed.rest.trim()) {
      els.input.value = "";
      autosize();
      flashComposerStatus("本次使用 Skill「" + resolved.name + "」，请继续输入需求");
      return true;
    }
    await submitUserText(parsed.rest, false);
    return true;
  }

  function renderSelectedManualSkill() {
    const selected = selectedManualSkill;
    skillUI.selectedChip.hidden = !selected;
    // 「本次使用」前缀由模板中的 .composer-skill-chip-label 承担，此处只放 Skill 名；
    // 若页面仍是旧模板（服务未重启，无该节点），回退成旧文案，避免语义丢失。
    const hasLabel = !!skillUI.selectedChip.querySelector(".composer-skill-chip-label");
    skillUI.selectedName.textContent = selected ? (hasLabel ? selected.name : `本次使用：${selected.name}`) : "";
    skillUI.selectedName.title = selected ? selected.name : "";
    els.composer.classList.toggle("has-manual-skill", !!selected);
  }

  function sourceEmpty(message, className) {
    const empty = el("div", "source-list-empty" + (className ? " " + className : ""), message);
    empty.setAttribute("role", "status");
    sourceUI.list.replaceChildren(empty);
  }

  async function refreshSourceData() {
    await Promise.all([loadModels(), loadSources(false)]);
  }

  async function deleteSourceModel(model, button) {
    const label = model.display_name || model.id;
    const ok = window.confirm(`删除模型“${label}”？\n历史会话会保留，但需切换模型后才能继续。`);
    if (!ok) return;
    button.disabled = true;
    setSourceStatus("正在删除模型…", "loading");
    try {
      await sourceRequest("/api/models/" + encodeURIComponent(model.id), { method: "DELETE" });
      await refreshSourceData();
      if (sourceMode.type === "edit-model" && String(sourceMode.modelId) === String(model.id)) {
        setCreateSourceMode(false);
      }
      setSourceStatus(`已删除模型“${label}”。`, "success");
      announce("已删除模型 " + label);
    } catch (error) {
      setSourceStatus(error.message, "error");
      button.disabled = false;
    }
  }

  async function deleteModelSource(source, button) {
    const ok = window.confirm(`删除连接源“${source.name}”及其全部模型？\n该操作不会删除历史会话。`);
    if (!ok) return;
    button.disabled = true;
    setSourceStatus("正在删除连接源及其模型…", "loading");
    try {
      await sourceRequest(
        "/api/model-sources/" + encodeURIComponent(source.id) + "?cascade=true",
        { method: "DELETE" },
      );
      await refreshSourceData();
      if (sourceMode.type !== "create" && String(sourceMode.sourceId) === String(source.id)) {
        setCreateSourceMode(false);
      }
      setSourceStatus(`已删除连接源“${source.name}”。`, "success");
      announce("已删除连接源 " + source.name);
    } catch (error) {
      setSourceStatus(error.message, "error");
      button.disabled = false;
    }
  }

  function renderSourceList() {
    const proxyLabels = { system: "跟随环境", direct: "强制直连", custom: "指定代理" };
    sourceUI.list.textContent = "";
    const totalModels = state.sources.reduce(
      (sum, source) => sum + (Array.isArray(source.models) ? source.models.length : 0),
      0,
    );
    sourceUI.count.textContent = `${state.sources.length} 个源 · ${totalModels} 个模型`;
    if (!state.sources.length) {
      sourceEmpty("还没有连接源。\n请在右侧创建第一个连接。", "");
      return;
    }

    const fragment = document.createDocumentFragment();
    state.sources.forEach((source) => {
      const group = el("article", "source-group");
      const head = el("header", "source-group-head");
      const heading = el("div", "source-group-heading");
      heading.appendChild(el("strong", "source-group-name", source.name || String(source.id)));
      const endpoint = el("span", "source-group-endpoint", source.endpoint || "未提供 Endpoint");
      endpoint.title = source.endpoint || "";
      heading.appendChild(endpoint);
      head.appendChild(heading);

      const groupActions = el("div", "source-group-actions");
      const plan = source.provider?.startsWith("chatgpt:");
      const editSource = el("button", "source-edit source-edit-group", plan ? "网络设置" : "编辑");
      editSource.type = "button";
      editSource.setAttribute("aria-label", (plan ? "网络设置 " : "编辑连接源 ") + (source.name || source.id));
      editSource.addEventListener("click", () => setEditSourceMode(source, true));
      const removeSource = el("button", "source-delete source-delete-group", "删除源");
      removeSource.type = "button";
      removeSource.setAttribute("aria-label", "删除连接源 " + (source.name || source.id));
      removeSource.addEventListener("click", () => deleteModelSource(source, removeSource));
      groupActions.appendChild(editSource);
      groupActions.appendChild(removeSource);
      head.appendChild(groupActions);
      group.appendChild(head);

      const meta = el("div", "source-group-meta");
      meta.appendChild(el("span", null, sourceProtocolLabel(source.api_type)));
      meta.appendChild(el("span", null, "网络 · " + (proxyLabels[source.proxy_mode] || proxyLabels.system)));
      if (plan) {
        meta.appendChild(el("span", null, "ChatGPT · " + source.plan_status));
        const usage = source.plan_usage;
        if (usage) {
          meta.appendChild(el("span", null, "套餐 · " + (usage.type || "未返回类型")));
          if (usage.limited) meta.appendChild(el("span", null, "近期触及套餐或应用上限"));
          for (const windowInfo of usage.windows) {
            const {minutes, remaining, reset, observed, kind} = windowInfo;
            const period = !minutes ? (kind === "primary" ? "主窗口" : "次窗口")
              : minutes % 1440 === 0 ? (minutes / 1440) + " 天"
              : minutes % 60 === 0 ? (minutes / 60) + " 小时" : minutes + " 分钟";
            const time = new Date(observed * 1000).toLocaleTimeString([], {hour:"2-digit", minute:"2-digit"});
            const item = el("span", null, period + "剩余 " + remaining + "% · " + time);
            if (reset) item.title = "重置时间 " + new Date(reset * 1000).toLocaleString();
            meta.appendChild(item);
          }
          if (usage.credits) {
            const updated = new Date(usage.credits.observed * 1000).toLocaleTimeString([], {hour:"2-digit", minute:"2-digit"});
            meta.appendChild(el("span", null, "积分余额 " + usage.credits.balance + " · " + updated));
          }
          const link = el("a", null, usage.windows.length || usage.credits ? "查看官方用量 ↗" : "额度 · 前往 ChatGPT 查看 ↗");
          link.href = "https://chatgpt.com/settings/usage";
          link.target = "_blank";
          link.rel = "noopener noreferrer";
          meta.appendChild(link);
        }
      } else {
        if (source.provider) meta.appendChild(el("span", null, source.provider));
        meta.appendChild(el("span", source.has_api_key ? "source-item-key" : "", source.has_api_key ? "● KEY 已保存" : "○ 无 KEY"));
      }
      if (source.api_type === "responses" && typeof source.cache_key_override === "boolean") {
        const label = el("label", "source-cache-toggle");
        label.title = "开启后允许上游返回的缓存键替换本地会话键。关闭仍会发送当前键。";
        const box = el("input");
        box.type = "checkbox";
        box.checked = source.cache_key_override;
        box.setAttribute("aria-label", `${source.name}：缓存键覆盖`);
        box.addEventListener("change", async () => {
          box.disabled = true;
          const enabled = box.checked;
          try {
            const data = await sourceRequest(`/api/model-sources/${encodeURIComponent(source.id)}`, {
              method: "PATCH", headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ cache_key_override: enabled }),
            });
            if (data?.source?.cache_key_override !== enabled) throw new Error("服务端未保存缓存键设置");
            source.cache_key_override = enabled;
            setSourceStatus(`${source.name}：缓存键覆盖已${enabled ? "开启" : "关闭"}，下次请求生效。`, "success");
          } catch (error) {
            box.checked = source.cache_key_override;
            setSourceStatus(error.message, "error");
          } finally {
            box.disabled = false;
          }
        });
        label.append(box, "缓存键覆盖");
        meta.appendChild(label);
      }
      group.appendChild(meta);

      const models = Array.isArray(source.models) ? source.models : [];
      const modelList = el("div", "source-group-models");
      if (!models.length) {
        modelList.appendChild(el("p", "source-group-no-model", "此连接源暂时没有模型。"));
      }
      models.forEach((model) => {
        const row = el("div", "source-model-row");
        const info = el("div", "source-model-row-info");
        info.appendChild(el("strong", null, model.display_name || model.id));
        const visionText = model.supports_vision ? "视觉" : "无视觉";
        const outText = model.max_output_tokens ? ` · ${formatTokens(model.max_output_tokens)} out` : "";
        const detail = el("span", null, `${model.id} · ${model.api_model || "—"} · ${formatTokens(model.context)} ctx${outText} · ${visionText}`);
        detail.title = `${model.id} · ${model.api_model || "—"}`;
        info.appendChild(detail);
        row.appendChild(info);
        const rowActions = el("div", "source-model-row-actions");
        const editModel = el("button", "source-model-edit", "编辑");
        editModel.type = "button";
        editModel.setAttribute("aria-label", "编辑模型 " + (model.display_name || model.id));
        editModel.addEventListener("click", () => setEditModelMode(source, model, true));
        const removeModel = el("button", "source-model-delete", "×");
        removeModel.type = "button";
        removeModel.setAttribute("aria-label", "删除模型 " + (model.display_name || model.id));
        removeModel.addEventListener("click", () => deleteSourceModel(model, removeModel));
        if (!plan) rowActions.appendChild(editModel);
        rowActions.appendChild(removeModel);
        row.appendChild(rowActions);
        modelList.appendChild(row);
      });
      group.appendChild(modelList);

      const add = el("button", "source-group-add", "＋ 添加模型");
      add.type = "button";
      add.addEventListener("click", () => setAppendSourceMode(source, true));
      if (!plan) group.appendChild(add);
      fragment.appendChild(group);
    });
    sourceUI.list.appendChild(fragment);
  }

  async function loadSources(showLoading = true) {
    if (showLoading) {
      sourceUI.count.textContent = "读取中…";
      sourceEmpty("正在读取连接源…", "is-loading");
    }
    try {
      const data = await sourceRequest("/api/model-sources");
      $("#planLogin").hidden = !data.chatgpt_local;
      state.sources = (data && data.sources) || [];
      renderSourceList();
      return state.sources;
    } catch (error) {
      state.sources = [];
      sourceUI.count.textContent = "读取失败";
      sourceEmpty("无法读取连接源：" + error.message, "is-error");
      throw error;
    }
  }

  function sourceField(labelText, fieldName, options = {}) {
    const label = el("label", "source-field" + (options.wide ? " source-field-wide" : ""));
    label.appendChild(el("span", null, labelText));
    const input = el("input");
    input.dataset.field = fieldName;
    input.type = options.type || "text";
    input.required = options.required !== false;
    if (options.maxLength) input.maxLength = options.maxLength;
    if (options.placeholder) input.placeholder = options.placeholder;
    if (options.pattern) input.pattern = options.pattern;
    if (options.min != null) input.min = String(options.min);
    if (options.max != null) input.max = String(options.max);
    if (options.step != null) input.step = String(options.step);
    if (options.value != null) input.value = String(options.value);
    label.appendChild(input);
    return { label, input };
  }

  function modelCardValues(card) {
    const values = {};
    card.querySelectorAll("[data-field]").forEach((input) => {
      values[input.dataset.field] = input.type === "checkbox" ? input.checked : input.value;
    });
    return values;
  }

  function clearDuplicateIdValidity() {
    sourceUI.cards.querySelectorAll('[data-field="id"]').forEach((input) => {
      input.setCustomValidity("");
      input.classList.remove("is-duplicate");
    });
  }

  function updateSourceModelCards() {
    const editingModel = sourceMode.type === "edit-model";
    const cards = Array.from(sourceUI.cards.querySelectorAll(".source-model-card"));
    cards.forEach((card, index) => {
      const number = index + 1;
      card.querySelector(".source-model-card-title").textContent = editingModel
        ? "模型信息"
        : "模型 " + number;
      const copy = card.querySelector(".source-copy-model");
      copy.setAttribute("aria-label", "复制模型 " + number);
      copy.hidden = editingModel;
      const remove = card.querySelector(".source-remove-model");
      remove.setAttribute("aria-label", "删除模型 " + number);
      remove.hidden = editingModel;
      remove.disabled = cards.length === 1;
    });
    sourceUI.modelCount.textContent = editingModel
      ? "编辑中"
      : `${cards.length} / ${MAX_SOURCE_MODELS}`;
    sourceUI.addModel.hidden = editingModel;
    sourceUI.fetchModels.hidden = editingModel;
    sourceUI.addModel.disabled = cards.length >= MAX_SOURCE_MODELS;
    if (sourceMode.type === "edit-proxy") sourceUI.submit.textContent = "保存网络设置";
    else if (sourceMode.type === "edit-source") sourceUI.submit.textContent = "保存连接源";
    else if (editingModel) sourceUI.submit.textContent = "保存模型";
    else sourceUI.submit.textContent = `添加 ${cards.length} 个模型`;
  }

  const responsesCapabilities = {
    supports_image_generation: "支持图片生成",
    supports_file_api: "支持 File API",
    supports_audio: "音频输入",
    supports_video: "视频输入",
  };

  function syncSourceCapabilities(card) {
    const responses = sourceUI.form.elements.namedItem("api_type").value === "responses";
    const fileApi = card.querySelector('[data-field="supports_file_api"]');
    for (const key of Object.keys(responsesCapabilities)) {
      const input = card.querySelector(`[data-field="${key}"]`);
      input.disabled = !responses || (key === "supports_video" && !fileApi.checked);
      if (input.disabled) input.checked = false;
    }
    card.querySelector(".source-capability-hint").textContent = responses
      ? "视频输入需要 File API。启用后，未折叠的原图和音频会上传至当前供应商，视频在分析时上传。"
      : "图片生成、File API、音频和视频输入仅支持 Responses。";
  }

  function addSourceModelCard(values = {}, focus = false) {
    const count = sourceUI.cards.querySelectorAll(".source-model-card").length;
    if (count >= MAX_SOURCE_MODELS) {
      setSourceStatus("每批最多添加 50 个模型。", "error");
      return null;
    }

    sourceCardSerial += 1;
    const card = el("article", "source-model-card");
    card.dataset.cardId = String(sourceCardSerial);
    const head = el("header", "source-model-card-head");
    head.appendChild(el("h6", "source-model-card-title", "模型"));
    const actions = el("div", "source-model-card-actions");
    const copy = el("button", "source-card-action source-copy-model", "复制");
    copy.type = "button";
    copy.addEventListener("click", () => {
      const cloned = addSourceModelCard(modelCardValues(card), true);
      if (cloned) setSourceStatus("已复制模型卡片，请修改本地 ID。", "success");
    });
    const remove = el("button", "source-card-action source-remove-model", "删除");
    remove.type = "button";
    remove.addEventListener("click", () => {
      if (sourceUI.cards.querySelectorAll(".source-model-card").length <= 1) return;
      card.remove();
      clearDuplicateIdValidity();
      updateSourceModelCards();
    });
    actions.append(copy, remove);
    head.appendChild(actions);
    card.appendChild(head);

    const grid = el("div", "source-model-grid");
    const displayName = sourceField("名称", "display_name", {
      maxLength: 120,
      placeholder: "例如：GPT-5 Mini",
    });
    const localId = sourceField("本地 ID", "id", {
      maxLength: 128,
      placeholder: "例如：openai-gpt5-mini",
      pattern: "[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}",
    });
    const apiModel = sourceField("上游模型", "api_model", {
      maxLength: 256,
      placeholder: "例如：gpt-5-mini",
    });
    const context = sourceField("上下文", "context", {
      type: "number",
      min: 1,
      max: 100000000,
      value: values.context || 128000,
    });
    const maxOutput = sourceField("最大输出（可选 · 含思考 tokens）", "max_output_tokens", {
      type: "number",
      min: 1,
      max: 1000000,
      step: 1,
      required: false,
      wide: true,
      placeholder: "留空 = 沿用上游/代理默认；Claude max 档建议调高",
    });
    const reasoningGroup = sourceField("推理状态兼容组（可选）", "reasoning_compatibility_group", {
      maxLength: 64,
      required: false,
      wide: true,
      placeholder: "留空仅本模型复用",
    });
    [displayName, localId, apiModel, context, maxOutput, reasoningGroup].forEach((field) => grid.appendChild(field.label));
    card.appendChild(grid);
    card.appendChild(el("div", "source-field", "留空仅本模型复用；同组表示已确认可互相回传推理状态；同代理不代表兼容。"));

    const visionLabel = el("label", "source-vision-toggle");
    const vision = el("input");
    vision.type = "checkbox";
    vision.dataset.field = "supports_vision";
    vision.checked = values.supports_vision !== false && values.supports_vision !== "false";
    visionLabel.append(vision, el("span", null, "支持图片视觉"));
    card.appendChild(visionLabel);

    for (const [key, text] of Object.entries(responsesCapabilities)) {
      const label = el("label", "source-vision-toggle");
      const input = el("input");
      input.type = "checkbox";
      input.dataset.field = key;
      if (key === "supports_file_api") {
        input.addEventListener("change", () => syncSourceCapabilities(card));
      }
      label.append(input, el("span", null, text));
      card.appendChild(label);
    }
    card.appendChild(el("div", "source-field source-capability-hint"));

    const price = el("details", "source-price");
    const summary = el("summary", null, "定价（可选 · 元 / 百万 tokens）");
    price.appendChild(summary);
    const priceGrid = el("div", "source-price-grid");
    [
      ["缓存命中", "price_hit"],
      ["缓存未命中", "price_miss"],
      ["输出", "price_out"],
      ["缓存写入", "price_write"],
    ].forEach(([labelText, name]) => {
      const field = sourceField(labelText, name, { type: "number", min: 0, step: "any", required: false, placeholder: "—" });
      priceGrid.appendChild(field.label);
    });
    price.appendChild(priceGrid);
    card.appendChild(price);

    Object.entries(values).forEach(([name, value]) => {
      const input = card.querySelector(`[data-field="${name}"]`);
      if (input && value != null) {
        if (input.type === "checkbox") input.checked = value === true || value === "true";
        else input.value = String(value);
      }
    });
    syncSourceCapabilities(card);
    localId.input.addEventListener("input", clearDuplicateIdValidity);
    sourceUI.cards.appendChild(card);
    updateSourceModelCards();
    if (focus) requestAnimationFrame(() => displayName.input.focus());
    return card;
  }

  function resetSourceModelCards() {
    sourceUI.cards.textContent = "";
    clearDuplicateIdValidity();
    addSourceModelCard({}, false);
  }

  /* 只记录已保存的模式，不回填代理地址。登录面板的空选项表示完全省略代理字段。 */
  function bindProxyFields(prefix, defaultMode) {
    const mode = $("#" + prefix + "ProxyMode");
    const url = $("#" + prefix + "ProxyUrl");
    const field = $("#" + prefix + "ProxyUrlField");
    let savedMode = defaultMode;

    function clear() {
      url.value = "";
      url.setCustomValidity("");
    }
    function sync() {
      const custom = mode.value === "custom";
      field.hidden = !custom;
      url.disabled = mode.disabled || !custom;
      url.required = custom && savedMode !== "custom";
      if (!custom) clear();
      if (prefix === "source") {
        $("#sourceProxyHint").textContent = savedMode === "custom"
          ? "代理地址留空则保持不变；切换为其他模式并保存会清除已存地址"
          : "跟随环境时使用服务端的代理环境变量";
      }
    }
    function reset(value = defaultMode) {
      savedMode = value;
      mode.value = value;
      clear();
      sync();
    }
    function validate() {
      if (mode.value !== "custom") return true;
      const value = url.value.trim();
      const valid = value ? /^(?:https?|socks5h?):\/\/\S+$/i.test(value) : !url.required;
      url.setCustomValidity(valid ? "" : "请填写 http、https、socks5 或 socks5h 代理 URL");
      return url.reportValidity();
    }
    function payload(onlyChanges = false) {
      const proxy_mode = mode.value;
      const proxy_url = proxy_mode === "custom" ? url.value.trim() : "";
      if (!proxy_mode || (onlyChanges && proxy_mode === savedMode && !proxy_url)) return {};
      return proxy_url ? { proxy_mode, proxy_url } : { proxy_mode };
    }
    mode.addEventListener("change", sync);
    url.addEventListener("input", () => url.setCustomValidity(""));
    reset();
    return { mode, sync, clear, reset, validate, payload };
  }
  const sourceProxy = bindProxyFields("source", "system");
  const planProxy = bindProxyFields("plan", "");

  /* 拉取上游 /models 并自动批量填入模型卡片（不直接入库，检查后再点提交）。
     新建模式用表单里的 Endpoint / API Key / 网络设置；追加模式使用已保存的连接。
     已存在于库里或已在卡片中的 id 自动跳过；每批最多 50 张卡片，超出部分
     提示「再次拉取」（已添加的会被跳过，因此重复拉取即可取到下一批）。 */
  async function fetchRemoteModels() {
    if (sourceUI.fetchModels.disabled || sourceUI.modelEditor.hidden || sourceMode.type === "edit-model") return;
    const { type, sourceId } = sourceMode;
    const body = {};
    if (sourceMode.type === "append") {
      body.source_id = sourceMode.sourceId;
    } else {
      const endpointInput = sourceUI.form.elements.namedItem("endpoint");
      const endpoint = (endpointInput.value || "").trim();
      if (!endpoint) {
        setSourceStatus("请先填写 Endpoint，再拉取 /models。", "error");
        endpointInput.focus();
        return;
      }
      if (!sourceProxy.validate()) return;
      Object.assign(body, sourceProxy.payload());
      body.endpoint = endpoint;
      body.api_key = sourceUI.form.elements.namedItem("api_key").value || "";
    }
    sourceUI.fetchModels.disabled = true;
    setSourceStatus("正在请求上游 /models…", "loading");
    try {
      const data = await sourceRequest("/api/model-sources/fetch-models", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      if (sourceMode.type !== type || sourceMode.sourceId !== sourceId) return;
      const remote = Array.isArray(data.models) ? data.models : [];
      const existing = new Set(data.existing || []);
      let cards = Array.from(sourceUI.cards.querySelectorAll(".source-model-card"));
      // 只有一张完全空白的初始卡片时，先移除，让拉取结果占据整个列表
      if (cards.length === 1 && ["id", "api_model", "display_name"].every((f) => {
        const input = cards[0].querySelector(`[data-field="${f}"]`);
        return !input || !input.value.trim();
      })) {
        sourceUI.cards.textContent = "";
        cards = [];
      }
      const inCards = new Set(cards.map((c) => {
        const input = c.querySelector('[data-field="id"]');
        return input ? input.value.trim() : "";
      }));
      const fresh = remote.filter((m) => !existing.has(m.id) && !inCards.has(m.id));
      const room = Math.max(0, MAX_SOURCE_MODELS - cards.length);
      const take = fresh.slice(0, room);
      take.forEach((m) => addSourceModelCard({
        display_name: m.id, id: m.id, api_model: m.id, context: m.context || 128000,
      }, false));
      if (!sourceUI.cards.children.length) addSourceModelCard({}, false);
      updateSourceModelCards();
      const skipped = remote.length - fresh.length;
      const rest = fresh.length - take.length;
      let message = `上游共返回 ${remote.length} 个模型，已填入 ${take.length} 张卡片`;
      if (skipped) message += `，跳过 ${skipped} 个已存在`;
      if (rest) message += `；还有 ${rest} 个未填入（每批最多 ${MAX_SOURCE_MODELS}），提交后可再次拉取`;
      message += take.length ? "。请核对上下文与价格后点击提交。" : "。";
      setSourceStatus(message, take.length ? "success" : "");
      if (take.length) announce(`已从 /models 填入 ${take.length} 个模型卡片`);
    } catch (error) {
      setSourceStatus("拉取 /models 失败：" + error.message, "error");
    } finally {
      sourceUI.fetchModels.disabled = false;
    }
  }

  function syncSharedFields() {
    const hidden = sourceMode.type === "append" || sourceMode.type === "edit-model";
    const proxyOnly = sourceMode.type === "edit-proxy";
    sourceUI.createFields.hidden = hidden;
    sourceUI.connectionFields.hidden = proxyOnly;
    sourceUI.connectionFields.querySelectorAll("input, select").forEach((control) => {
      control.disabled = hidden || proxyOnly;
    });
    sourceProxy.mode.disabled = hidden;
    sourceProxy.sync();
  }

  function resetSharedFields(proxyMode = "system") {
    sourceUI.form.reset();
    sourceUI.form.elements.namedItem("api_type").querySelector('option[value="completion"]').disabled = false;
    sourceUI.clearKeyField.hidden = true;
    sourceProxy.reset(proxyMode);
    syncSharedFields();
  }

  /* 渲染「当前归属连接源」摘要（追加模型 / 编辑模型时展示） */
  function renderSourceSummary(source) {
    // 追加和编辑模型时共享字段已隐藏，依赖判断仍须使用所属连接的真实协议。
    sourceUI.form.elements.namedItem("api_type").value = source.api_type;
    sourceUI.appendSummary.hidden = false;
    sourceUI.appendSummary.textContent = "";
    const title = el("strong", null, source.name || String(source.id));
    const endpoint = el("span", null, source.endpoint || "未提供 Endpoint");
    endpoint.title = source.endpoint || "";
    const meta = el(
      "span",
      "source-append-meta",
      `${sourceProtocolLabel(source.api_type)} · ${source.provider || "未标注提供方"} · ${source.has_api_key ? "KEY 已保存" : "无 KEY"}`,
    );
    sourceUI.appendSummary.append(title, endpoint, meta);
  }

  function setCreateSourceMode(focus = true) {
    sourceMode.type = "create";
    sourceMode.sourceId = null;
    sourceMode.modelId = null;
    resetSharedFields();
    sourceUI.apiKeyHint.textContent = "可留空；保存后不再回显";
    sourceUI.appendSummary.hidden = true;
    sourceUI.appendSummary.textContent = "";
    sourceUI.modelEditor.hidden = false;
    sourceUI.newMode.hidden = true;
    sourceUI.formTitle.textContent = "新建连接源";
    sourceUI.formHint.textContent = "连接字段由此批模型共享";
    resetSourceModelCards();
    setSourceStatus("", "");
    if (focus) {
      const nameInput = sourceUI.form.elements.namedItem("name");
      requestAnimationFrame(() => nameInput && nameInput.focus());
    }
  }

  function setAppendSourceMode(source, focus = true) {
    sourceMode.type = "append";
    sourceMode.sourceId = source.id;
    sourceMode.modelId = null;
    resetSharedFields();
    renderSourceSummary(source);
    sourceUI.modelEditor.hidden = false;
    sourceUI.newMode.hidden = false;
    sourceUI.formTitle.textContent = "追加模型";
    sourceUI.formHint.textContent = "共享连接信息只读，无需重新输入 API Key";
    resetSourceModelCards();
    setSourceStatus("", "");
    if (focus) {
      const first = sourceUI.cards.querySelector('[data-field="display_name"]');
      requestAnimationFrame(() => first && first.focus());
    }
  }

  /* 托管源只开放网络设置，隐藏并禁用通用连接字段。 */
  function setEditSourceMode(source, focus = true) {
    const proxyOnly = source.provider?.startsWith("chatgpt:");
    sourceMode.type = proxyOnly ? "edit-proxy" : "edit-source";
    sourceMode.sourceId = source.id;
    sourceMode.modelId = null;
    resetSharedFields(source.proxy_mode || "system");
    const fields = sourceUI.form.elements;
    sourceUI.appendSummary.hidden = true;
    sourceUI.appendSummary.textContent = "";
    sourceUI.modelEditor.hidden = true;
    sourceUI.newMode.hidden = false;
    if (proxyOnly) {
      sourceUI.formTitle.textContent = "ChatGPT 网络设置";
      sourceUI.formHint.textContent = `${source.name || source.id} · 仅修改账号网络，系统浏览器自行联网`;
    } else {
      fields.namedItem("name").value = source.name || "";
      fields.namedItem("endpoint").value = source.endpoint || "";
      fields.namedItem("api_type").value = source.api_type || "responses";
      sourceUI.clearKeyField.hidden = !source.has_api_key;
      sourceUI.apiKeyHint.textContent = source.has_api_key
        ? "留空＝保持已保存的 Key 不变"
        : "当前未保存 Key；可在此填入";
      sourceUI.formTitle.textContent = "编辑连接源";
      sourceUI.formHint.textContent = `#${source.id} · ${(source.models || []).length} 个模型共用此连接`;
      if (source.api_type === "responses" && (source.models || []).some((model) =>
        Object.keys(responsesCapabilities).some((key) => model[key] === true))) {
        fields.namedItem("api_type").querySelector('option[value="completion"]').disabled = true;
        sourceUI.formHint.textContent += " · 切换协议前请先关闭模型的图片生成、File API、音频和视频输入。";
      }
    }
    // 清空模型卡片：隐藏的必填项仍参与约束校验，留着会让 reportValidity 静默失败
    sourceUI.cards.textContent = "";
    clearDuplicateIdValidity();
    updateSourceModelCards();
    setSourceStatus("", "");
    if (focus) requestAnimationFrame(() => (proxyOnly ? sourceProxy.mode : fields.namedItem("name")).focus());
  }

  /* 编辑单个模型：单卡片预填，本地 ID 只读（历史会话按此 ID 引用） */
  function setEditModelMode(source, model, focus = true) {
    sourceMode.type = "edit-model";
    sourceMode.sourceId = source.id;
    sourceMode.modelId = model.id;
    resetSharedFields();
    renderSourceSummary(source);
    sourceUI.modelEditor.hidden = false;
    sourceUI.newMode.hidden = false;
    sourceUI.formTitle.textContent = "编辑模型";
    sourceUI.formHint.textContent = "本地 ID 只读；历史会话按它引用模型";
    sourceUI.cards.textContent = "";
    clearDuplicateIdValidity();
    const price = model.price || {};
    const card = addSourceModelCard({
      id: model.id,
      display_name: model.display_name || "",
      api_model: model.api_model || "",
      context: model.context,
      max_output_tokens: model.max_output_tokens,
      reasoning_compatibility_group: model.reasoning_compatibility_group || "",
      supports_vision: model.supports_vision === true,
      supports_image_generation: model.supports_image_generation === true,
      supports_file_api: model.supports_file_api === true,
      supports_audio: model.supports_audio === true,
      supports_video: model.supports_video === true,
      price_hit: model.price ? price.hit : "",
      price_miss: model.price ? price.miss : "",
      price_out: model.price ? price.out : "",
      price_write: model.price ? price.write : "",
    }, false);
    if (card) {
      const idInput = card.querySelector('[data-field="id"]');
      idInput.readOnly = true;
      idInput.classList.add("is-readonly");
      idInput.tabIndex = -1;
      if (model.price) card.querySelector(".source-price").open = true;
    }
    updateSourceModelCards();
    setSourceStatus("", "");
    if (focus) {
      const first = sourceUI.cards.querySelector('[data-field="display_name"]');
      requestAnimationFrame(() => first && first.focus());
    }
  }

  function duplicateModelIdInput() {
    clearDuplicateIdValidity();
    const inputs = Array.from(sourceUI.cards.querySelectorAll('[data-field="id"]'));
    const counts = new Map();
    inputs.forEach((input) => {
      const value = input.value.trim();
      if (value) counts.set(value, (counts.get(value) || 0) + 1);
    });
    const duplicates = inputs.filter((input) => counts.get(input.value.trim()) > 1);
    duplicates.forEach((input) => {
      input.setCustomValidity("批次内本地 ID 不能重复");
      input.classList.add("is-duplicate");
    });
    return duplicates[0] || null;
  }

  function sourceModelsPayload() {
    return Array.from(sourceUI.cards.querySelectorAll(".source-model-card")).map((card) => {
      const values = modelCardValues(card);
      const price = {};
      let hasPrice = false;
      ["hit", "miss", "out", "write"].forEach((name) => {
        const raw = String(values["price_" + name] || "").trim();
        if (raw !== "") {
          price[name] = Number(raw);
          hasPrice = true;
        }
      });
      const maxOutputRaw = String(values.max_output_tokens || "").trim();
      return {
        id: String(values.id || "").trim(),
        display_name: String(values.display_name || "").trim(),
        api_model: String(values.api_model || "").trim(),
        context: Number(values.context),
        // 留空 → null：新建时不下发，编辑时清除已有上限
        max_output_tokens: maxOutputRaw === "" ? null : Number(maxOutputRaw),
        reasoning_compatibility_group: String(values.reasoning_compatibility_group || "").trim(),
        supports_vision: values.supports_vision === true,
        supports_image_generation: values.supports_image_generation === true,
        supports_file_api: values.supports_file_api === true,
        supports_audio: values.supports_audio === true,
        supports_video: values.supports_video === true,
        price: hasPrice ? price : null,
      };
    });
  }

  /* 按当前模式组装请求：create/append 走 POST，edit-* 走 PATCH 部分更新 */
  function sourceSubmitPlan() {
    const sharedFields = sourceUI.form.elements;
    if (sourceMode.type === "edit-proxy") {
      return {
        url: "/api/model-sources/" + encodeURIComponent(sourceMode.sourceId),
        method: "PATCH",
        payload: sourceProxy.payload(),
        pending: "正在保存网络设置…",
        done: "已保存网络设置。",
      };
    }
    if (sourceMode.type === "edit-source") {
      const clearKey = sharedFields.namedItem("clear_api_key").checked;
      const apiKey = sharedFields.namedItem("api_key").value;
      const payload = {
        name: sharedFields.namedItem("name").value.trim(),
        endpoint: sharedFields.namedItem("endpoint").value.trim(),
        api_type: sharedFields.namedItem("api_type").value,
        clear_api_key: clearKey,
        ...sourceProxy.payload(true),
      };
      if (!clearKey && apiKey) payload.api_key = apiKey;
      return {
        url: "/api/model-sources/" + encodeURIComponent(sourceMode.sourceId),
        method: "PATCH",
        payload,
        pending: "正在保存连接源…",
        done: "已保存连接源。",
      };
    }
    if (sourceMode.type === "edit-model") {
      const [model] = sourceModelsPayload();
      return {
        url: "/api/models/" + encodeURIComponent(sourceMode.modelId),
        method: "PATCH",
        payload: model,
        pending: "正在保存模型…",
        done: "已保存模型。",
      };
    }
    const models = sourceModelsPayload();
    if (sourceMode.type === "append") {
      return {
        url: "/api/model-sources/" + encodeURIComponent(sourceMode.sourceId) + "/models",
        method: "POST",
        payload: { models },
        pending: `正在添加 ${models.length} 个模型…`,
        done: `已添加 ${models.length} 个模型。`,
      };
    }
    return {
      url: "/api/model-sources",
      method: "POST",
      payload: {
        name: sharedFields.namedItem("name").value.trim(),
        endpoint: sharedFields.namedItem("endpoint").value.trim(),
        api_type: sharedFields.namedItem("api_type").value,
        api_key: sharedFields.namedItem("api_key").value,
        ...sourceProxy.payload(),
        models,
      },
      pending: `正在添加 ${models.length} 个模型…`,
      done: `已添加 ${models.length} 个模型。`,
    };
  }

  async function submitModelSource(event) {
    event.preventDefault();
    const duplicate = sourceMode.type === "edit-model" ? null : duplicateModelIdInput();
    if (duplicate) {
      setSourceStatus("批次内存在重复的本地 ID，请修改后再提交。", "error");
      duplicate.focus();
      duplicate.reportValidity();
      return;
    }
    if (!sourceUI.createFields.hidden && !sourceProxy.validate()) return;
    if (!sourceUI.form.reportValidity()) return;

    const plan = sourceSubmitPlan();
    const submittedMode = sourceMode.type;
    const submittedSourceId = sourceMode.sourceId;
    const submittedModelId = sourceMode.modelId;
    const busyControls = Array.from(sourceUI.form.querySelectorAll("button, input, select"))
      .filter((control) => !control.disabled);
    busyControls.forEach((control) => { control.disabled = true; });
    sourceUI.form.setAttribute("aria-busy", "true");
    setSourceStatus(plan.pending, "loading");
    try {
      await sourceRequest(plan.url, {
        method: plan.method,
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(plan.payload),
      });
      sourceProxy.clear();
      await refreshSourceData();
      const updated = state.sources.find(
        (source) => String(source.id) === String(submittedSourceId),
      );
      if (submittedMode === "append") {
        if (updated) setAppendSourceMode(updated, false);
        else setCreateSourceMode(false);
      } else if (submittedMode === "edit-source" || submittedMode === "edit-proxy") {
        if (updated) setEditSourceMode(updated, false);
        else setCreateSourceMode(false);
      } else if (submittedMode === "edit-model") {
        const model = updated && (updated.models || []).find(
          (item) => String(item.id) === String(submittedModelId),
        );
        if (updated && model) setEditModelMode(updated, model, false);
        else setCreateSourceMode(false);
      } else {
        setCreateSourceMode(false);
      }
      setSourceStatus(plan.done, "success");
      announce(plan.done);
    } catch (error) {
      setSourceStatus(error.message, "error");
    } finally {
      busyControls.forEach((control) => {
        if (control.isConnected) control.disabled = false;
      });
      syncSharedFields();
      sourceUI.form.removeAttribute("aria-busy");
      updateSourceModelCards();
    }
  }

  function openSourceDialog() {
    if (authBlocked()) return;
    clearTimeout(sourceCloseTimer);
    sourceLastFocus = document.activeElement;
    setSettingsTab(activeSettingsTab);
    setCreateSourceMode(false);
    sourceUI.dialog.hidden = false;
    requestAnimationFrame(() => {
      sourceUI.dialog.classList.add("show");
      let first = sourceUI.form.elements.namedItem("name");
      if (activeSettingsTab === "roles") first = rolesUI.create;
      else if (activeSettingsTab === "skills") first = skillUI.package;
      else if (activeSettingsTab === "permission") first = permUI.form.querySelector('input[name="permMode"]:checked');
      else if (activeSettingsTab === "highlight") first = hlUI.add;
      else if (activeSettingsTab === "title") first = titleUI.select;
      else if (activeSettingsTab === "security") first = sourceUI.securityPanel.querySelector("button");
      else if (activeSettingsTab === "personalization") {
        window.NyaliPersonalization?.focus();
        return;
      }
      if (first) first.focus();
    });
    setSourceStatus("正在读取连接源…", "loading");
    loadSources(true)
      .then(() => setSourceStatus("连接源已更新。", "success"))
      .catch((error) => setSourceStatus("无法读取连接源：" + error.message, "error"));
  }

  function closeSourceDialog() {
    const personalization = window.NyaliPersonalization;
    if (personalization?.isDirty()) {
      if (personalization.isBusy()) return;
      if (!window.confirm("个性化设置尚未保存。确定放弃更改？\n选择取消可返回设置并保存。")) {
        setSettingsTab("personalization");
        window.NyaliPersonalization?.focus();
        return;
      }
      personalization.cancel();
    }
    sourceProxy.clear();
    planProxy.reset();
    window.NyaliAuth.stopCamera();
    sourceUI.dialog.classList.remove("show");
    if (prefersReducedMotion) {
      sourceUI.dialog.hidden = true;
    } else {
      clearTimeout(sourceCloseTimer);
      sourceCloseTimer = setTimeout(() => {
        if (!sourceUI.dialog.classList.contains("show")) sourceUI.dialog.hidden = true;
      }, 220);
    }
    const returnTarget = sourceLastFocus && sourceLastFocus.isConnected ? sourceLastFocus : els.settingsBtn;
    returnTarget.focus();
  }

  function trapSourceDialogFocus(event) {
    if (event.key !== "Tab" || sourceUI.dialog.hidden || !document.getElementById("auth-root").hidden) return;
    const focusable = Array.from(
      sourceUI.panel.querySelectorAll('button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), summary, [tabindex]:not([tabindex="-1"])'),
    ).filter((node) => (
      !node.hidden && node.getAttribute("aria-hidden") !== "true" && node.getClientRects().length > 0
    ));
    if (!focusable.length) return;
    const first = focusable[0];
    const last = focusable[focusable.length - 1];
    if (event.shiftKey && document.activeElement === first) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault();
      first.focus();
    }
  }

  resetSourceModelCards();
  sourceUI.form.elements.namedItem("api_type").addEventListener("change", () => {
    sourceUI.cards.querySelectorAll(".source-model-card").forEach(syncSourceCapabilities);
  });
  sourceUI.form.addEventListener("submit", submitModelSource);
  skillUI.form.addEventListener("submit", installSkill);
  sourceUI.tabs.forEach((tab, index) => {
    tab.addEventListener("click", () => setSettingsTab(tab.dataset.settingsTab));
    tab.addEventListener("keydown", (event) => {
      const last = sourceUI.tabs.length - 1;
      const next = { ArrowLeft: index === 0 ? last : index - 1, ArrowRight: index === last ? 0 : index + 1, Home: 0, End: last }[event.key];
      if (next === undefined) return;
      event.preventDefault();
      const target = sourceUI.tabs[next];
      setSettingsTab(target.dataset.settingsTab);
      target.focus();
    });
  });
  permUI.form.addEventListener("submit", savePermission);
  hlUI.form.addEventListener("submit", saveHighlight);
  hlUI.add.addEventListener("click", () => { addHlGroup(null, true); setHlStatus(""); });
  saUI.form.addEventListener("submit", saveSubagent);
  saUI.add.addEventListener("click", () => { addSaRow(null, true); setSaStatus(""); });
  titleUI.form.addEventListener("submit", saveTitleSettings);
  titleUI.select.addEventListener("change", () => setTitleStatus(""));
  rolesUI.form.addEventListener("submit", submitRoleEditor);
  rolesUI.create.addEventListener("click", () => {
    if (rolesBusy || !allowRoleSwitch()) return;
    startRoleCreate();
    rolesUI.displayName.focus();
  });
  rolesUI.cancel.addEventListener("click", cancelRoleEdit);
  rolesUI.archive.addEventListener("click", () => roleLifecycleAction("archive"));
  rolesUI.restore.addEventListener("click", () => roleLifecycleAction("restore"));
  rolesUI.reset.addEventListener("click", () => roleLifecycleAction("reset"));
  permUI.form.addEventListener("change", (event) => {
    if (event.target && event.target.name === "permMode") {
      syncPermForm();
      setPermStatus("");
    }
  });
  skillUI.clearSelected.addEventListener("click", () => {
    selectedManualSkill = null;
    renderSelectedManualSkill();
    els.input.focus();
  });
  sourceUI.addModel.addEventListener("click", () => addSourceModelCard({}, true));
  sourceUI.fetchModels.addEventListener("click", () => { void fetchRemoteModels(); });
  function requestPlanAction(payload) {
    return sourceRequest("/api/model-sources/chatgpt", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify(payload),
    });
  }

  const planPanel = $("#planLogin");
  $("#planProfile").addEventListener("input", () => planProxy.reset());
  planPanel.addEventListener("click", async (event) => {
    const action = event.target.dataset.plan;
    if (!action) return;
    const profile = $("#planProfile").value.trim();
    const status = $("#planStatus");
    if (action === "logout" && !window.confirm("退出 ChatGPT 账号 " + profile + "？后续套餐请求将停止。")) return;
    if (action === "login" && !planProxy.validate()) return;
    const cancel = planPanel.querySelector('[data-plan="cancel"]');
    const send = () => requestPlanAction(action === "login"
      ? { action, profile, consent: $("#planConsent").checked, ...planProxy.payload() }
      : { action, profile });
    if (action === "cancel") {
      planProxy.reset();
      try { await send(); } catch (error) { status.textContent = error.message; }
      return;
    }
    const fields = planPanel.querySelectorAll('input, select, button:not([data-plan="cancel"])');
    fields.forEach((field) => { field.disabled = true; });
    cancel.hidden = action !== "login";
    status.textContent = action === "login" ? "请在系统浏览器中授权，5 分钟内有效。" : "正在处理…";
    try {
      const result = await send();
      if (action === "login") planProxy.reset();
      await refreshSourceData();
      status.textContent = result.message;
    } catch (error) {
      status.textContent = error.message;
    } finally {
      fields.forEach((field) => { field.disabled = false; });
      planProxy.sync();
      cancel.hidden = true;
      $("#planConsent").checked = false;
    }
  });
  sourceUI.newMode.addEventListener("click", () => setCreateSourceMode(true));
  sourceUI.dialog.addEventListener("click", (event) => {
    if (event.target.closest("[data-source-close]")) closeSourceDialog();
  });
  document.addEventListener("keydown", (event) => {
    if (sourceUI.dialog.hidden || !document.getElementById("auth-root").hidden) return;
    if (event.key === "Escape") {
      event.preventDefault();
      closeSourceDialog();
      return;
    }
    trapSourceDialogFocus(event);
  });

  /* 重置上下文统计（新建 / 切换 / 删除会话时调用） */
  function resetUsage() {
    state.usage = {
      tokens: 0, hit: 0, miss: 0, completion: 0, write: 0,
      totalHit: 0, totalMiss: 0, totalCompletion: 0, totalWrite: 0,
      cacheKnown: true, cacheUnknownTokens: 0, totalCacheUnknownTokens: 0,
      cost: 0, history: [],
    };
    renderCtx();
    tokenDetailAlert.render();
    foldReset();
  }

  /* 从会话记录恢复用量摘要（刷新 / 重进会话后保持上下文与开销显示；
     cost 由后端按实际使用模型单价累计，直接读取，不再本地计算） */
  function restoreUsage(conv) {
    const u = (conv && conv.usage) || null;
    if (!u) {
      resetUsage();
      return;
    }
    state.usage = {
      tokens: Number(u.tokens) || 0,
      hit: Number(u.hit) || 0,
      miss: Number(u.miss) || 0,
      cacheKnown: u.cache_known !== false,
      cacheUnknownTokens: Number(u.cache_unknown_tokens) || 0,
      totalCacheUnknownTokens: Number(u.total_cache_unknown_tokens) || 0,
      completion: Number(u.completion) || 0,
      write: Number(u.write) || 0,
      totalHit: Number(u.total_hit) || 0,
      totalMiss: Number(u.total_miss) || 0,
      totalCompletion: Number(u.total_completion) || 0,
      totalWrite: Number(u.total_write) || 0,
      cost: Number(u.total_cost) || 0,
      costComplete: u.cost_complete == null ? u.total_cost != null : u.cost_complete,
      unknownCostAttempts: Number(u.unknown_cost_attempts) || 0,
      history: Array.isArray(u.history) ? u.history.map(normalizeUsageRow) : [],
    };
    renderCtx();
    tokenDetailAlert.render();
  }

  /* 渲染底部用量卡：三段条（最新一轮 hit / miss / out，按上下文上限折算）+
     左：累计缓存命中率；右：最新一轮 hit + miss + out；下：本会话开销。
     不画图例、不显示 “= x tokens”；数值经 title / aria-valuetext 提供。 */
  function renderCtx() {
    const u = state.usage;
    const bar = WB.usage.contextBar(u, state.ctxLimit);
    els.ctxUsed.textContent = bar.usedText;
    els.ctxDetail.textContent = bar.detailText;
    els.ctxDetail.title = bar.detailTitle;
    /* 开销金额：仅数值变化时触发上浮高亮动画（remove + 强制回流 + add 重播） */
    const costText = costLabel(u.cost, u.costComplete, u.unknownCostAttempts);
    if (els.ctxCost.textContent !== costText) {
      els.ctxCost.textContent = costText;
      els.ctxCost.classList.remove("bump");
      void els.ctxCost.offsetWidth; /* 强制回流，保证动画可重播 */
      els.ctxCost.classList.add("bump");
    }
    els.ctxHitRate.textContent = bar.hitRate.text;
    els.ctxHitRate.classList.toggle("is-low", bar.hitRate.low);
    if (els.ctxHitRateWrap) els.ctxHitRateWrap.title = "累计缓存命中率：" + bar.hitRate.title;
    bar.segments.forEach((seg) => {
      const node = els.ctxSegs.find((item) => item.dataset.seg === seg.key);
      if (!node) return;
      node.style.width = seg.width + "%";
      node.classList.toggle("is-unclassified", !!seg.unclassified);
      node.title = seg.title;
    });
    els.ctxBar.classList.toggle("warn", bar.warn);
    els.ctxBar.setAttribute("aria-valuemax", String(bar.limit));
    els.ctxBar.setAttribute("aria-valuenow", String(bar.tokens));
    els.ctxBar.setAttribute("aria-valuetext", bar.valueText);
  }

  /* ---------- 上下文折叠（GET / POST / DELETE /api/conversations/<cid>/compact） ----------
     折叠只改「发给模型的视图」：折叠线之前的每一「轮」（一次模型回复及其工具调用）里，
     较大的工具输出与大参数被清空、旧回合的思考被移除；数据库里的消息原文与本页回放都不变，
     最后一轮永远受保护。入口是上下文标题旁的小按钮，点击后在按钮旁弹出小窗。
     滑条 = 折叠线 k（0 = 不折叠）。大纲由 GET 一次取回，拖动时在本地累加估算节省量，
     与后端 describe 的统计口径一致，无需逐次请求。会话运行中不能改折叠线（需先停止）。 */
  const fold = {
    outline: null,    // GET 返回的大纲；null = 尚未获取 / 已失效
    info: null,       // 服务端折叠线描述（compaction）；仅轻量读取时只有 {active}
    k: 0,             // 滑条当前值（尚未应用）
    touched: false,   // 用户拖动过滑条：刷新时保留其位置而不是回弹到已应用值
    open: false,
    pending: false,   // 写请求进行中
    seq: 0,           // 请求序号：丢弃切换会话后到达的过期响应
    status: "",
    statusError: false,
  };

  function foldActive() {
    return !!(fold.info && fold.info.active);
  }

  function foldApplied() {
    return foldActive() ? Number(fold.info.fold_before_round) || 0 : 0;
  }

  function foldMax() {
    return fold.outline ? Math.max(0, (Number(fold.outline.total_rounds) || 1) - 1) : 0;
  }

  /* 折叠线设为 k 时被折叠的工具调用次数 = 轮 [0,k) 的 tool_calls 之和。
     不显示 token 估算：字符到 token 的比例随语言 / 代码 / JSON 差异很大，粗估会严重失真。 */
  function foldToolCalls(k) {
    if (!fold.outline) return 0;
    let calls = 0;
    for (const round of fold.outline.rounds.slice(0, k)) calls += Number(round.tool_calls) || 0;
    return calls;
  }

  function setFoldStatus(text, isError = false) {
    fold.status = text || "";
    fold.statusError = !!isError;
  }

  /* 小窗定位：fixed 定位在按钮上方（放不下则放下方），并夹在视口内，不被右栏 overflow 裁切 */
  function positionFold() {
    if (!fold.open) return;
    const pop = els.foldPopover;
    const rect = els.foldBtn.getBoundingClientRect();
    const gap = 8;
    const width = pop.offsetWidth;
    const height = pop.offsetHeight;
    let left = Math.min(Math.max(gap, rect.left), window.innerWidth - width - gap);
    left = Math.max(gap, left);
    let top = rect.top - height - gap;
    if (top < gap) top = Math.min(rect.bottom + gap, Math.max(gap, window.innerHeight - height - gap));
    pop.style.left = left + "px";
    pop.style.top = top + "px";
  }

  function renderFold() {
    const show = !!state.convId;
    els.foldBtn.hidden = !show;
    if (!show) {
      els.foldPopover.hidden = true;
      fold.open = false;
      return;
    }
    const active = foldActive();
    const applied = foldApplied();
    els.foldDot.hidden = !active;
    els.foldBtn.title = active
      ? "折叠上下文（已折叠" + (applied > 0 ? " " + applied + " 轮" : "") + "）"
      : "折叠上下文";
    els.foldBtn.setAttribute("aria-label", els.foldBtn.title);
    els.foldBtn.setAttribute("aria-expanded", String(fold.open));
    els.foldPopover.hidden = !fold.open;
    if (!fold.open) return;

    const max = foldMax();
    const locked = state.busy || state.readOnly || fold.pending;
    const k = Math.min(fold.k, max);
    els.foldSlider.max = String(max);
    els.foldSlider.value = String(k);
    els.foldSlider.disabled = locked || !fold.outline || max === 0;
    els.foldSlider.setAttribute("aria-valuetext", k === 0 ? "不折叠" : "折叠前 " + k + " 轮");
    els.foldMaxLabel.textContent = max > 0 ? "折叠前 " + max + " 轮" : "—";

    if (!fold.outline) {
      els.foldSummary.textContent = "读取中…";
      els.foldCursor.textContent = "";
    } else if (max === 0) {
      els.foldSummary.textContent = "目前只有 1 轮，暂无可折叠内容。";
      els.foldCursor.textContent = "";
    } else if (k === 0) {
      els.foldSummary.textContent = "不折叠。向右拖动，选择折叠到哪一轮之前。";
      els.foldCursor.textContent = "";
    } else {
      els.foldSummary.textContent = "折叠第 1–" + k + " 轮（含 " + foldToolCalls(k) + " 次工具调用）"
        + (k === applied ? " · 当前生效" : "");
      const round = fold.outline.rounds[k];
      const parts = ["折叠线：第 " + (k + 1) + " 轮起保持原样"];
      if (round && round.preview) parts.push("「" + round.preview + "」");
      if (round && round.tools && round.tools.length) parts.push("调用 " + round.tools.join("、"));
      if (round && round.current_turn) parts.push("（属当前回合，思考保留）");
      els.foldCursor.textContent = parts.join(" · ");
    }

    els.foldApply.disabled = locked || !fold.outline || max === 0 || k === applied;
    els.foldReset.disabled = locked || !active;

    let status = fold.status;
    let isError = fold.statusError;
    if (state.readOnly) {
      status = "只读会话不能调整折叠线。";
      isError = false;
    } else if (state.busy) {
      status = "会话运行中，请先点击「停止」，结束后才能调整折叠线。";
      isError = false;
    } else if (!status && fold.info && fold.info.stale) {
      status = "之前设定的折叠线因历史被编辑已失效，当前按原文发送；可重新设定。";
    }
    els.foldStatus.textContent = status;
    els.foldStatus.classList.toggle("is-error", isError);
    positionFold();
  }

  /* 重置（切出会话 / 新建会话）：丢弃数据并让在途响应作废 */
  function foldReset() {
    fold.seq += 1;
    fold.outline = null;
    fold.info = null;
    fold.k = 0;
    fold.touched = false;
    fold.pending = false;
    fold.open = false;
    setFoldStatus("");
    renderFold();
  }

  async function foldFetchJson(cid, path, options) {
    const url = "/api/conversations/" + encodeURIComponent(cid) + path;
    const resp = await fetch(url, options);
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.error || "HTTP " + resp.status);
    return data;
  }

  /* 完整读取：折叠线 + 大纲（打开小窗时用） */
  async function foldFetch(cid) {
    const seq = ++fold.seq;
    try {
      const data = await foldFetchJson(cid, "/compact");
      if (seq !== fold.seq || state.convId !== cid) return;
      fold.outline = data.outline;
      fold.info = data.compaction;
      if (!fold.touched) fold.k = foldApplied();
    } catch (error) {
      if (seq !== fold.seq || state.convId !== cid) return;
      setFoldStatus("读取折叠状态失败：" + error.message, true);
    }
    renderFold();
  }

  /* 轻量读取：只从通用状态 KV 取折叠线是否生效，用于按钮上的小圆点（不加载整段会话） */
  async function foldLight(cid) {
    const seq = ++fold.seq;
    try {
      const data = await foldFetchJson(cid, "/state?namespace=compaction");
      if (seq !== fold.seq || state.convId !== cid) return;
      const row = (data.data || []).find((item) => item.key === "state");
      const value = row && row.value;
      fold.info = value && Number(value.prune_upto) > 0 ? { active: true } : { active: false };
    } catch (_) {
      return; // 小圆点是锦上添花，读取失败不打扰用户
    }
    renderFold();
  }

  /* 小窗打开时读完整数据；关闭时让大纲失效（下次打开重取）并只刷新小圆点 */
  function foldRefresh() {
    const cid = state.convId;
    if (!cid) return;
    if (fold.open) {
      void foldFetch(cid);
    } else {
      fold.outline = null;
      void foldLight(cid);
    }
  }

  function foldOnAdopt(cid) {
    foldReset();
    foldRefresh();
  }

  /* 运行状态变化：运行中禁用写操作；一次运行结束后消息 / 折叠线可能已变（模型申请并获批的
     fold_context 也会改折叠线），刷新一次 */
  function foldOnBusyChange(busy) {
    renderFold();
    if (!busy) foldRefresh();
  }

  function foldSetOpen(open, restoreFocus = false) {
    if (open && !state.convId) return;
    fold.open = open;
    renderFold();
    if (open) {
      positionFold();
      if (!fold.outline) void foldFetch(state.convId);
      requestAnimationFrame(() => {
        positionFold();
        if (!els.foldSlider.disabled) els.foldSlider.focus();
      });
    } else {
      foldRefresh();
      if (restoreFocus) els.foldBtn.focus();
    }
  }

  async function foldSubmit(method, body, successText) {
    const cid = state.convId;
    if (!cid || fold.pending || state.busy || state.readOnly) return;
    fold.pending = true;
    setFoldStatus("处理中…");
    renderFold();
    try {
      const options = { method };
      if (body) {
        options.headers = { "Content-Type": "application/json" };
        options.body = JSON.stringify(body);
      }
      const data = await foldFetchJson(cid, "/compact", options);
      const text = successText(data.compaction || {});
      setFoldStatus(text);
      announce(text);
      fold.touched = false;
    } catch (error) {
      setFoldStatus("折叠失败：" + error.message, true);
    } finally {
      fold.pending = false;
    }
    if (state.convId === cid) await foldFetch(cid);
    else renderFold();
  }

  function foldApply() {
    const k = fold.k;
    void foldSubmit("POST", { fold_before_round: k }, (info) => (
      k === 0
        ? "已撤销折叠，下一次请求回到原文。"
        : "已折叠前 " + info.fold_before_round + " 轮：" + info.folded_tool_outputs
          + " 条工具输出、" + info.folded_arguments + " 处大参数、" + info.dropped_reasoning
          + " 段思考，下一次请求生效。"
    ));
  }

  function foldUndo() {
    void foldSubmit("DELETE", null, () => "已撤销折叠，下一次请求回到原文。");
  }

  els.foldBtn.addEventListener("click", () => foldSetOpen(!fold.open));
  els.foldClose.addEventListener("click", () => foldSetOpen(false, true));
  els.foldSlider.addEventListener("input", () => {
    fold.k = Number(els.foldSlider.value) || 0;
    fold.touched = true;
    setFoldStatus("");
    renderFold();
  });
  els.foldApply.addEventListener("click", foldApply);
  els.foldReset.addEventListener("click", foldUndo);
  /* 点击小窗与按钮之外的区域、按 Esc 关闭；写请求进行中不关闭，避免丢失结果提示 */
  document.addEventListener("pointerdown", (event) => {
    if (!fold.open || fold.pending) return;
    if (els.foldPopover.contains(event.target) || els.foldBtn.contains(event.target)) return;
    foldSetOpen(false);
  });
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape" || !fold.open || fold.pending) return;
    event.stopPropagation();
    foldSetOpen(false, true);
  });
  window.addEventListener("resize", positionFold);
  window.addEventListener("scroll", positionFold, true);

  /* 每个流式请求结束（usage 段，任意 finish_reason）：
     上下文占用 = 最新一轮 total_tokens（含先前全部内容，工具调用轮同样刷新）；
     开销 = 后端按实际使用模型单价累计的 total_cost，随 usage 段下发，直接展示 */
  function costLabel(cost, complete, unknown = 0) {
    if (!Number.isFinite(cost)) return "费用未知";
    // 旧记录已有价格但未带完整性字段，沿用后端 known 语义；仅明确缺失才标未知。
    return "¥" + (cost >= 1 ? cost.toFixed(2) : cost.toFixed(4))
      + (complete !== false && !unknown ? "" : " + 未知" + (unknown ? `（${unknown} 次）` : ""));
  }

  function normalizeUsageRow(item) {
    const row = { ...item };
    if (row.unknown === true || row.tokens_known === false) {
      row.tokens_known = false;
      for (const key of ["tokens", "hit", "miss", "completion", "write"]) row[key] = null;
    }
    return row;
  }

  function updateSubagentCost(sa, u) {
    if (!sa) return;
    const value = u.task_cost != null ? u.task_cost : u.cost;
    if (value != null && Number.isFinite(Number(value))) sa.cost = Number(value);
    if (u.cost_complete != null) sa.costComplete = u.cost_complete;
    if (u.unknown_cost_attempts != null) sa.unknownCostAttempts = Number(u.unknown_cost_attempts) || 0;
    if (u.model) sa.model = u.model;
    if (u.model && sa.controls) sa.controls.update({ model: u.model });
    sa.costEl.textContent = costLabel(sa.cost, sa.costComplete, sa.unknownCostAttempts);
    sa.costEl.title = (sa.model || "模型未知") + " · " + sa.costEl.textContent + " · 累计已知费用；未知费用不计为免费";
  }

  /* 计费飘字：本轮计费到账时，“+ ¥xxx” 从开销金额处绿色上浮淡出（与金额 bump 动画并行） */
  function spawnCostFloat(delta) {
    if (!(delta > 0) || prefersReducedMotion) return;
    const host = els.ctxCost.parentElement;
    if (!host) return;
    const text = delta < 0.0001 ? "<0.0001" : (delta >= 1 ? delta.toFixed(2) : delta.toFixed(4));
    const node = el("span", "cost-float", "+ ¥" + text);
    node.setAttribute("aria-hidden", "true");
    node.style.right = (Math.random() * 14).toFixed(0) + "px"; // 连续计费时错开，避免完全重叠
    host.appendChild(node);
    const remove = () => node.remove();
    node.addEventListener("animationend", remove, { once: true });
    setTimeout(remove, 2200);
  }

  function onUsage(turn, seg) {
    const costBefore = Number(state.usage.cost) || 0;
    onUsageInner(turn, seg);
    // 回放 / 历史快照不是新计费，不飘字；只在费用确有增长时飘
    const root = turn.parentTurn || turn;
    if (!root.replaying && !turn.historical) {
      spawnCostFloat((Number(state.usage.cost) || 0) - costBefore);
    }
  }

  function onUsageInner(turn, seg) {
    const u = seg.usage || {};
    const sub = u.scope === "subagent" || !!turn.parentTurn;
    if (sub) updateSubagentCost(turn.subagentRecord, u);
    if (turn.historical) return;
    const unknown = u.unknown === true || u.tokens_known === false;
    const hit = unknown ? null : Number(u.prompt_cache_hit_tokens) || 0;
    const miss = unknown ? null : Number(u.prompt_cache_miss_tokens) || 0;
    const cacheKnown = !unknown && u.cache_known !== false;
    const cacheUnknownTokens = Number(u.cache_unknown_tokens) || 0;
    const comp = unknown ? null : Number(u.completion_tokens) || 0;
    const write = unknown ? null : Number(u.prompt_cache_write_tokens) || 0;
    const total = unknown ? null : Number(u.total_tokens) || 0;
    const history = state.usage.history;
    const index = u.turn_index != null ? Number(u.turn_index) : null;
    const invocation = u.invocation_id || null;
    // invocation_id 或全会话 turn_index 是账本主键，快照重放只能 upsert，不能 +=。
    const existing = history.findIndex((item) => (invocation && item.invocation_id === invocation)
      || (index != null && Number(item.index) === index));
    const previous = existing >= 0 ? history[existing] : null;
    if (invocation || index != null) {
      const row = {
        index: index == null ? (previous ? previous.index : history.length + 1) : index,
        invocation_id: invocation, scope: sub ? "subagent" : "main", scope_id: u.scope_id,
        label: u.turn_label || (sub ? "子代理调用" : "模型调用"), model: u.model || els.modelSel.value,
        context_limit: Number(u.context_limit) || state.ctxLimit,
        tokens: total, hit, miss, completion: comp, write,
        cache_known: cacheKnown, cache_unknown_tokens: cacheUnknownTokens,
        unknown, tokens_known: !unknown, unknown_reason: u.unknown_reason,
        cost: u.turn_cost != null && Number.isFinite(Number(u.turn_cost)) ? Number(u.turn_cost) : null,
        cost_complete: u.cost_complete, unknown_cost_attempts: u.unknown_cost_attempts,
      };
      if (existing >= 0) history[existing] = row;
      else history.push(row);
      // 兼容旧服务：只有明确主键才能差量累计，防止恢复重放双计。
      // 未知用量不参与差量：同一 invocation 由「已知」被改写成「未知」时，
      // 倒扣旧值会把累计水位改小（等于宣称这次请求退了 token）。
      if (!u.session_usage && !unknown && !sub) {
        state.usage.totalCacheUnknownTokens += cacheUnknownTokens - (Number(previous?.cache_unknown_tokens) || 0);
        state.usage.totalHit += hit - (previous ? Number(previous.hit) || 0 : 0);
        state.usage.totalMiss += miss - (previous ? Number(previous.miss) || 0 : 0);
        state.usage.totalCompletion += comp - (previous ? Number(previous.completion) || 0 : 0);
        state.usage.totalWrite += write - (previous ? Number(previous.write) || 0 : 0);
      }
    }
    if (!sub && !unknown && [u.total_tokens, u.prompt_cache_hit_tokens,
      u.prompt_cache_miss_tokens, u.completion_tokens, u.prompt_cache_write_tokens].some((n) => n != null)) {
      Object.assign(state.usage, { tokens: total, hit, miss, cacheKnown, cacheUnknownTokens, completion: comp, write });
    }
    const summary = u.session_usage;
    if (summary) {
      // 子 raw usage 不代表主上下文；但 session_usage 是主上下文权威摘要。
      // 部分旧摘要没带水位时保持原值，不能把缺失字段强制写成 0。
      const fields = { tokens: "tokens", hit: "hit", miss: "miss", completion: "completion", write: "write",
        cache_unknown_tokens: "cacheUnknownTokens", total_cache_unknown_tokens: "totalCacheUnknownTokens",
        total_hit: "totalHit", total_miss: "totalMiss", total_completion: "totalCompletion",
        total_write: "totalWrite", total_cost: "cost" };
      Object.entries(fields).forEach(([key, target]) => {
        if (summary[key] != null && Number.isFinite(Number(summary[key]))) state.usage[target] = Number(summary[key]);
      });
      if (summary.cache_known != null) state.usage.cacheKnown = summary.cache_known;
      if (summary.cost_complete != null) state.usage.costComplete = summary.cost_complete;
      else if (summary.total_cost != null) state.usage.costComplete = true;
      state.usage.unknownCostAttempts = Number(summary.unknown_cost_attempts) || 0;
    } else if (!sub) {
      if (u.total_cost != null) state.usage.cost = Number(u.total_cost) || 0;
      if (u.cost_complete != null) state.usage.costComplete = u.cost_complete;
      else if (u.total_cost != null) state.usage.costComplete = true;
      state.usage.unknownCostAttempts = Number(u.unknown_cost_attempts) || 0;
    }
    renderCtx();
    tokenDetailAlert.render();
  }

  /* 当前会话元信息：标题可修改；cwd 展示实际会话目录。旧会话 cwd 为空时，
     后端会回退为服务工作目录，前端同步展示该有效值而不是空白。 */
  function renderConversationInfo() {
    const conv = state.convId && state.conv ? state.conv : null;
    els.conversationInfo.hidden = !conv;
    els.renameConversationBtn.disabled = !conv || state.readOnly;
    els.conversationReadonly.hidden = !(conv && state.readOnly);
    els.conversationReadonly.textContent = conv && state.readOnly
      ? "该角色已退役：这段历史可以查看、复制和删除，但不能继续对话、编辑或修改设置。"
      : "";
    if (!conv) {
      els.conversationTitle.textContent = "新对话";
      els.conversationCwd.textContent = "";
      els.conversationCwd.parentElement.title = "会话工作目录";
      return;
    }
    const title = (conv.title || "").trim() || "新对话";
    const fallbackCwd = state.cwdOptions && state.cwdOptions.current;
    const cwd = (conv.cwd || "").trim() || fallbackCwd || "未设置（使用服务工作目录）";
    els.conversationTitle.textContent = title;
    els.conversationTitle.title = title;
    els.conversationCwd.textContent = cwd;
    els.conversationCwd.parentElement.title = "会话工作目录：" + cwd;
  }

  /* Agent 简介卡：角色名 / 简介 / 可用工具 tokens / 头像占位字符。
     未进入会话（state.role 为空）时显示引导占位。 */
  function renderAgentRail() {
    renderConversationInfo();
    const info = state.roles[state.role] || null;
    if (!info) {
      const retired = !!(state.convId && state.readOnly && state.role);
      els.agentName.textContent = retired ? roleName(state.role) : "—";
      els.agentDesc.textContent = retired
        ? "这个角色已从当前版本退役，只保留历史会话供查看。"
        : "新建对话并选择一位 Agent 后，这里会展示 TA 的详情。";
      els.agentAvatarGlyph.textContent = retired ? (roleName(state.role)[0] || "?").toUpperCase() : "?";
      renderAgentProgress(null);
      railRender();
      return;
    }
    const displayName = roleName(state.role);
    els.agentName.textContent = displayName;
    els.agentDesc.textContent = info.description || "";
    els.agentAvatarGlyph.textContent = (displayName[0] || "?").toUpperCase();
    renderAgentProgress(state.role);
    railRender();
  }

  /* 状态卡：不同 ScenarioPrompt 的专属状态面板以后在这里按 role 填充。
     当前留空（通用 state 流段按 namespace 分发渲染，见 onState）。 */
  function renderAgentProgress(role) {
    // TODO: 后续根据 role 渲染专属状态面板（当前留空）
  }

  /* ---------- 历史会话（左侧栏） ---------- */

  /* 相对时间：刚刚 / N 分钟前 / N 小时前 / N 天前 / 日期 */
  function timeAgo(ts) {
    if (!ts) return "";
    const diff = Date.now() / 1000 - ts;
    if (diff < 60) return "刚刚";
    if (diff < 3600) return Math.floor(diff / 60) + " 分钟前";
    if (diff < 86400) return Math.floor(diff / 3600) + " 小时前";
    if (diff < 86400 * 30) return Math.floor(diff / 86400) + " 天前";
    const d = new Date(ts * 1000);
    const pad = (n) => String(n).padStart(2, "0");
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
  }

  /* 运行标记以服务端为准：列表接口的 run_status；当前会话若正订阅着实时事件流，
     则用流里的运行状态（同样来自服务端）。不读本地「活跃会话」集合，避免陈旧标记。 */
  const ACTIVE_RUN_STATUSES = ["queued", "running", "waiting_input"];
  const RUN_LABELS = { queued: "排队中", running: "运行中", waiting_input: "等待回答" };

  function rowRunStatus(id, serverStatus) {
    if (id === state.convId && state.activeTurn && state.controller) {
      return ACTIVE_RUN_STATUSES.includes(state.run.status) ? state.run.status : "";
    }
    return ACTIVE_RUN_STATUSES.includes(serverStatus) ? serverStatus : "";
  }

  function applyRunMark(wrap) {
    const status = rowRunStatus(wrap.dataset.id, wrap.dataset.serverRun || "");
    wrap.classList.toggle("is-running", !!status);
    if (status) wrap.dataset.runStatus = status;
    else delete wrap.dataset.runStatus;
    const meta = wrap.querySelector(".conv-meta");
    let badge = wrap.querySelector(".conv-run-badge");
    if (status && !badge && meta) {
      badge = el("span", "conv-run-badge");
      /* 运行徽标插在预览之前（分组/只读徽标之后），次行行尾始终是时间 */
      meta.insertBefore(badge, meta.querySelector(".conv-preview") || meta.querySelector(".conv-time"));
    }
    if (badge) {
      badge.hidden = !status;
      badge.textContent = RUN_LABELS[status] || "";
    }
  }

  function syncConvRunMarks() {
    // 将已收到的服务端流状态保留给列表，离开会话不会丢掉扫光、也不必为此加快轮询。
    const observed = state.activeTurn && state.controller && state.run.runId;
    const status = ACTIVE_RUN_STATUSES.includes(state.run.status) ? state.run.status : "";
    if (observed) {
      state.conversations.forEach((c) => { if (c.id === state.convId) c.run_status = status; });
    }
    els.convList.querySelectorAll(".conv-item").forEach((wrap) => {
      if (observed && wrap.dataset.id === state.convId) wrap.dataset.serverRun = status;
      applyRunMark(wrap);
    });
  }

  function convItem(c) {
    const wrap = el("div", "conv-item" + (c.id === state.convId ? " active" : ""));
    wrap.dataset.id = c.id;
    wrap.dataset.serverRun = c.run_status || "";
    if (c.read_only) wrap.classList.add("is-readonly");

    const main = el("button", "conv-main");
    main.type = "button";
    if (multiMode) {
      /* 多选模式：点击切换选中，不打开会话；勾选圈排在最左，小云星让位 */
      wrap.classList.add("selectable");
      if (selectedIds.has(c.id)) wrap.classList.add("selected");
      main.setAttribute("aria-pressed", String(selectedIds.has(c.id)));
      main.appendChild(el("span", "conv-pick"));
      main.addEventListener("click", () => toggleSelect(c.id));
    } else {
      main.setAttribute("aria-pressed", String(c.id === state.convId));
      main.addEventListener("click", () => openConversation(c.id));
    }
    /* 首行只放标题：整行宽度都给标题，时间不再和它抢位置 */
    const body = el("span", "conv-body");
    const head = el("span", "conv-head");
    head.appendChild(el("span", "conv-title", c.title || "新对话"));
    body.appendChild(head);
    /* 次行：分组徽标 + 只读徽标 + 预览（弹性截断） + 时间（恒在行尾） */
    const meta = el("span", "conv-meta");
    /* 所属分组徽标：进入某分组视图时同组条目都一样，不再重复显示 */
    const owner = c.group_id ? state.groups.find((g) => g.id === c.group_id) : null;
    const redundant = state.groupView === "none" || (!!c.group_id && state.groupView === c.group_id);
    if (!redundant && (!c.group_id || owner)) {
      const tag = el(
        "span",
        "conv-group-tag" + (owner ? "" : " is-none"),
        owner ? owner.name : "未分组",
      );
      tag.title = owner ? "所属分组：" + owner.name : "未分组";
      meta.appendChild(tag);
    }
    if (c.read_only) {
      const ro = el("span", "conv-readonly-tag", "只读");
      ro.title = "角色已退役，只能查看历史";
      meta.appendChild(ro);
    }
    meta.appendChild(el("span", "conv-preview", c.last_message || ""));
    meta.appendChild(el("span", "conv-time", timeAgo(c.updated_at)));
    body.appendChild(meta);
    main.appendChild(body);
    wrap.appendChild(main);
    applyRunMark(wrap);

    /* 删除按钮已移除（预留位置：以后放到其它地方再接入 conv-del / removeConversation） */
    return wrap;
  }

  /* 会话时间分组顺序：今天 / 昨天 / 本周 / 本月 / 更早 */
  const CONV_GROUPS = ["今天", "昨天", "本周", "本月", "更早"];

  /* 按会话时间戳（秒）归组：周一为一周起点，未来时间归「今天」 */
  function convGroupKey(ts) {
    if (!ts) return "更早";
    const d = new Date(ts * 1000);
    const now = new Date();
    const dayStart = (x) => new Date(x.getFullYear(), x.getMonth(), x.getDate()).getTime();
    const todayStart = dayStart(now);
    const start = dayStart(d);
    const dayDiff = Math.round((todayStart - start) / 86400000);
    if (dayDiff <= 0) return "今天";
    if (dayDiff === 1) return "昨天";
    const weekStart = todayStart - ((now.getDay() + 6) % 7) * 86400000; // 周一为一周起点
    if (start >= weekStart) return "本周";
    if (d.getFullYear() === now.getFullYear() && d.getMonth() === now.getMonth()) return "本月";
    return "更早";
  }

  function renderConvList() {
    els.convList.textContent = "";
    if (!state.conversations.length) {
      /* 空态文案跟随当前视图：全部 / 未分组 / 某个分组 */
      let empty = "还没有会话\n点上面的「新建对话」开始";
      if (state.groupView === "none") {
        empty = "没有未分组的对话\n所有对话都已归类";
      } else if (currentGroup()) {
        empty = "这个分组还没有对话\n在多选模式里把对话移进来";
      }
      els.convList.appendChild(el("p", "conv-empty", empty));
      return;
    }
    /* 按时间分组：每组一个分组容器（标签靠左 + 会话项），组与组之间留间距 */
    const sorted = [...state.conversations].sort((a, b) => (b.updated_at || 0) - (a.updated_at || 0));
    const buckets = new Map(CONV_GROUPS.map((g) => [g, []]));
    sorted.forEach((c) => {
      const key = convGroupKey(c.updated_at);
      (buckets.get(key) || buckets.get("更早")).push(c);
    });
    CONV_GROUPS.forEach((g) => {
      const items = buckets.get(g);
      if (!items.length) return;
      const group = el("div", "conv-group");
      group.appendChild(el("div", "conv-group-label", g));
      items.forEach((c) => group.appendChild(convItem(c)));
      els.convList.appendChild(group);
    });
    /* 分页：还有下一页时在列表尾部展示加载占位（滚动到底部触发加载） */
    if (state.convHasMore) {
      els.convList.appendChild(
        el("div", "conv-load-more", state.convLoading ? "正在加载…" : "上滑加载更多")
      );
    }
  }

  /* 只更新选中态（不重建列表，供打开会话时轻量同步） */
  function selectConv(id) {
    els.convList.querySelectorAll(".conv-item").forEach((item) => {
      const active = item.dataset.id === id;
      item.classList.toggle("active", active);
      const main = item.querySelector(".conv-main");
      if (main) main.setAttribute("aria-pressed", String(active));
    });
  }

  /* 标题 hover 滚动：只有被截断的标题才动。mouseover 时量一次溢出宽度，
     换算成 --roll-x / --roll-dur 交给 CSS 往返动画；mouseout 移除类即恢复省略号。
     事件委托挂在列表容器上，列表重建 / 搜索切换都不需要重新绑定。 */
  function startTitleRoll(item) {
    const title = item.querySelector(".conv-title");
    if (!title || title.classList.contains("rolling")) return;
    const dist = title.scrollWidth - title.clientWidth;
    if (dist <= 1) return;
    title.style.setProperty("--roll-x", -dist + "px");
    title.style.setProperty("--roll-dur", Math.max(1.2, dist / 45).toFixed(2) + "s");
    title.classList.add("rolling");
  }
  function stopTitleRoll(item) {
    const title = item.querySelector(".conv-title");
    if (title) title.classList.remove("rolling");
  }
  els.convList.addEventListener("mouseover", (event) => {
    const item = event.target.closest(".conv-item");
    if (item) startTitleRoll(item);
  });
  els.convList.addEventListener("mouseout", (event) => {
    const item = event.target.closest(".conv-item");
    if (item && !item.contains(event.relatedTarget)) stopTitleRoll(item);
  });

  /* ---------- 会话分组 ----------
     分组是左栏的一层导航：胶囊条列出「全部 / 未分组 / 各分组」，点击进入该
     视图，列表与搜索都带上 group 参数由后端过滤（GET /api/conversations?group=…）。
     会话与分组是单归属关系，group_id 为 null 即「未分组」。 */

  const GROUP_NAME_MAX = 40;
  const SHEET_FADE_MS = 180;

  /* 当前视图对应的分组对象；「全部 / 未分组」视图返回 null */
  function currentGroup() {
    return state.groups.find((g) => g.id === state.groupView) || null;
  }

  /* 列表 / 搜索请求的分组查询串（全部视图省略，保持与旧请求一致） */
  function groupQuery() {
    return state.groupView && state.groupView !== "all"
      ? "&group=" + encodeURIComponent(state.groupView)
      : "";
  }

  /* 通用轻量选择弹层：标题 + 说明 + 若干选项按钮（用于移入分组 / 删除分组） */
  function openChoiceSheet({ title, hint, options, onPick }) {
    const previousFocus = document.activeElement;
    const overlay = el("div", "sheet-overlay");
    const panel = el("section", "sheet-panel");
    panel.setAttribute("role", "dialog");
    panel.setAttribute("aria-modal", "true");
    panel.setAttribute("aria-label", title);
    panel.appendChild(el("h3", "sheet-title", title));
    if (hint) panel.appendChild(el("p", "sheet-hint", hint));

    const list = el("div", "sheet-list");
    let closing = false;

    function finishClose() {
      if (overlay.parentNode) overlay.parentNode.removeChild(overlay);
      if (previousFocus && previousFocus.isConnected) previousFocus.focus();
    }

    function close() {
      if (closing) return;
      closing = true;
      document.removeEventListener("keydown", onKey);
      overlay.classList.remove("visible");
      if (prefersReducedMotion) finishClose();
      else setTimeout(finishClose, SHEET_FADE_MS);
    }

    function onKey(event) {
      if (event.key === "Escape") {
        event.preventDefault();
        close();
      }
    }

    (options || []).forEach((opt) => {
      const btn = el("button", "sheet-item" + (opt.danger ? " sheet-item-danger" : ""));
      btn.type = "button";
      const body = el("span", "sheet-item-body");
      body.appendChild(el("span", "sheet-item-label", opt.label));
      if (opt.desc) body.appendChild(el("span", "sheet-item-desc", opt.desc));
      btn.appendChild(body);
      if (opt.badge !== undefined && opt.badge !== null) {
        btn.appendChild(el("span", "sheet-item-badge", String(opt.badge)));
      }
      if (opt.current) {
        btn.classList.add("is-current");
        btn.setAttribute("aria-current", "true");
      }
      btn.addEventListener("click", () => {
        close();
        if (onPick) onPick(opt.value);
      });
      list.appendChild(btn);
    });
    panel.appendChild(list);

    const cancel = el("button", "sheet-cancel", "取消");
    cancel.type = "button";
    cancel.addEventListener("click", close);
    panel.appendChild(cancel);

    overlay.appendChild(panel);
    overlay.addEventListener("click", (event) => {
      if (event.target === overlay) close();
    });
    document.addEventListener("keydown", onKey);
    document.body.appendChild(overlay);
    void overlay.offsetWidth;
    overlay.classList.add("visible");
    const first = list.querySelector("button") || cancel;
    first.focus();
  }

  /* 拉取分组列表与未分组计数；分组被外部删除时把视图退回「全部」 */
  async function loadGroups() {
    try {
      const resp = await fetch("/api/groups");
      if (!resp.ok) return;
      const data = await resp.json();
      state.groups = data.groups || [];
      state.ungroupedCount = data.ungrouped_count || 0;
      if (state.groupView !== "all" && state.groupView !== "none" && !currentGroup()) {
        state.groupView = "all";
      }
      renderGroupChips();
      renderConvList(); // 会话条目的分组徽标依赖分组名：改名 / 新建 / 删除后同步刷新
    } catch (_) { /* 静默：下次刷新再试 */ }
  }

  /* 分组视图选项：全部 / 未分组 / 全部分组（一个下拉里完整列出，不再横向滚动） */
  function groupOptions() {
    return [
      { view: "all", name: "全部对话", count: null },
      { view: "none", name: "未分组", count: state.ungroupedCount },
      ...state.groups.map((g) => ({ view: g.id, name: g.name || "未命名分组", count: g.conversation_count })),
    ];
  }

  /* 渲染分组下拉的触发器 + 进入分组后的面包屑；弹层打开时同步刷新选项 */
  function renderGroupChips() {
    if (!els.convGroupTrigger) return;
    const options = groupOptions();
    const current = options.find((o) => o.view === state.groupView) || options[0];
    els.convGroupTriggerName.textContent = current.name;
    els.convGroupTriggerCount.textContent = current.count == null ? "" : String(current.count);
    els.convGroupTrigger.setAttribute("aria-label", "会话分组：" + current.name + "，点击切换");
    if (!els.convGroupPop.hidden) renderGroupPop();

    const group = currentGroup();
    if (els.convGroupBar) {
      els.convGroupBar.hidden = !group;
      if (group) {
        els.groupCurrentName.textContent = group.name || "未命名分组";
        els.groupCurrentCount.textContent = `${group.conversation_count} 个对话`;
      }
    }
  }

  function renderGroupPop() {
    const pop = els.convGroupPop;
    pop.textContent = "";
    groupOptions().forEach((option, index) => {
      const selected = option.view === state.groupView;
      const item = el("button", "conv-group-option" + (selected ? " is-current" : ""));
      item.type = "button";
      item.id = "convGroupOption" + index;
      item.setAttribute("role", "option");
      item.setAttribute("aria-selected", String(selected));
      item.tabIndex = -1;
      item.dataset.view = option.view;
      item.appendChild(el("span", "conv-group-option-name", option.name));
      if (option.count != null) item.appendChild(el("span", "conv-group-option-count", String(option.count)));
      if (index === 1) item.classList.add("is-split"); // 「未分组」之后是用户分组
      item.addEventListener("click", () => {
        closeGroupPop(true);
        void switchGroup(option.view);
      });
      pop.appendChild(item);
    });
  }

  function openGroupPop() {
    renderGroupPop();
    els.convGroupPop.hidden = false;
    els.convGroupTrigger.setAttribute("aria-expanded", "true");
    const current = els.convGroupPop.querySelector(".is-current") || els.convGroupPop.firstElementChild;
    if (current) {
      current.focus();
      if (current.scrollIntoView) current.scrollIntoView({ block: "nearest" });
    }
  }

  function closeGroupPop(restoreFocus = false) {
    if (els.convGroupPop.hidden) return;
    els.convGroupPop.hidden = true;
    els.convGroupTrigger.setAttribute("aria-expanded", "false");
    if (restoreFocus) els.convGroupTrigger.focus();
  }

  function onGroupPopKey(event) {
    const items = Array.from(els.convGroupPop.querySelectorAll(".conv-group-option"));
    const index = items.indexOf(document.activeElement);
    let next = -1;
    if (event.key === "ArrowDown") next = Math.min(items.length - 1, index + 1);
    else if (event.key === "ArrowUp") next = Math.max(0, index - 1);
    else if (event.key === "Home") next = 0;
    else if (event.key === "End") next = items.length - 1;
    else if (event.key === "Escape" || event.key === "Tab") {
      if (event.key === "Escape") event.preventDefault();
      closeGroupPop(event.key === "Escape");
      return;
    }
    if (next < 0 || !items[next]) return;
    event.preventDefault();
    items[next].focus();
  }

  /* 切换左栏视图（全部 / 未分组 / 某个分组）：重新拉第一页 */
  async function switchGroup(view) {
    if (state.groupView === view) return;
    state.groupView = view;
    if (multiMode) setMultiMode(false);
    renderGroupChips();
    await loadFirstPage();
  }

  /* 新建分组：建好后直接进入该分组视图 */
  async function createGroup() {
    const entered = window.prompt(`新建分组名称（最多 ${GROUP_NAME_MAX} 个字符）`, "");
    if (entered === null) return;
    const name = entered.trim();
    if (!name) {
      announce("分组名称不能为空");
      return;
    }
    if (name.length > GROUP_NAME_MAX) {
      announce(`分组名称最多 ${GROUP_NAME_MAX} 个字符`);
      return;
    }
    try {
      const resp = await fetch("/api/groups", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name }),
      });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) throw new Error(data.error || "HTTP " + resp.status);
      await loadGroups();
      await switchGroup(data.group.id);
      announce(`已创建分组「${data.group.name}」`);
    } catch (e) {
      announce("创建分组失败：" + e.message);
    }
  }

  /* 重命名当前分组 */
  async function renameGroup() {
    const group = currentGroup();
    if (!group) return;
    const entered = window.prompt(`修改分组名称（最多 ${GROUP_NAME_MAX} 个字符）`, group.name || "");
    if (entered === null) return;
    const name = entered.trim();
    if (!name || name.length > GROUP_NAME_MAX) {
      announce(`分组名称需为 1 ~ ${GROUP_NAME_MAX} 个字符`);
      return;
    }
    try {
      const resp = await fetch("/api/groups/" + encodeURIComponent(group.id), {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name }),
      });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) throw new Error(data.error || "HTTP " + resp.status);
      await loadGroups();
      announce("分组名称已修改");
    } catch (e) {
      announce("重命名分组失败：" + e.message);
    }
  }

  /* 删除当前分组：由用户选择「保留会话」还是「连同会话一起删除」 */
  function deleteGroup() {
    const group = currentGroup();
    if (!group) return;
    const count = group.conversation_count;
    openChoiceSheet({
      title: `删除分组「${group.name || "未命名分组"}」`,
      hint: count
        ? `该分组内有 ${count} 个对话，请选择它们的去向。`
        : "该分组是空的，可直接删除。",
      options: [
        {
          value: "keep",
          label: "只删除分组",
          desc: count ? `${count} 个对话移回「未分组」并保留` : "分组内没有对话",
        },
        {
          value: "cascade",
          label: "连同对话一起删除",
          desc: count ? `${count} 个对话及其全部消息将被永久删除` : "分组内没有对话",
          danger: true,
        },
      ],
      onPick: (mode) => {
        if (mode === "cascade" && count) {
          const ok = window.confirm(
            `确定要永久删除分组「${group.name}」及其中 ${count} 个对话吗？此操作不可恢复。`
          );
          if (!ok) return;
        }
        performDeleteGroup(group, mode === "cascade");
      },
    });
  }

  async function performDeleteGroup(group, cascade) {
    try {
      const resp = await fetch(
        "/api/groups/" + encodeURIComponent(group.id) + (cascade ? "?cascade=1" : ""),
        { method: "DELETE" }
      );
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) throw new Error(data.error || "HTTP " + resp.status);
      /* 查询期间切换会话时，旧分组操作不能清空新视图。 */
      const cid = state.convId;
      const epoch = state.epoch;
      if (cascade && cid && !(await conversationStillExists(cid))
        && cid === state.convId && epoch === state.epoch) resetCurrentConversation();
      state.groupView = "all";
      await loadGroups();
      await loadFirstPage();
      announce(
        cascade
          ? `已删除分组与 ${data.deleted || 0} 个对话`
          : `已删除分组，${data.moved || 0} 个对话移回未分组`
      );
    } catch (e) {
      announce("删除分组失败：" + e.message);
    }
  }

  /* 当前会话是否仍在服务端存在（级联删除后判断是否需要清空主区） */
  async function conversationStillExists(cid) {
    try {
      // 只需判断存在性：读轻量的运行状态（会话不存在时 404），不拉取历史。
      const resp = await fetch("/api/conversations/" + encodeURIComponent(cid) + "/run");
      return resp.status !== 404;
    } catch (_) {
      return true; // 网络异常时不贸然清空主区
    }
  }

  /* 清空当前会话上下文，回到场景选择（会话被删除时调用） */
  function resetCurrentConversation() {
    leaveConversationState();
    setBusyUI(false);
    resetUsage();
    renderAgentRail();
    renderPicker();
    updateHint();
    refreshProgress(null);
  }

  /* 多选态：把所选会话移入某个分组 / 移出分组 */
  function moveSelectedToGroup() {
    if (!selectedIds.size) return;
    const ids = [...selectedIds];
    const options = state.groups.map((g) => ({
      value: g.id,
      label: g.name || "未命名分组",
      badge: g.conversation_count,
      current: g.id === state.groupView,
    }));
    options.push({ value: "__none__", label: "移出分组", desc: "放回「未分组」" });
    options.push({ value: "__new__", label: "新建分组…", desc: "创建后把所选对话放进去" });
    openChoiceSheet({
      title: `移动 ${ids.length} 个对话`,
      hint: "选择目标分组（一个对话只属于一个分组）",
      options,
      onPick: async (value) => {
        if (value === "__new__") {
          const entered = window.prompt(`新建分组名称（最多 ${GROUP_NAME_MAX} 个字符）`, "");
          if (entered === null) return;
          const name = entered.trim();
          if (!name || name.length > GROUP_NAME_MAX) {
            announce(`分组名称需为 1 ~ ${GROUP_NAME_MAX} 个字符`);
            return;
          }
          try {
            const resp = await fetch("/api/groups", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ name }),
            });
            const data = await resp.json().catch(() => ({}));
            if (!resp.ok) throw new Error(data.error || "HTTP " + resp.status);
            await moveConversations(ids, data.group.id);
          } catch (e) {
            announce("创建分组失败：" + e.message);
          }
          return;
        }
        await moveConversations(ids, value === "__none__" ? null : value);
      },
    });
  }

  /* 调用批量移动接口并刷新左栏（列表 + 分组计数） */
  async function moveConversations(ids, groupId) {
    try {
      const resp = await fetch("/api/conversations/move", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ids, group_id: groupId }),
      });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) throw new Error(data.error || "HTTP " + resp.status);
      if (state.conv && ids.includes(state.conv.id)) {
        state.conv = { ...state.conv, group_id: groupId };
      }
      setMultiMode(false);
      await loadGroups();
      await loadFirstPage();
      const target = groupId
        ? (state.groups.find((g) => g.id === groupId) || {}).name || "分组"
        : "未分组";
      announce(`已把 ${data.moved || 0} 个对话移入「${target}」`);
    } catch (e) {
      announce("移动对话失败：" + e.message);
    }
  }

  /* ---------- 历史会话搜索 ---------- */

  let searchTimer = null;
  let searchSeq = 0; // 递增序号：只采纳最新一次请求的结果，过期响应直接丢弃

  function renderSearchResults(list) {
    els.convList.textContent = "";
    if (!list.length) {
      els.convList.appendChild(el("p", "conv-empty", "没有找到匹配的会话\n换个关键词试试"));
      return;
    }
    list.forEach((c) => els.convList.appendChild(convItem(c)));
  }

  async function performSearch(q) {
    const seq = ++searchSeq;
    if (!q) {
      renderConvList();
      return;
    }
    try {
      /* 分组视图下搜索只在该组内命中（group 参数由后端过滤） */
      const resp = await fetch(
        "/api/conversations/search?q=" + encodeURIComponent(q) + groupQuery()
      );
      if (!resp.ok || seq !== searchSeq) return;
      const data = await resp.json();
      if (seq !== searchSeq) return;
      renderSearchResults(data.conversations || []);
    } catch (_) {
      /* 网络异常：静默保留当前列表，下次输入重试 */
    }
  }

  function onSearchInput() {
    clearTimeout(searchTimer);
    const q = els.convSearch.value.trim();
    searchTimer = setTimeout(() => performSearch(q), 250);
  }

  function clearSearch() {
    els.convSearch.value = "";
    clearTimeout(searchTimer);
    performSearch("");
  }

  /* ---------- 多选模式：勾选会话并批量删除 ---------- */

  let multiMode = false;
  const selectedIds = new Set();

  function setMultiMode(on) {
    multiMode = on;
    selectedIds.clear();
    /* 工具条两组按钮互斥显示：普通态 = 设置/多选；多选态 = 取消多选/移入分组/删除 */
    els.settingsBtn.hidden = on;
    els.multiBtn.hidden = on;
    els.cancelMultiBtn.hidden = !on;
    if (els.moveGroupBtn) els.moveGroupBtn.hidden = !on;
    els.deleteMultiBtn.hidden = !on;
    updateMultiDeleteState();
    /* 重建列表以切换勾选指示与点击行为；搜索态下保持搜索结果 */
    const q = els.convSearch.value.trim();
    if (q) {
      performSearch(q);
    } else {
      renderConvList();
    }
  }

  function toggleSelect(id) {
    if (selectedIds.has(id)) {
      selectedIds.delete(id);
    } else {
      selectedIds.add(id);
    }
    const item = els.convList.querySelector(`.conv-item[data-id="${id}"]`);
    if (item) {
      item.classList.toggle("selected", selectedIds.has(id));
      const main = item.querySelector(".conv-main");
      if (main) main.setAttribute("aria-pressed", String(selectedIds.has(id)));
    }
    updateMultiDeleteState();
  }

  function updateMultiDeleteState() {
    els.deleteMultiBtn.disabled = selectedIds.size === 0;
    if (els.moveGroupBtn) els.moveGroupBtn.disabled = selectedIds.size === 0;
  }

  /* 批量删除：逐个调用 DELETE；若删除了当前会话则回到场景选择 */
  async function conversationIsActive(id) {
    if (id === state.convId && state.busy) return true;
    try {
      const resp = await fetch("/api/conversations/" + encodeURIComponent(id) + "/run");
      if (!resp.ok) return resp.status !== 404; // 无法查证时保守拒绝删除
      const data = await resp.json();
      const active = ["queued", "running", "waiting_input"].includes(data.status);
      if (active) state.activeConversations.add(id);
      else state.activeConversations.delete(id);
      return active;
    } catch (_) { return true; }
  }

  async function deleteSelected() {
    if (authBlocked() || !selectedIds.size) return;
    const generation = authGeneration;
    const ids = [...selectedIds];
    const removed = new Set();
    for (const id of ids) {
      if (authBlocked() || generation !== authGeneration) return;
      try {
        if (await conversationIsActive(id)) continue;
        if (authBlocked() || generation !== authGeneration) return;
        const resp = await fetch("/api/conversations/" + encodeURIComponent(id), { method: "DELETE" });
        if (resp.ok) removed.add(id); // 409/500 不得在本地伪装删除成功
      } catch (_) { /* 失败项保留，继续处理其他空闲目标 */ }
    }
    state.conversations = state.conversations.filter((c) => !removed.has(c.id));
    if (removed.has(state.convId)) resetCurrentConversation();
    setMultiMode(false);
    await refreshConvs();
    await loadGroups();
    announce(`已删除 ${removed.size} 个会话；${ids.length - removed.size} 个运行中或删除失败，已保留`);
  }

  /* 请求第一页并整体替换列表（会话发生变化后调用：新建 / 删除 / 完成对话）。
     刷新后滚动到列表顶部，让最新更新的会话立即可见。 */
  async function loadFirstPage() {
    state.convPage = 1;
    state.convHasMore = false;
    state.convLoading = true;
    try {
      const resp = await fetch(
        "/api/conversations?page=1&page_size=" + state.convPageSize + groupQuery()
      );
      if (resp.status === 404 && state.groupView !== "all") {
        /* 分组已被其它页面删除：退回「全部」视图重新加载 */
        state.groupView = "all";
        await loadGroups();
        state.convLoading = false;
        await loadFirstPage();
        return;
      }
      if (!resp.ok) return;
      const data = await resp.json();
      state.conversations = data.conversations || [];
      state.convHasMore = !!data.has_more;
      const q = els.convSearch.value.trim();
      if (q) {
        performSearch(q); // 搜索态：数据变化后重搜，保持结果新鲜
      } else {
        renderConvList();
      }
      if (els.convScroller) els.convScroller.scrollTop = 0; // 回到顶部
    } catch (_) { /* 静默：列表下次刷新再试 */ }
    finally {
      state.convLoading = false;
      syncLoadMoreHint(); // 加载结束后恢复占位文字（若仍有下一页）
    }
  }

  /* 只刷新运行标记，不重排、不滚动、不分页，也不请求计划任务。
     全量 busy 快照覆盖已加载页和搜索行；当前订阅仍由 rowRunStatus 的实时状态优先。 */
  const RUN_MARKS_INTERVAL_MS = 60000;
  let runMarksInFlight = false;
  let runMarksLastAttempt = -Infinity;
  async function refreshRunMarks() {
    if (authBlocked() || document.visibilityState !== "visible" || runMarksInFlight) return;
    // 导航/回到前台也走同一限频，不能通过频繁切换绕成高频轮询。
    const now = performance.now();
    if (now - runMarksLastAttempt < RUN_MARKS_INTERVAL_MS) return;
    runMarksLastAttempt = now;
    runMarksInFlight = true;
    const generation = authGeneration;
    const navigation = state.navigationSeq;
    try {
      const resp = await fetch("/api/runs/active");
      if (!resp.ok) return;
      const data = await resp.json();
      if (authBlocked() || generation !== authGeneration || navigation !== state.navigationSeq
          || document.visibilityState !== "visible") return;
      const runs = data.runs || {};
      const statusFor = (id) => Object.prototype.hasOwnProperty.call(runs, id)
        && ACTIVE_RUN_STATUSES.includes(runs[id]) ? runs[id] : "";
      state.conversations.forEach((c) => { c.run_status = statusFor(c.id); });
      // 搜索结果可能不在 state.conversations，也必须清除已经自然结束的旧标记。
      els.convList.querySelectorAll(".conv-item").forEach((wrap) => {
        wrap.dataset.serverRun = statusFor(wrap.dataset.id);
      });
      syncConvRunMarks();
    } catch (_) { /* 静默：下一刷新周期再校正 */ }
    finally { runMarksInFlight = false; }
  }

  /* 列表尾部「上滑加载更多」占位文字与加载态同步 */
  function syncLoadMoreHint() {
    const more = els.convList.querySelector(".conv-load-more");
    if (more && state.convHasMore && !els.convSearch.value.trim()) {
      more.textContent = state.convLoading ? "正在加载…" : "上滑加载更多";
    }
  }

  /* 滚动到底部触发：请求下一页并追加到列表尾部（按 id 去重，防重复插入） */
  async function loadNextPage() {
    if (state.convLoading || !state.convHasMore) return;
    const q = els.convSearch.value.trim();
    if (q) return; // 搜索态不分页：搜索接口已返回全量结果
    state.convLoading = true;
    try {
      const next = state.convPage + 1;
      const resp = await fetch(
        "/api/conversations?page=" + next + "&page_size=" + state.convPageSize + groupQuery()
      );
      if (!resp.ok) return;
      const data = await resp.json();
      const items = data.conversations || [];
      const known = new Set(state.conversations.map((c) => c.id));
      state.conversations = state.conversations.concat(
        items.filter((c) => !known.has(c.id))
      );
      state.convPage = next;
      state.convHasMore = !!data.has_more;
      renderConvList();
    } catch (_) { /* 静默：下次滚动再试 */ }
    finally {
      state.convLoading = false;
      syncLoadMoreHint(); // 加载结束后恢复占位文字（若仍有下一页）
    }
  }

  /* 会话发生变化（新建 / 删除 / 完成对话）后：回到第一页刷新列表并滚动到顶部 */
  async function refreshConvs() {
    await loadFirstPage();
  }

  /* ---------- 新建对话 / 场景选择 ---------- */

  /* 一张角色卡片 */
  function makeRoleCard(key) {
    const info = state.roles[key] || {};
    const card = el("button", "pick-card");
    card.type = "button";
    card.dataset.key = key;
    card.appendChild(el("span", "pick-name", roleName(key)));
    if (info.description) card.appendChild(el("span", "pick-desc", info.description));
    card.appendChild(el("span", "pick-key", key));
    card.addEventListener("click", () => startWithRole(key));
    return card;
  }

  /* 选定角色后的分支：needs_cwd=false 固定桌面直接开始；其余进入工作目录选择器 */
  function startWithRole(key) {
    const info = state.roles[key] || {};
    if (info.needs_cwd === false) {
      const desktop = (state.cwdOptions && state.cwdOptions.desktop) || "";
      createConversation(key, desktop);
    } else {
      pickCwdFor(key);
    }
  }

  /* 未进入任何会话时：清空主区并展示场景（ScenarioPrompt）选择卡片。
     场景只能在「新建对话」这一步选择；历史会话回到它固定场景继续。
     角色列表来自 GET /api/roles（已退役角色不在其中，不提供新建入口）；
     「管理角色」入口复用设置弹窗的角色管理面板。 */
  function renderPicker() {
    resetAppBlocks();
    els.thread.querySelectorAll(".msg, .note, .err").forEach((n) => n.remove());
    state.segments = []; // 渐进渲染游标复位：否则残留游标会在滚动时误挂载旧回合
    state.segmentStart = 0;
    syncOlderHistoryBar();
    setFollowBottom(false); // 回到场景选择：关闭「保持底部」，进入新会话后由发送动作重新激活
    const e = els.emptyState;
    e.textContent = "";
    e.classList.remove("hidden");
    e.appendChild(el("h1", "empty-title", "想和谁开始一段新对话？"));
    e.appendChild(el("p", "empty-sub", "选一位 Agent 作为这段会话的场景；之后它就固定与 TA 聊。"));
    const manage = el("button", "pick-manage", "管理角色");
    manage.type = "button";
    manage.title = "新建角色、编辑提示词与工具、归档或恢复";
    manage.setAttribute("aria-label", "管理角色：新建、编辑、归档或恢复 Agent");
    manage.addEventListener("click", () => { activeSettingsTab = "roles"; openSourceDialog(); });
    e.appendChild(manage);
    renderPickerRoles();
  }

  function renderPickerRoles() {
    els.emptyState.querySelector(".pick-grid")?.remove();
    if (!state.roleKeys.length) return;
    const grid = el("div", "pick-grid");
    state.roleKeys.forEach((key) => grid.appendChild(makeRoleCard(key)));
    els.emptyState.appendChild(grid);
  }

  /* 新建会话前的工作目录选择器：左侧放默认位置与文件夹浏览器入口，
     右侧独立展示最近目录。网页无法直接访问主机文件系统，浏览器视图通过
     只读 GET /api/directories 逐级枚举目录。 */
  const CWD_FADE_MS = 220;
  function pickCwdFor(key) {
    const opts = state.cwdOptions || { current: "", desktop: "", desktop_exists: false, recent: [] };
    const previousFocus = document.activeElement;
    const overlay = el("div", "cwd-picker-overlay");
    const panel = el("section", "cwd-picker");
    panel.setAttribute("role", "dialog");
    panel.setAttribute("aria-modal", "true");
    panel.setAttribute("aria-labelledby", "cwdPickerTitle");
    let closing = false;
    let browserMode = false;

    const recent = Array.isArray(opts.recent)
      ? opts.recent.filter((path, index, paths) => (
        typeof path === "string" && path
        && path !== opts.current && path !== opts.desktop
        && paths.indexOf(path) === index
      ))
      : [];
    let selectedPath = opts.current || (opts.desktop_exists ? opts.desktop : "") || recent[0] || "";

    function pathLabel(path) {
      const normalized = String(path || "").replace(/[\\/]+$/, "");
      if (!normalized || /^[A-Za-z]:$/.test(normalized)) return path || "未选择";
      return normalized.slice(Math.max(normalized.lastIndexOf("\\"), normalized.lastIndexOf("/")) + 1) || path;
    }

    const closeBtn = el("button", "cwd-picker-close", "✕");
    closeBtn.type = "button";
    closeBtn.setAttribute("aria-label", "关闭工作目录选择器");
    closeBtn.addEventListener("click", close);
    panel.appendChild(closeBtn);

    const pickerView = el("div", "cwd-picker-view");
    const sidebar = el("section", "cwd-picker-sidebar");
    sidebar.appendChild(el("span", "cwd-picker-kicker", "WORKSPACE"));
    const title = el("h3", "cwd-picker-title", "这段对话从哪里开始？");
    title.id = "cwdPickerTitle";
    sidebar.appendChild(title);
    sidebar.appendChild(
      el("p", "cwd-picker-sub", `与 ${roleName(key)} 的命令、查找与文件操作都会以所选文件夹为起点。`)
    );

    const quickTitle = el("h4", "cwd-picker-section-title", "默认位置");
    sidebar.appendChild(quickTitle);
    const quickList = el("div", "cwd-picker-quick-list");
    sidebar.appendChild(quickList);

    function makePathButton(label, path, meta, glyph, className, disabled) {
      const button = el("button", className || "cwd-picker-location");
      button.type = "button";
      button.disabled = !!disabled;
      button.dataset.cwdPath = path || "";
      button.setAttribute("aria-pressed", path && path === selectedPath ? "true" : "false");
      button.classList.toggle("active", !!path && path === selectedPath);
      const icon = el("span", "cwd-picker-location-icon", glyph);
      icon.setAttribute("aria-hidden", "true");
      const info = el("span", "cwd-picker-info");
      info.appendChild(el("span", "cwd-picker-label", label));
      info.appendChild(el("span", "cwd-picker-path", meta || path || "不可用"));
      button.appendChild(icon);
      button.appendChild(info);
      if (disabled) button.appendChild(el("span", "cwd-picker-badge", "不可用"));
      if (!disabled) button.addEventListener("click", () => selectPath(path));
      return button;
    }

    quickList.appendChild(makePathButton(
      "服务工作目录", opts.current, opts.current || "后端未提供路径", "⌂", "cwd-picker-location", !opts.current
    ));
    quickList.appendChild(makePathButton(
      "桌面", opts.desktop, opts.desktop || "未找到桌面目录", "□", "cwd-picker-location", !opts.desktop_exists
    ));

    const openBrowserBtn = el("button", "cwd-picker-open");
    openBrowserBtn.type = "button";
    const openIcon = el("span", "cwd-picker-location-icon", "+");
    openIcon.setAttribute("aria-hidden", "true");
    const openInfo = el("span", "cwd-picker-info");
    openInfo.appendChild(el("span", "cwd-picker-label", "打开文件夹……"));
    openInfo.appendChild(el("span", "cwd-picker-path", "在网页文件浏览器中选择其他目录"));
    openBrowserBtn.appendChild(openIcon);
    openBrowserBtn.appendChild(openInfo);
    openBrowserBtn.appendChild(el("span", "cwd-picker-open-arrow", "→"));
    openBrowserBtn.addEventListener("click", () => openBrowser(selectedPath || opts.current || opts.desktop || ""));
    quickList.appendChild(openBrowserBtn);

    const selection = el("div", "cwd-picker-selection");
    selection.appendChild(el("span", "cwd-picker-selection-label", "当前选择"));
    const selectionName = el("strong", "cwd-picker-selection-name");
    const selectionPath = el("span", "cwd-picker-selection-path");
    selection.appendChild(selectionName);
    selection.appendChild(selectionPath);
    sidebar.appendChild(selection);

    const recentPane = el("section", "cwd-picker-recents");
    const recentHead = el("header", "cwd-picker-recents-head");
    const recentHeading = el("div", "cwd-picker-recents-heading");
    recentHeading.appendChild(el("span", "cwd-picker-kicker", "RECENT"));
    recentHeading.appendChild(el("h4", "cwd-picker-recents-title", "最近使用的目录"));
    recentHead.appendChild(recentHeading);
    recentHead.appendChild(el("span", "cwd-picker-count", `${recent.length} 个`));
    recentPane.appendChild(recentHead);
    const recentList = el("div", "cwd-picker-list");
    recentList.setAttribute("aria-label", "最近使用的工作目录");
    if (recent.length) {
      recent.forEach((path) => {
        const row = makePathButton(pathLabel(path), path, path, "", "cwd-picker-item", false);
        row.title = path;
        row.appendChild(el("span", "cwd-picker-item-arrow", "→"));
        recentList.appendChild(row);
      });
    } else {
      const empty = el("div", "cwd-picker-empty");
      empty.appendChild(el("span", "cwd-picker-empty-mark", "⋯"));
      empty.appendChild(el("strong", "", "还没有最近目录"));
      empty.appendChild(el("p", "", "选择并开始一次对话后，目录会出现在这里。"));
      recentList.appendChild(empty);
    }
    recentPane.appendChild(recentList);
    pickerView.appendChild(sidebar);
    pickerView.appendChild(recentPane);
    panel.appendChild(pickerView);

    /* 文件夹浏览器与主选择器共享同一个 modal，避免嵌套弹窗造成焦点与 Escape 冲突。
       浏览器本体是共享组件（NyaWorkbench.files，附件的服务器文件选择也用它）。 */
    const browser = WB.files.createBrowser({
      el,
      mode: "dirs",
      fetchJson: fetchJsonOrThrow,
      places: [
        { label: "服务目录", path: opts.current, glyph: "⌂", disabled: !opts.current },
        { label: "桌面", path: opts.desktop, glyph: "□", disabled: !opts.desktop_exists },
      ],
      onState(info) {
        browserSelectBtn.disabled = !info.path;
      },
    });
    const browserView = browser.root;
    browserView.hidden = true;
    panel.appendChild(browserView);

    const foot = el("footer", "cwd-picker-foot");
    const cancelBtn = el("button", "cwd-picker-btn", "取消");
    cancelBtn.type = "button";
    cancelBtn.addEventListener("click", close);
    const browserBackBtn = el("button", "cwd-picker-btn", "返回目录选择");
    browserBackBtn.type = "button";
    browserBackBtn.hidden = true;
    browserBackBtn.addEventListener("click", returnToPicker);
    const browserSelectBtn = el("button", "cwd-picker-btn cwd-picker-btn-primary", "选择此文件夹");
    browserSelectBtn.type = "button";
    browserSelectBtn.hidden = true;
    browserSelectBtn.disabled = true;
    browserSelectBtn.addEventListener("click", () => {
      if (!browser.path) return;
      selectPath(browser.path);
      returnToPicker();
    });
    const okBtn = el("button", "cwd-picker-btn cwd-picker-btn-primary", "开始对话");
    okBtn.type = "button";
    okBtn.disabled = !selectedPath;
    okBtn.addEventListener("click", () => {
      if (!selectedPath) return;
      const cwd = selectedPath;
      close();
      createConversation(key, cwd);
    });
    foot.appendChild(cancelBtn);
    foot.appendChild(browserBackBtn);
    foot.appendChild(browserSelectBtn);
    foot.appendChild(okBtn);
    panel.appendChild(foot);

    function selectPath(path) {
      if (!path) return;
      selectedPath = path;
      selectionName.textContent = pathLabel(path);
      selectionPath.textContent = path;
      selectionPath.title = path;
      okBtn.disabled = false;
      panel.querySelectorAll("[data-cwd-path]").forEach((button) => {
        const active = button.dataset.cwdPath === path;
        button.classList.toggle("active", active);
        button.setAttribute("aria-pressed", active ? "true" : "false");
      });
    }

    function openBrowser(path) {
      browserMode = true;
      pickerView.hidden = true;
      browserView.hidden = false;
      panel.classList.add("is-browser");
      panel.setAttribute("aria-labelledby", browser.titleId);
      browserBackBtn.hidden = false;
      browserSelectBtn.hidden = false;
      okBtn.hidden = true;
      browser.load(path);
      requestAnimationFrame(() => browser.focus());
    }

    function returnToPicker() {
      browserMode = false;
      browser.cancel();
      browserView.hidden = true;
      pickerView.hidden = false;
      panel.classList.remove("is-browser");
      panel.setAttribute("aria-labelledby", "cwdPickerTitle");
      browserBackBtn.hidden = true;
      browserSelectBtn.hidden = true;
      okBtn.hidden = false;
      requestAnimationFrame(() => openBrowserBtn.focus());
    }

    function finishClose() {
      if (overlay.parentNode) overlay.parentNode.removeChild(overlay);
      if (previousFocus && previousFocus.isConnected) previousFocus.focus();
    }

    function close() {
      if (closing) return;
      closing = true;
      browser.cancel();
      document.removeEventListener("keydown", onKey);
      overlay.classList.remove("visible");
      if (prefersReducedMotion) {
        finishClose();
        return;
      }
      setTimeout(finishClose, CWD_FADE_MS);
    }

    function focusableItems() {
      return Array.from(panel.querySelectorAll(
        "button:not([disabled]), input:not([disabled]), [tabindex]:not([tabindex='-1'])"
      )).filter((node) => !node.hidden && node.getClientRects().length > 0);
    }

    function onKey(event) {
      if (event.key === "Escape") {
        event.preventDefault();
        if (browserMode) returnToPicker();
        else close();
        return;
      }
      if (event.key !== "Tab") return;
      const items = focusableItems();
      if (!items.length) return;
      const first = items[0];
      const last = items[items.length - 1];
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    }

    selectPath(selectedPath);
    overlay.appendChild(panel);
    overlay.addEventListener("click", (event) => {
      if (event.target === overlay) close();
    });
    document.addEventListener("keydown", onKey);
    document.body.appendChild(overlay);
    void overlay.offsetWidth;
    overlay.classList.add("visible");
    const initialFocus = panel.querySelector("[data-cwd-path].active:not([disabled])") || openBrowserBtn;
    initialFocus.focus();
  }

  function rememberRecentCwd(cwd) {
    if (!cwd) return;
    const opts = state.cwdOptions || { current: "", desktop: "", desktop_exists: false, recent: [] };
    const previous = Array.isArray(opts.recent) ? opts.recent : [];
    opts.recent = [cwd, ...previous.filter((path) => path !== cwd)].slice(0, 10);
    state.cwdOptions = opts;
  }

  /* 修改当前会话标题：复用 PATCH /api/conversations/<id> 的 title 字段。
     空标题表示重置为“新对话”，下次保存消息时后端会取首条非空用户消息作为默认标题。 */
  async function renameCurrentConversation() {
    if (!state.convId || !state.conv || state.readOnly) return;
    const cid = state.convId;
    const epoch = state.epoch;
    const entered = window.prompt("修改对话标题（最多 120 个字符）", (state.conv.title || "").trim());
    if (entered === null) return;
    const title = entered.trim();
    if (Array.from(title).length > 120) return announce("对话标题最多 120 个字符");
    try {
      const resp = await fetch("/api/conversations/" + encodeURIComponent(cid), {
        method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ title }),
      });
      const data = await resp.json();
      if (!resp.ok) throw new Error(data.error || ("HTTP " + resp.status));
      if (cid !== state.convId || epoch !== state.epoch) return;
      state.conv = { ...state.conv, ...conversationMeta(data.conversation) }; // 只合并元信息，不触碰历史窗口与版本
      renderConversationInfo();
      announce(title ? "对话标题已修改" : "对话标题已重置");
      await refreshConvs();
    } catch (error) {
      if (cid === state.convId && epoch === state.epoch) announce("修改标题失败：" + error.message);
    }
  }

  // 返回本次实际采用的 cid；失败/请求过期必须返回 null，禁止误发到旧会话。
  async function createConversation(key, cwd, title = "") {
    const navigation = ++state.navigationSeq;
    if (Array.from(title).length > 120) {
      announce("对话标题最多 120 个字符");
      return null;
    }
    try {
      const group = currentGroup();
      const resp = await fetch("/api/conversations", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          role: key, model: els.modelSel.value, effort: els.effortSel.value,
          reasoning_deadline: els.effortSel.deadline,
          thinking: effortThinking(), cwd: cwd || "", group_id: group ? group.id : null, title,
          temperature: els.tempSel.value, top_p: els.topPSel.value,
          service_tier: els.fastSel.value,
        }),
      });
      if (!resp.ok) throw new Error("HTTP " + resp.status);
      const data = await resp.json();
      if (navigation !== state.navigationSeq) return null;
      rememberRecentCwd(data.conversation.cwd || "");
      adoptConversation(data.conversation, true);
      const cid = data.conversation.id;
      const epoch = state.epoch;
      renderEmpty();
      announce(`已开始与 ${roleName(key)} 的新对话`);
      await refreshConvs();
      await loadGroups();
      return state.convId === cid && state.epoch === epoch ? cid : null;
    } catch (error) {
      if (navigation === state.navigationSeq) renderError("无法创建新对话", error.message);
      return null;
    }
  }

  async function openConversation(id) {
    const navigation = ++state.navigationSeq;
    try {
      // 读取历史之前先记下运行状态：读取后若仍是同一个已结束 / 不存在的 Run，
      // 这次读到的历史就是最终态，attachRun 直接复用首次回放（不再重取、重放）。
      const loadedRun = await fetchRunStatus(id, false).catch(() => null);
      if (navigation !== state.navigationSeq) return;
      // 只读最新一页（最近若干回合）；更早的历史滚动到顶部 / 点击时按页向前加载。
      const resp = await fetch(historyUrl(id), { cache: "no-store" });
      if (!resp.ok) throw new Error("HTTP " + resp.status);
      const data = await resp.json();
      if (navigation !== state.navigationSeq) return;
      if (!parseHistoryPayload(data.conversation)) throw new Error("历史分页响应无效");
      adoptConversation(data.conversation, false, loadedRun);
      scrollToBottom();
      void refreshRunMarks(); // 刚离开的会话可能仍在服务端运行：用服务端状态刷新列表标记
      announce("已打开会话" + (data.conversation.title ? "「" + data.conversation.title + "」" : ""));
    } catch (error) {
      if (navigation === state.navigationSeq) renderError("无法读取会话", error.message);
    }
  }

  /* 删除会话；若删除的是当前会话，回到场景选择 */
  async function removeConversation(id) {
    if (await conversationIsActive(id)) return announce("运行中的会话不能删除");
    try {
      const resp = await fetch("/api/conversations/" + encodeURIComponent(id), {
        method: "DELETE",
      });
      if (!resp.ok) throw new Error("HTTP " + resp.status);
      state.conversations = state.conversations.filter((c) => c.id !== id);
      if (state.convId === id) resetCurrentConversation();
      await refreshConvs(); // 删除后回到第一页刷新（列表顶部可见最新会话）
      await loadGroups();   // 分组计数随删除变化
      announce("已删除会话");
    } catch (e) {
      renderError("无法删除会话", e.message);
    }
  }

  /* 采用一个会话（新建或读取共用）：写入状态、同步顶栏参数、回放消息。
     loadedRun 为读取该会话历史之前查到的运行状态（见 openConversation）。 */
  function adoptConversation(conv, fresh = false, loadedRun = null) {
    tokenDetailAlert.close();
    cancelInlineEdit("navigation");
    detachRun();
    switchComposerDraft(conv.id);
    state.navigationSeq += 1;
    state.convId = conv.id;
    state.conv = conversationMeta(conv); // 消息只存于历史窗口，元信息不保留分页消息副本
    state.role = conv.role;
    state.readOnly = !!conv.read_only;
    // 本次选择的 Skill 只属于当前草稿：切换会话即清除（历史消息里的 Skill 快照由服务端保存）。
    selectedManualSkill = null;
    renderSelectedManualSkill();
    attachTray.setConversation(conv.id);
    railReset();
    if (conv.model && state.models.some((m) => m.id === conv.model)) {
      els.modelSel.value = conv.model;
    } else if (conv.model) {
      els.modelSel.setMissing(conv.model);
    }
    applyCtxLimit(els.modelSel.value); // 上下文上限跟随会话模型（未知/旧模型回退 1M）
    if (conv.effort) els.effortSel.value = conv.effort;
    els.effortSel.deadline = conv.reasoning_deadline;
    els.tempSel.value = conv.temperature == null ? null : conv.temperature;
    els.topPSel.value = conv.top_p == null ? null : conv.top_p;
    els.fastSel.value = conv.service_tier;
    // 旧数据兼容：思考关闭的会话一律回显为「飘絮 · none」
    if (conv.thinking === false && els.effortSel.value !== "none") {
      els.effortSel.value = "none";
    }
    adoptHistorySnapshot(conv);
    selectConv(conv.id);
    setBusyUI(true);
    replayHistory(state.messages, true); // 先抑制最后回答 actions，直到运行状态查证完成
    restoreUsage(conv); // 恢复该会话已持久化的用量摘要（无则从 0 开始）
    foldOnAdopt(conv.id); // 折叠线徽标 / 面板数据（restoreUsage 可能已重置，需在其后）
    renderAgentRail();
    updateHint();
    // 该会话可能正在后台执行（本次刷新前发起、或在别的标签页发起）：
    // 接入实时输出并恢复未回答的挂起卡片。异步进行，不阻塞打开。
    if (fresh) setBusyUI(false);
    else void attachRun(conv.id, loadedRun ? { loadedRun } : {});
    refreshProgress(conv.id); // 在订阅 epoch 确立后发起状态恢复
  }

  /* ---------- 历史分页窗口 ----------
     GET /api/conversations/<cid>/history → {conversation: {...元信息, messages, history_revision,
     history_start（绝对起点）, history_total, history_mode: page|delta|reset, subagent_resumes}}
       无参数                     → 最新一页（打开会话 / 版本不可用时重置）
       ?before=N&revision=R       → N 之前的一页（版本过期 409）
       ?since_revision=R&start=S  → 增量：history_start 为绝对拼接位置（未变化时 = total 且 messages 为空）；
                                    reset 表示变化早于 S，整窗替换
     不变量：可信窗口总是延伸到历史末尾（historyStart + historyBase.length === historyTotal）。
     state.messages 是展示序列（可信前缀 + 乐观尾部）；同步只基于 historyBase 拼接，
     因此乐观截断 / 追加与服务端「未变化」都能正确回到可信历史。 */
  const HISTORY_MODES = ["page", "delta", "reset"];
  let olderHistoryBar = null;    // 窗口顶部「加载更早的消息」条（{bar, button}）
  let olderHistoryArmed = false; // 只有用户上滚手势能触发自动分页，程序性滚动补偿不会连锁拉取

  function historyUrl(cid, params = null) {
    const query = params
      ? new URLSearchParams(Object.entries(params).map(([key, value]) => [key, String(value)])).toString()
      : "";
    return "/api/conversations/" + encodeURIComponent(cid) + "/history" + (query ? "?" + query : "");
  }

  function historyInt(value) {
    return Number.isSafeInteger(value) && value >= 0;
  }

  function conversationMeta(conv) {
    if (!conv || typeof conv !== "object") return conv;
    const { messages: _messages, subagent_resumes: _resumes, ...meta } = conv;
    return meta;
  }

  // 校验并规范化一次历史响应；无效返回 null。缺分页字段（如分支创建响应）按完整历史兼容：起点 0。
  function parseHistoryPayload(conv) {
    if (!conv || typeof conv !== "object" || !Array.isArray(conv.messages)) return null;
    const start = conv.history_start == null ? 0 : conv.history_start;
    if (!historyInt(start)) return null;
    const messages = conv.messages.map(normalizeMsg);
    const total = conv.history_total == null ? start + messages.length : conv.history_total;
    if (!historyInt(total) || start > total) return null;
    const revision = historyInt(conv.history_revision) ? conv.history_revision : null;
    const mode = HISTORY_MODES.includes(conv.history_mode) ? conv.history_mode : "page";
    return { start, total, revision, mode, messages, readOnly: conv.read_only === true, resumes: conv.subagent_resumes };
  }

  // 只合并服务端确认且与本批中断卡片匹配的检查点，不从卡片摘要推断续跑资格。
  function mergeHistoryResumes(into, supplied, messages, end = messages.length) {
    if (!supplied || typeof supplied !== "object" || Array.isArray(supplied) || !Object.keys(supplied).length) return;
    for (let i = 0; i < end; i++) {
      if (messages[i].role !== "subagent") continue;
      const data = parseJsonObject(messages[i].content);
      if (data?.aborted !== true || !Array.isArray(data.events) || typeof data.id !== "string" || !data.id) continue;
      if (!Object.prototype.hasOwnProperty.call(supplied, data.id)) continue;
      const resumeId = supplied[data.id];
      if (typeof resumeId === "string" && resumeId && resumeId === data.resume_id) into[data.id] = resumeId;
    }
  }

  function setHistoryResumes(page, retained = null) {
    const resumes = Object.create(null);
    if (page && !page.readOnly) {
      Object.assign(resumes, retained);
      mergeHistoryResumes(resumes, page.resumes, page.messages);
    }
    if (state.conv) state.conv.subagent_resumes = resumes;
  }

  // 整窗替换（打开 / 重置 / 增量拼接 / recovery / 离开）；display 缺省为可信窗口副本。
  function setHistoryWindow(start, base, revision, total, display = null) {
    state.historyStart = historyInt(start) ? start : 0;
    state.historyBase = base;
    state.historyRevision = base && historyInt(revision) ? revision : null;
    if (state.historyRevision == null) setHistoryResumes(null);
    state.historyTotal = base && historyInt(total) ? total : null;
    state.messages = display || (base ? base.slice() : []);
    state.historySeq += 1;
    state.historyOlderLoading = false; // 进行中的更早分页按 historySeq 作废
    olderHistoryArmed = false;
  }

  // 只允许消息数组及其同一次读取的版本一起采用。
  function adoptHistorySnapshot(conv) {
    const page = parseHistoryPayload(conv);
    if (!page || page.mode === "delta") {
      setHistoryWindow(0, null, null, null);
      return;
    }
    const trusted = page.revision != null && page.start + page.messages.length === page.total;
    setHistoryWindow(page.start, trusted ? page.messages : null, page.revision, page.total,
      trusted ? null : page.messages);
    if (trusted) setHistoryResumes(page);
  }

  /* 把一次同步响应应用到窗口。返回 {mode, splice, unchanged, startChanged}；
     无法安全拼接（缺口 / 越界 / 版本缺失）返回 null，由调用方改取最新页。 */
  function applyHistoryPayload(page) {
    if (!page || page.revision == null) return null;
    const prevStart = state.historyStart || 0;
    if (page.mode === "delta") {
      const base = state.historyBase;
      if (!base || !historyInt(state.historyRevision) || page.revision < state.historyRevision) return null;
      const local = page.start - prevStart;
      if (local < 0 || local > base.length) return null;
      const next = base.slice(0, local).concat(page.messages);
      if (prevStart + next.length !== page.total) return null;
      const unchanged = page.revision === state.historyRevision;
      if (unchanged && (page.messages.length || local !== base.length)) return null;
      const retained = Object.create(null);
      // 资格还依赖紧随卡片的工具结果；拼接点前一条卡片不能沿用旧资格。
      mergeHistoryResumes(retained, state.conv?.subagent_resumes, base, local - 1);
      setHistoryWindow(prevStart, next, page.revision, page.total);
      setHistoryResumes(page, retained);
      return { mode: "delta", splice: page.start, unchanged, startChanged: false };
    }
    if (page.start + page.messages.length !== page.total) return null;
    setHistoryWindow(page.start, page.messages, page.revision, page.total);
    setHistoryResumes(page);
    return { mode: page.mode, splice: page.start, unchanged: false, startChanged: page.start !== prevStart };
  }

  /* 更早分页状态：运行中（含 recovery / 乐观尾部）或版本未确认时不加载，并在顶部条说明原因。 */
  function olderHistoryState() {
    if (!state.convId || !(state.historyStart > 0)) return "none";
    if (state.historyOlderLoading) return "loading";
    if (state.busy) return "busy";
    if (!state.historyBase || !historyInt(state.historyRevision)) return "unknown";
    return "ready";
  }

  const OLDER_HISTORY_TEXT = {
    loading: "正在加载更早的消息…",
    busy: "运行结束后可加载更早的消息",
    unknown: "历史版本待确认，稍后可加载更早的消息",
    ready: "加载更早的消息",
  };

  /* 顶部条只在内存中的回合全部挂载后出现（state.segmentStart === 0），始终是 thread 第一个子节点。 */
  function syncOlderHistoryBar() {
    if (!els.thread) return;
    if (!olderHistoryBar) {
      const bar = el("div", "history-older");
      bar.style.cssText = "width:var(--thread-w,100%);max-width:100%;margin:0 auto 1rem;justify-content:center;";
      const button = el("button", "pick-manage history-older-btn");
      button.type = "button";
      button.style.cssText = "margin-top:0;min-height:44px;";
      button.addEventListener("click", () => { void loadOlderHistory(); });
      bar.appendChild(button);
      olderHistoryBar = { bar, button };
    }
    const { bar, button } = olderHistoryBar;
    const status = olderHistoryState();
    const show = status !== "none" && !state.segmentStart;
    if (els.thread.firstChild !== bar) els.thread.insertBefore(bar, els.thread.firstChild);
    bar.style.display = show ? "flex" : "none";
    button.disabled = status !== "ready";
    button.textContent = OLDER_HISTORY_TEXT[status] || "";
    button.setAttribute("aria-busy", status === "loading" ? "true" : "false");
  }

  // 渐进挂载的插入锚点：始终在顶部条之后。
  function olderHistoryAnchor() {
    const bar = olderHistoryBar && olderHistoryBar.bar;
    return bar && bar.parentNode === els.thread ? bar.nextSibling : els.thread.firstChild;
  }

  // 用户上滚手势：已在顶部则立即拉一页；否则武装，滚到顶部时由 scroll 事件消费。
  function olderHistoryGesture() {
    olderHistoryArmed = true;
    if (els.thread.scrollTop <= 40 && !state.segmentStart && olderHistoryState() === "ready") {
      olderHistoryArmed = false;
      void loadOlderHistory();
    }
  }

  /* 向前加载一页（同一时刻最多一页）。响应只在会话 / 订阅 / 窗口代数 / 起点 / 版本都未变化且空闲时采用；
     409 表示版本已过期：增量同步后重放，由用户再次加载。 */
  async function loadOlderHistory() {
    if (authBlocked() || olderHistoryState() !== "ready" || state.segmentStart > 0) return false;
    const cid = state.convId;
    const epoch = state.epoch;
    const seq = state.historySeq;
    const before = state.historyStart;
    const revision = state.historyRevision;
    const token = {};
    state.historyOlderLoading = token;
    syncOlderHistoryBar();
    const current = () => !authBlocked() && cid === state.convId && epoch === state.epoch && seq === state.historySeq
      && before === state.historyStart && revision === state.historyRevision && !state.busy;
    try {
      const resp = await fetch(historyUrl(cid, { before, revision }), { cache: "no-store" });
      if (resp.status === 409) {
        if (!current()) return false;
        state.historyOlderLoading = false;
        announce("历史已更新，正在同步最新内容；请稍后再加载更早的消息");
        const outcome = await syncMessages(cid, epoch);
        if (outcome && !outcome.unchanged && cid === state.convId && epoch === state.epoch && !state.busy) {
          replayHistory(state.messages);
          if (!state.messages.length) renderEmpty();
        }
        return false;
      }
      if (!resp.ok) throw new Error("HTTP " + resp.status);
      const data = await resp.json();
      if (!current()) return false;
      const page = parseHistoryPayload(data.conversation);
      if (!page || page.mode !== "page" || page.revision !== revision || page.total !== state.historyTotal
          || !page.messages.length || page.start + page.messages.length !== before) {
        throw new Error("分页响应与当前窗口不衔接");
      }
      prependHistoryPage(page);
      return true;
    } catch (error) {
      if (cid === state.convId && epoch === state.epoch && error.name !== "AbortError") {
        announce("加载更早的消息失败：" + error.message);
      }
      return false;
    } finally {
      if (state.historyOlderLoading === token) state.historyOlderLoading = false;
      olderHistoryArmed = false; // 加载期间累积的手势不延续到下一页，需新的上滚手势
      syncOlderHistoryBar();
    }
  }

  /* 前插一页：起点落在回合边界时只为新页构建回合并按需挂载（现有 DOM / iframe 不动，scrollTop 补偿）；
     旧起点切在回合中间时整窗重建以合并该回合，并按距底部距离保持视口锚点。 */
  function prependHistoryPage(page) {
    const thread = els.thread;
    const firstOld = state.messages[0];
    const mountedBefore = state.segments.length - state.segmentStart;
    state.historyStart = page.start;
    state.historyBase = page.messages.concat(state.historyBase || []);
    state.messages = page.messages.concat(state.messages);
    setHistoryResumes(page, state.conv?.subagent_resumes);
    if (!firstOld || firstOld.role === "user") {
      const beforeH = thread.scrollHeight;
      const beforeT = thread.scrollTop;
      const segments = buildReplaySegments(page.messages);
      state.segments = segments.concat(state.segments);
      state.segmentStart += segments.length;
      // 补齐新页与旧窗口跨页配对的工具详情，已构建回合仍使用原绝对序号。
      hydrateVisibleToolRaw(state.messages);
      loadOlderSegments();
      syncOlderHistoryBar(); // 仍有未挂载回合时隐藏顶部条
      // 顶部条隐藏与新回合插入都发生在视口上方：按总高度差补偿一次，视口内容不跳动
      const prev = thread.style.scrollBehavior;
      thread.style.scrollBehavior = "auto";
      thread.scrollTop = beforeT + (thread.scrollHeight - beforeH);
      thread.style.scrollBehavior = prev;
    } else {
      const fromBottom = thread.scrollHeight - thread.scrollTop;
      cancelInlineEdit("replace"); // 整窗重建会移除编辑器所在气泡
      replayHistory(state.messages);
      for (let guard = 0; state.segmentStart > 0
          && state.segments.length - state.segmentStart <= mountedBefore && guard < 500; guard++) {
        loadOlderSegments();
      }
      const prev = thread.style.scrollBehavior;
      thread.style.scrollBehavior = "auto";
      thread.scrollTop = Math.max(0, thread.scrollHeight - fromBottom);
      thread.style.scrollBehavior = prev;
    }
    state.subagentResumeCards?.forEach((sa) => sa.controls.refresh());
    syncOlderHistoryBar();
    announce("已加载更早的 " + page.messages.length + " 条消息");
  }

  function hasHistoryRevision() {
    if (Number.isSafeInteger(state.historyRevision) && state.historyRevision >= 0) return true;
    announce("历史版本不可用，请重新打开会话后再试");
    return false;
  }

  /* 服务端消息（MessageSeq.to_list 格式）→ 前端内部格式 */
  function normalizeMsg(m) {
    const out = { role: m.role, content: m.content || "" };
    if (m.reasoning_content) out.reasoning = m.reasoning_content;
    if (Array.isArray(m.reasoning_summary) && m.reasoning_summary.length) {
      out.reasoning_summary = m.reasoning_summary;
    }
    if (m.tool_calls) out.tool_calls = m.tool_calls;
    if (m.tool_call_id) out.tool_call_id = m.tool_call_id;
    if (m.tool_results) out.tool_results = m.tool_results;
    if (m.detail_deferred === true) out.detail_deferred = true;
    if (m.image_inputs) out.image_inputs = m.image_inputs;
    if (m.image_outputs) out.image_outputs = m.image_outputs;
    // response_items（Responses 内部推理状态）只在服务端流转，/chat 时由服务端按库回填。
    // 耗时统计：仅前端展示，不回传模型（服务端也不会把它发给上游）。
    if (m.timing) out.timing = m.timing;
    // 服务端冻结的用户元数据（时间 / Skill 快照 / 附件）：原样回传，服务端只信任库内同位置的版本。
    if (m.role === "user" && m.user_meta && typeof m.user_meta === "object") out.user_meta = m.user_meta;
    return out;
  }

  /* 渐进渲染：打开会话只挂载最近 N 个问答回合，更早的留在内存；
     滚动到顶部时每次再向上追加 1 个（见 loadOlderSegments）。 */
  const SEGMENT_INITIAL = 5; // 打开会话时挂载的最近回合数
  const SEGMENT_BATCH = 1;   // 滚动到顶部时每次追加的回合数

  /* 把历史消息回放到主区：用户气泡 + 助手（悄悄话 + 正文）+ 工具调用过程。
     当前历史窗口的消息在前端内存（state.messages / state.segments），
     HTML 仅挂载最近 SEGMENT_INITIAL 个问答回合；messages 必须从 state.historyStart 开始。 */
  function replayHistory(messages, suppressLastActions = false) {
    toolDetailAlert.close();
    state.subagentResumeCards?.clear();
    resetAppBlocks();
    els.thread.querySelectorAll(".msg, .note, .err").forEach((n) => n.remove());
    state.deferredActions = null; // 被抑制的最后回答操作条（运行状态查证后由 attachRun 补挂）
    const segments = buildReplaySegments(messages, suppressLastActions);
    mountReplaySegments(segments);
    // 只投影最后一轮；向上翻页、展开旧卡片均不能覆盖当前待办。
    setChildTurn(segments.at(-1)?.childTurn);
  }

  /* 只构建回合 DOM（不挂载）。messages[i] 的绝对序号为 state.historyStart + i：
     循环内 messageIndex 是窗口内下标，用户气泡 / 操作条一律换算为绝对序号。
     前插分页时先把 historyStart 设为新页起点，再只用新页消息调用。 */
  function buildReplaySegments(messages, suppressLastActions = false) {
    const base = state.historyStart || 0;
    // 一个带 tool_calls 的助手消息对应一个 turn；其后的 tool 消息按
    // tool_call_id 挂到对应工具卡片上，等下一个 user/assistant 或结尾再收尾，
    // 避免提前 endTurn 触发 settleChips 把未挂结果的卡片标成「已执行」。
    const segments = []; // 每个问答回合：{ els: [用户气泡?, 助手回复?] }（旧→新）
    let openSeg = null;  // 等待助手回复归入的回合（user 消息创建，assistant 归入）
    let turn = null;
    let chips = {}; // tool_call_id -> 工具卡片（DOM）
    const closeTurn = (last = false) => {
      if (!turn) return;
      // 窗口内下标 → 绝对序号：操作条闭包在分页前插 / 窗口起点变化后仍指向同一条消息
      if (turn.responseStart != null) turn.responseStart += base;
      if (turn.responseEnd != null) turn.responseEnd += base;
      finalizePhase(turn, true);
      const empty = !turn.inner.childElementCount;
      endTurn(turn);
      if (empty && turn.seg) {
        // 空回合（无任何产出）：从所属回合中剔除，避免挂载出空白消息
        turn.seg.els = turn.seg.els.filter((e) => e !== turn.wrap);
        if (!turn.seg.els.length) segments.pop();
      } else if (!empty && base > 0 && turn.seg && turn.seg === segments[0] && turn.seg.els[0] === turn.wrap) {
        // 窗口起点切在回复中间：真实起点未知，不挂操作条，避免重新生成 / 分支指向半截回复；
        // 加载更早分页时整窗重建（见 prependHistoryPage）后再挂。
      } else if (!empty && last && suppressLastActions) {
        state.deferredActions = { turn, start: turn.responseStart, end: turn.responseEnd };
      } else if (!empty) {
        mountResponseActions(turn, turn.responseStart, turn.responseEnd);
      }
      turn = null;
      chips = {};
    };
    for (let messageIndex = 0; messageIndex < messages.length; messageIndex++) {
      const m = messages[messageIndex];
      if (m.role === "user") {
        closeTurn();
        const seg = { els: [addUserMsg(m.content || "", false, base + messageIndex, userMetaView(m))] };
        segments.push(seg);
        openSeg = seg;
      } else if (m.role === "subagent") {
        // 子代理工作过程（后端 role='subagent' 消息，content 为 JSON）：
        // 在所属回合内重建卡片，默认收起（完整落库，避免刷屏）
        if (!turn) {
          const seg = openSeg || { els: [] };
          openSeg = null;
          if (!seg.els.length) segments.push(seg); // 无前置用户消息的独立回合
          turn = makeTurn(false);
          turn.seg = seg;
          seg.els.push(turn.wrap);
        }
        if (turn.responseStart == null) turn.responseStart = messageIndex;
        turn.responseEnd = messageIndex;
        const data = parseJsonObject(m.content);
        if (data && Array.isArray(data.events)) {
          const ref = m.detail_deferred === true || data.detail_deferred === true
            ? historyDetailRef(m, messageIndex, data.id) : null;
          turn.seg.childTurn = turn;
          mountSubagentReplay(turn, data, ref);
        }
      } else if (m.role === "assistant") {
        if (!turn) {
          // 首条 assistant 消息：归属到前置用户消息的回合（无则建独立回合）
          const seg = openSeg || { els: [] };
          openSeg = null;
          if (!seg.els.length) segments.push(seg); // 无前置用户消息的独立回合
          turn = makeTurn(false);
          turn.seg = seg;
          seg.els.push(turn.wrap);
        } else if (turn.phase) {
          // 同一回复链中的后续模型轮次（如工具调用后的下一轮请求）：
          // 闭合上一轮，使本条消息成为新一轮——ensurePhase 会绘制
          // 「第 n 轮」分割线，与实时渲染一致（工具链轮次不丢失分隔）。
          finalizePhase(turn, true);
        }
        if (turn.responseStart == null) turn.responseStart = messageIndex;
        turn.responseEnd = messageIndex;
        // 隐式 CoT 摘要标题为「思考轨迹」，完整 CoT 标题为「深度思考」，二者共用轨迹样式。
        if (m.reasoning_summary) {
          m.reasoning_summary.forEach((text, i) => onReasoningSummary(turn, {
            content: text,
            item_id: "replay",
            summary_index: i,
            new: true,
          }, true));
        }
        // 回放历史：详细 CoT 直接以收起态落地（replay=true），
        // 避免逐个播放「展开→收起」过渡动画导致打开会话卡顿
        if (m.reasoning) onReasoning(turn, m.reasoning, true);
        if (m.tool_calls && m.tool_calls.length) {
          // 回放工具调用过程：与实时渲染一致的工具卡片
          const p = ensurePhase(turn);
          m.tool_calls.forEach((call, i) => {
            const registeredName = (call.function && call.function.name) || "tool";
            const name = toolDisplayName(registeredName);
            const key = p.index + ":" + (call.index ?? i);
            const chip = makeToolChip({
              key,
              id: call.id || "",
              name: registeredName,
              displayName: name,
              argumentsRaw: (call.function && call.function.arguments) || "",
              resolved: false,
            });
            p.chips[key] = chip;
            turn.inner.appendChild(chip);
            if (call.id) chips[call.id] = chip;
          });
        }
        if (m.content) onContent(turn, m.content);
        if (m.image_outputs && m.image_outputs.length) {
          m.image_outputs.forEach((image) => onImage(turn, image));
        }
        const timingEl = buildTimingEl(m.timing);
        if (timingEl) turn.inner.appendChild(timingEl);
      } else if (m.role === "tool") {
        if (turn && turn.responseStart != null) turn.responseEnd = messageIndex;
        // 工具执行结果：优先展示 result_consumer 收集的友好提示
        // （tool_results，与实时渲染一致）；旧数据没有时回退到原始 tool 输出。
        const chip = m.tool_call_id && chips[m.tool_call_id];
        if (chip && chip.dataset.resolved !== "true") {
          const deferred = m.detail_deferred === true;
          const results = (m.tool_results && m.tool_results.length)
            ? m.tool_results
            : [{ content: m.content || "" }];
          for (const r of results) {
            appendToolResult(chip, formatToolResult(r.content || ""), r.ok, deferred ? undefined : (m.content || ""));
          }
          if (deferred) {
            toolDetailAlert.setDeferredResult(chip, historyDetailRef(m, messageIndex));
          } else {
            toolDetailAlert.setRawResult(chip, m.content || "");
          }
          // 分页可能只给 visualize 最小回执：立即挂 App Block，但不将其当成完整原始结果。
          mountAppBlock(chip, m.content || "");
        }
        if (turn && m.image_outputs && m.image_outputs.length) {
          m.image_outputs.forEach((image) => onImage(turn, image));
        }
      }
    }
    closeTurn(true);
    return segments;
  }

  function mountReplaySegments(segments) {
    // 渐进挂载：只挂载最近 N 个回合，更早的留在内存（滚动到顶部时再追加）
    state.segments = segments;
    state.segmentStart = Math.max(0, segments.length - SEGMENT_INITIAL);
    for (let i = state.segmentStart; i < segments.length; i++) {
      mountSegment(segments[i]);
    }
    // 内容不足一屏时继续向上补载内存中的回合（不会为填屏发起分页请求）
    while (state.segmentStart > 0 && els.thread.scrollHeight <= els.thread.clientHeight) {
      loadOlderSegments();
    }
    syncOlderHistoryBar();

    els.emptyState.classList.add("hidden");
    scrollToBottom(); // 回放完历史后直接定位到最近聊天内容
  }

  /* 历史回放复用实时子 turn。延迟详情只构建头部与结果摘要，展开后才播放事件。 */
  function mountSubagentReplay(turn, data, ref = null) {
    const id = data.id || "history-" + Object.keys(turn.subagents || {}).length;
    const replaying = turn.replaying;
    turn.replaying = true;
    try {
      onSubagent(turn, { ...data, id, state: "start" });
      const sa = turn.subagents[id];
      sa.subTurn.historical = true;
      if (ref) sa.historyDetail = ref;
      else replaySubagentEvents(turn, id, data.events);
      onSubagent(turn, { ...data, id, state: "done" });
    } finally {
      turn.replaying = replaying;
    }
  }

  function replaySubagentEvents(turn, id, events) {
    const replaying = turn.replaying;
    turn.replaying = true;
    try {
      for (const event of events) onSubagent(turn, { id, sub: event });
    } finally {
      turn.replaying = replaying;
    }
  }

  async function loadSubagentHistory(turn, sa) {
    const ref = sa.historyDetail;
    if (!ref || sa.historyLoading === ref) return;
    sa.historyLoading = ref;
    if (!sa.historyStatus) {
      sa.historyStatus = el("div", "run-retry-status");
      sa.historyStatus.setAttribute("role", "status");
      sa.subTurn.inner.appendChild(sa.historyStatus);
    }
    sa.historyStatus.textContent = "正在加载子代理工作过程…";
    const isTarget = () => sa.card.isConnected && sa.historyDetail === ref;
    const requested = historyDetailIsCurrent(ref);
    try {
      const message = await fetchHistoryDetail(ref);
      if (!isTarget() || !historyDetailIsCurrent(ref)) return;
      const data = historySubagentData(message, ref);
      sa.historyDetail = null;
      sa.historyStatus.remove();
      sa.historyStatus = null;
      if (data.task) sa.taskEl.textContent = data.task;
      if (data.result && sa.resultEl) renderContent(sa.resultEl, data.result);
      replaySubagentEvents(turn, sa.id, data.events);
      finalizePhase(sa.subTurn, true);
      updateSubagentCost(sa, data);
      sa.controls.update({ model: data.model, effort: data.effort });
    } catch (error) {
      if (!isTarget() || (requested && !historyDetailIsCurrent(ref))) return;
      sa.historyStatus.textContent = historyDetailErrorText(error, "收起后重新展开重试");
    } finally {
      if (sa.historyLoading === ref) sa.historyLoading = null;
    }
  }

  /* 历史回放期间把昂贵的 Markdown 渲染挂到所属回合上，回合真正挂载时才执行：
     打开长会话只挂载最近几个回合，其余回合多半永远不会被看到。
     同一目标只保留最后一次渲染（读取的是执行时的最终文本）。 */
  function renderWhenMounted(turn, target, render) {
    const seg = (turn.parentTurn || turn).seg;
    if (!seg || seg.mounted) return render();
    if (!seg.renders) seg.renders = new Map();
    seg.renders.set(target, render);
  }

  function materializeSegment(seg) {
    seg.mounted = true;
    const renders = seg.renders;
    seg.renders = null;
    if (renders) renders.forEach((render) => render());
  }

  /* 挂载一个问答回合（追加到 thread 末尾） */
  function mountSegment(seg) {
    materializeSegment(seg);
    for (const e of seg.els) els.thread.appendChild(e);
  }

  /* 渐进加载：滚动到顶部时向上挂载更早的回合（每次 SEGMENT_BATCH 个）。
     挂载后补偿 scrollTop，保持视口内容不跳动。
     注意：insertBefore 必须使用固定的锚点，否则循环内 firstChild 会随插入
     变化，导致回合内元素倒序（助手回复跑到用户消息前面）。 */
  function loadOlderSegments() {
    for (let n = 0; n < SEGMENT_BATCH && state.segmentStart > 0; n++) {
      const seg = state.segments[--state.segmentStart];
      materializeSegment(seg); // 先在脱离文档的节点上完成渲染，再一次性插入
      const beforeH = els.thread.scrollHeight;
      const beforeT = els.thread.scrollTop;
      const anchor = olderHistoryAnchor(); // 固定锚点：新回合整体插到最前（顶部分页条之后）
      for (const e of seg.els) els.thread.insertBefore(e, anchor);
      if (!state.segmentStart) syncOlderHistoryBar(); // 内存回合挂完才出现分页条，高度变化一并补偿
      // 补偿滚动位置（临时关闭 smooth：立即生效，避免动画与用户滚动竞态）
      const prev = els.thread.style.scrollBehavior;
      els.thread.style.scrollBehavior = "auto";
      els.thread.scrollTop = beforeT + (els.thread.scrollHeight - beforeH);
      els.thread.style.scrollBehavior = prev;
    }
  }

  /* 回放时展示工具结果：原始 tool 消息是 JSON 文本，过长时截断避免刷屏 */
  function formatToolResult(text) {
    const MAX = 200;
    if (text.length <= MAX) return text;
    return text.slice(0, MAX) + " …";
  }

  function historyDetailRef(message, index, subagentId) {
    const start = state.historyStart ?? 0;
    return { cid: state.convId, revision: state.historyRevision, ordinal: start + index,
      role: message.role, callId: message.tool_call_id, subagentId };
  }

  function sameHistoryDetail(a, b) {
    return !!a && a.cid === b.cid && a.revision === b.revision && a.ordinal === b.ordinal
      && a.role === b.role && a.callId === b.callId && a.subagentId === b.subagentId && a.nestedCallId === b.nestedCallId;
  }

  function historyDetailViewMatches(ref) {
    // 前插只扩大窗口，不改变同一版本中已构建（含尚未挂载）卡片的绝对序号。
    return ref.cid === state.convId && ref.ordinal >= (state.historyStart ?? 0) && ref.ordinal < state.historyTotal;
  }

  function historyDetailIsCurrent(ref) {
    return !!ref.cid && Number.isSafeInteger(ref.revision) && ref.revision >= 0
      && Number.isSafeInteger(ref.ordinal) && ref.ordinal >= 0
      && historyDetailViewMatches(ref) && ref.revision === state.historyRevision && !authBlocked();
  }

  function historyDetailErrorText(error, retry) {
    return error?.historyStale ? "历史已更新或版本不可用，请重新打开会话后再试。"
      : "加载历史详情失败，请" + retry + "。";
  }

  async function fetchHistoryDetail(ref) {
    if (!historyDetailIsCurrent(ref)) throw Object.assign(new Error("stale history"), { historyStale: true });
    const resp = await fetch("/api/conversations/" + encodeURIComponent(ref.cid)
      + "/history/" + ref.ordinal + "?revision=" + ref.revision, { cache: "no-store" });
    if (resp.status === 409) throw Object.assign(new Error("stale history"), { historyStale: true });
    if (!resp.ok) throw new Error("history detail request failed");
    const { message } = await resp.json();
    if (!message || message.role !== ref.role || message.detail_deferred === true || typeof message.content !== "string"
        || (ref.callId && message.tool_call_id !== ref.callId)) throw new Error("invalid history detail");
    return message;
  }

  function historySubagentData(message, ref) {
    const data = parseJsonObject(message.content);
    if (!data || !Array.isArray(data.events) || (ref.subagentId && data.id !== ref.subagentId)) {
      throw new Error("invalid subagent detail");
    }
    return data;
  }

  function historyNestedToolResult(message, ref) {
    const events = historySubagentData(message, ref).events.filter((event) =>
      event?.type === "tool_result" && event.tool_call_id === ref.nestedCallId);
    let content = null;
    for (const event of events) {
      if (typeof event.raw_json === "string") content = event.raw_json;
    }
    return { content, tool_results: events };
  }

  /* 流结束后用快照补齐可见工具的原始结果。若本页只有摘要，则只记录按需加载的位置。 */
  function hydrateVisibleToolRaw(messages) {
    const rawByCall = new Map();
    const deferredByCall = new Map();
    const deferredSubagents = new Map();
    for (let index = 0; index < (messages?.length || 0); index++) {
      const message = messages[index];
      if (message.role === "tool" && message.tool_call_id) {
        if (message.detail_deferred === true) {
          deferredByCall.set(message.tool_call_id, { ref: historyDetailRef(message, index), preview: message.content || "" });
        } else rawByCall.set(message.tool_call_id, message.content || "");
      } else if (message.role === "subagent") {
        try {
          const data = JSON.parse(message.content || "null");
          if (message.detail_deferred === true || data?.detail_deferred === true) {
            if (!data?.id) continue;
            const ref = historyDetailRef(message, index, data.id);
            deferredSubagents.set(data.id, ref);
            const sa = state.subagentResumeCards?.get(data.id);
            if (sa?.historyDetail) {
              if (!sameHistoryDetail(sa.historyDetail, ref)) {
                sa.historyDetail = ref;
                if (sa.card.isConnected && !sa.card.classList.contains("collapsed")) {
                  void loadSubagentHistory(sa.subTurn.parentTurn, sa);
                }
              }
            }
            continue;
          }
          for (const event of (data && data.events) || []) {
            if (event.type === "tool_result" && event.tool_call_id && "raw_json" in event) {
              rawByCall.set(event.tool_call_id, event.raw_json);
            }
          }
        } catch (_) { /* 旧版子代理消息可能不是 JSON，忽略即可 */ }
      }
    }
    const selector = ".tool-chip[data-call-id]";
    const chips = new Set(document.querySelectorAll(selector));
    // 渐进挂载仍可能留着已构建但未插入文档的回合；同步后也要更新它们的版本定位。
    for (const segment of state.segments || []) {
      if (!segment.mounted) {
        for (const wrapper of segment.els) wrapper.querySelectorAll(selector).forEach((chip) => chips.add(chip));
      }
    }
    chips.forEach((chip) => {
      if (rawByCall.has(chip.dataset.callId)) {
        const rawResult = rawByCall.get(chip.dataset.callId);
        toolDetailAlert.setRawResult(chip, rawResult);
        mountAppBlock(chip, rawResult);
      } else if (deferredByCall.has(chip.dataset.callId)) {
        const { ref, preview } = deferredByCall.get(chip.dataset.callId);
        toolDetailAlert.setDeferredResult(chip, ref);
        mountAppBlock(chip, preview);
      } else if (chip.dataset.callId && deferredSubagents.has(chip.dataset.subagentId)) {
        const ref = deferredSubagents.get(chip.dataset.subagentId);
        toolDetailAlert.setDeferredResult(chip, { ...ref, nestedCallId: chip.dataset.callId });
      }
    });
  }

  /* 与数据库对齐消息历史（服务端保存了 tool 消息等前端不渲染的内容）。
     有可信窗口与版本时只取增量（since_revision + 窗口起点），否则 / 无法安全拼接时改取最新一页；
     绝不读取完整会话。成功返回 applyHistoryPayload 的结果对象（真值），失败返回 false。
     注意：只更新数据，不重放 DOM；调用方按结果决定是否 replayHistory。 */
  async function syncMessages(cid = state.convId, epoch = state.epoch) {
    if (authBlocked() || !cid) return false;
    try {
      for (let attempt = 0; attempt < 2; attempt++) {
        if (cid !== state.convId || epoch !== state.epoch) return false;
        const delta = attempt === 0 && !!state.historyBase && historyInt(state.historyRevision);
        const seq = state.historySeq;
        const url = historyUrl(cid, delta
          ? { since_revision: state.historyRevision, start: state.historyStart || 0 } : null);
        const resp = await fetch(url, { cache: "no-store" });
        if (authBlocked() || cid !== state.convId || epoch !== state.epoch) return false;
        if (!resp.ok) {
          if (delta && resp.status >= 400 && resp.status < 500 && resp.status !== 404) continue; // 增量不可用 → 最新页
          return false;
        }
        const data = await resp.json();
        if (authBlocked() || cid !== state.convId || epoch !== state.epoch) return false;
        if (seq !== state.historySeq) continue; // 期间窗口已被替换：增量基准失效，改取最新页
        const page = parseHistoryPayload(data.conversation);
        const outcome = page && (delta || page.mode !== "delta") ? applyHistoryPayload(page) : null;
        if (!outcome) {
          if (delta) continue; // 缺口 / 不衔接：整窗重置
          return false;
        }
        state.conv = { ...(state.conv || {}), ...conversationMeta(data.conversation) };
        renderConversationInfo();
        restoreUsage(data.conversation);
        state.subagentResumeCards?.forEach((sa) => sa.controls.refresh());
        hydrateVisibleToolRaw(state.messages);
        return outcome;
      }
      return false;
    } catch (_) { return false; }
  }

  /* 本轮 DOM 能否原样保留：窗口起点不变、增量拼接点不晚于已渲染可信前缀的终点（否则服务端保留了
     DOM 已截掉的消息），且已渲染前缀与新窗口逐条一致（role + content）。
     「未变化」意味着本轮没有写入任何历史，而 DOM 含乐观消息 / 截断 → 必须重放回可信历史。 */
  function historyKeepsDom(outcome, before) {
    if (!outcome || outcome.unchanged || outcome.startChanged || (state.historyStart || 0) !== before.start) return false;
    if (outcome.mode === "delta" && outcome.splice > before.prefixEnd) return false;
    const prefix = before.prefixEnd - before.start;
    if (prefix < 0 || prefix > state.messages.length || prefix > before.display.length) return false;
    for (let i = 0; i < prefix; i++) {
      const a = before.display[i];
      const b = state.messages[i];
      if (a !== b && (!a || !b || a.role !== b.role || a.content !== b.content)) return false;
    }
    return true;
  }

  function renderEmpty() {
    const e = els.emptyState;
    e.textContent = "";
    e.classList.remove("hidden");

    e.appendChild(el("h1", "empty-title", "请坐，想聊点什么？"));
    e.appendChild(
      el("p", "empty-sub", "这段会话固定与 " + roleName(state.role) + " 聊，开场白可以试试下面这些。")
    );

    const info = state.roles[state.role] || {};
    const host = el("div", "empty-host");
    host.appendChild(el("div", "host-name", roleName(state.role)));
    if (info.description) host.appendChild(el("div", "host-desc", info.description));
    host.appendChild(el("span", "host-key", state.role));
    e.appendChild(host);

    const sug = el("div", "sug");
    sug.appendChild(el("div", "sug-title", "可以这样开场"));
    const grid = el("div", "sug-grid");
    (SUGGEST[state.role] || []).forEach((text) => {
      const chip = el("button", "sug-chip", text);
      chip.type = "button";
      chip.addEventListener("click", () => {
        els.input.value = text;
        autosize();
        send();
      });
      grid.appendChild(chip);
    });
    sug.appendChild(grid);
    e.appendChild(sug);
  }

  /* ---------- 对话 ---------- */

  /* 实时文本呈现器：NDJSON 可一次推来很长的字符串，但视觉层始终按 Unicode
     字素推进。待显示队列越长，输出越快；STREAM_MIN_SPEED 是低积压时的
     最低速度兜底（字素/秒），避免短句慢得拖沓，也避免大段内容排队过久。
     高速档不再依赖 setTimeout 的毫秒分辨率，而是按 STREAM_TICK_MS 的节拍
     一次落一批字素，因此上限速度可以远高于「每次一个字」的旧实现。 */
  const STREAM_MIN_SPEED = 52;        // 低积压：正常语速，仍看得清逐字
  const STREAM_MAX_SPEED = 560;       // 高积压：快速追平缓冲区
  const STREAM_SPEED_RAMP = 360;      // 积压多少字素时达到最高速
  const STREAM_TICK_MS = 16;          // 批量节拍，约一帧
  const STREAM_FLOOD_PENDING = 900;   // 超过此积压视为洪峰，超出部分整批落地
  const STREAM_CHUNK_MAX_ANIM = 24;   // 单个淡入片段的字符上限，超出则不再包 span
  const STREAM_CHAR_FADE_MS = 180;
  const streamSegmenter = typeof Intl !== "undefined" && Intl.Segmenter
    ? new Intl.Segmenter(undefined, { granularity: "grapheme" })
    : null;

  function splitStreamGraphemes(text) {
    const value = String(text || "");
    if (!value) return [];
    if (streamSegmenter) {
      return Array.from(streamSegmenter.segment(value), (part) => part.segment);
    }
    // 旧浏览器至少按 Unicode code point 拆分，避免把代理对拆成乱码。
    return Array.from(value);
  }

  function appendStreamAnimated(target, value) {
    const node = el("span", "stream-char", value);
    node.addEventListener("animationend", () => {
      if (node.parentNode) node.replaceWith(document.createTextNode(value));
    }, { once: true });
    target.appendChild(node);
  }

  /* value 可能是单个字素，也可能是一批字素（高速档）。空白与超长片段直接
     落成文本节点：.stream-char 是 inline-block，包住空白/长串会破坏换行。 */
  function appendStreamText(target, value, animated) {
    if (!target || !value) return;
    const text = String(value);
    if (!animated || !/\S/u.test(text)) {
      target.appendChild(document.createTextNode(text));
      return;
    }
    if (text.length <= STREAM_CHUNK_MAX_ANIM && !/\s/u.test(text)) {
      appendStreamAnimated(target, text);
      return;
    }
    text.split(/(\s+)/u).forEach((piece) => {
      if (!piece) return;
      if (!/\S/u.test(piece) || piece.length > STREAM_CHUNK_MAX_ANIM) {
        target.appendChild(document.createTextNode(piece));
        return;
      }
      appendStreamAnimated(target, piece);
    });
  }

  function makeStreamWriter() {
    const epoch = state.epoch;
    const queue = [];
    const drainWaiters = [];
    let pendingText = 0;
    let running = false;
    let timer = null;

    function currentSpeed() {
      // 积压越多越快：开方曲线让「刚开始堆积」就立刻提速，而非线性慢慢爬。
      const ratio = Math.sqrt(
        Math.min(Math.max(pendingText - 1, 0), STREAM_SPEED_RAMP - 1)
        / (STREAM_SPEED_RAMP - 1)
      );
      return STREAM_MIN_SPEED + (STREAM_MAX_SPEED - STREAM_MIN_SPEED) * ratio;
    }

    /* 取出本节拍要显示的字素：从当前项起，向后合并同一目标的连续文本项。 */
    function takeTextBatch(first, budget) {
      const parts = [first.value];
      while (parts.length < budget && queue.length) {
        const next = queue[0];
        if (next.type !== "text" || next.target !== first.target) break;
        queue.shift();
        parts.push(next.value);
      }
      return parts;
    }

    function resolveDrain() {
      running = false;
      const waiters = drainWaiters.splice(0);
      waiters.forEach((resolve) => resolve());
    }

    function pump() {
      timer = null;
      if (epoch !== state.epoch) {
        queue.length = 0;
        pendingText = 0;
        resolveDrain();
        return;
      }
      const item = queue.shift();
      if (!item) {
        resolveDrain();
        return;
      }
      if (item.type === "text") {
        const speed = currentSpeed();
        // 每个节拍按当前速度分配预算；洪峰时把超出阈值的积压额外一次性排掉。
        const perTick = Math.max(1, Math.round(speed * STREAM_TICK_MS / 1000));
        const overflow = Math.max(0, pendingText - STREAM_FLOOD_PENDING);
        const parts = takeTextBatch(item, perTick + overflow);
        pendingText = Math.max(0, pendingText - parts.length);
        appendStreamText(item.target, parts.join(""), true);
        followBottom();
        // 批量落地后按「本批字数 / 速度」休息，并限制在一个字素间隔以内，
        // 避免洪峰批次换来一次过长的停顿。
        const delay = Math.min(1000 * parts.length / speed, 1000 / STREAM_MIN_SPEED);
        timer = window.setTimeout(pump, Math.max(4, Math.round(delay)));
        return;
      }
      if (item.type === "pause") {
        timer = window.setTimeout(pump, item.duration);
        return;
      }
      try { item.run(); } catch (error) { console.error("实时渲染任务失败", error); }
      queueMicrotask(pump);
    }

    function start() {
      if (running) return;
      running = true;
      queueMicrotask(pump);
    }

    function enqueueText(target, text) {
      const parts = splitStreamGraphemes(text);
      if (!parts.length) return;
      if (prefersReducedMotion) {
        queue.push({
          type: "action",
          run: () => appendStreamText(target, parts.join(""), false),
        });
      } else {
        pendingText += parts.length;
        parts.forEach((value) => queue.push({ type: "text", target, value }));
      }
      start();
    }

    function enqueueAction(run) {
      queue.push({ type: "action", run });
      start();
    }

    function enqueuePause(duration) {
      if (!prefersReducedMotion && duration > 0) {
        queue.push({ type: "pause", duration });
        start();
      }
    }

    function drain() {
      if (!running && !queue.length) return Promise.resolve();
      return new Promise((resolve) => drainWaiters.push(resolve));
    }

    /* 停止生成时不丢弃已收到的数据：跳过等待与 fade，按原队列顺序立即落地。 */
    function flush() {
      if (timer !== null) {
        clearTimeout(timer);
        timer = null;
      }
      if (epoch !== state.epoch) {
        queue.length = 0;
        pendingText = 0;
        resolveDrain();
        return;
      }
      let textTarget = null;
      let textBuffer = "";
      const flushText = () => {
        if (textTarget && textBuffer) appendStreamText(textTarget, textBuffer, false);
        textTarget = null;
        textBuffer = "";
      };
      while (queue.length) {
        const item = queue.shift();
        if (item.type === "text") {
          pendingText = Math.max(0, pendingText - 1);
          if (textTarget !== item.target) {
            flushText();
            textTarget = item.target;
          }
          textBuffer += item.value;
        } else if (item.type === "action") {
          flushText();
          try { item.run(); } catch (error) { console.error("实时渲染任务失败", error); }
        }
        // pause 在强制冲刷时直接跳过。
      }
      flushText();
      resolveDrain();
      followBottom();
    }

    return { enqueueText, enqueueAction, enqueuePause, drain, flush };
  }

  function queueVisual(turn, run) {
    const guarded = () => {
      const root = turn && (turn.parentTurn || turn);
      if (root && root.epoch != null && !ownsTurn(root)) return;
      run();
    };
    if (turn && turn.writer) turn.writer.enqueueAction(guarded);
    else guarded();
  }

  function queueStreamText(turn, target, text) {
    if (!text) return;
    if (turn && turn.writer) turn.writer.enqueueText(target, text);
    else appendStreamText(target, text, false);
  }

  /* 聊天详略只投影视图，不改消息、运行状态或 App Block 生命周期。
     独立模块也方便 CJS 离线提取，不能依赖设置面板的初始化先后。 */
  function makeChatDetailProjection() {
    const views = new Set();
    const valid = (value) => ["concise", "standard", "detailed"].includes(value) ? value : "standard";
    let mode = valid(window.NyaliPersonalization?.detail());
    const MAX_SEGMENT = 4096;
    const thinkingLabel = () => {
      const labels = window.NyaliPersonalization?.thinkingLabels?.();
      return labels?.length ? labels[Math.floor(Math.random() * labels.length)] : "正在思考中……";
    };
    // 只输出白名单术语；工具参数、确认问题及未知名称绝不进入状态文案。
    const TOOL_LABELS = new Map([
      ["read_file", "正在读取文件……"], ["read_image", "正在查看图片……"],
      ["list_dir", "正在查看目录……"], ["glob", "正在查找文件……"],
      ["grep", "正在搜索内容……"], ["file_info", "正在查看文件信息……"],
      ["write_file", "正在写入文件……"], ["edit_file", "正在编辑文件……"],
      ["create_dir", "正在创建目录……"], ["copy_file", "正在复制文件……"],
      ["move_file", "正在移动文件……"], ["delete_file", "正在删除文件……"],
      ["shell_exec", "正在执行命令……"], ["shell_get_output", "正在读取命令输出……"],
      ["shell_send_input", "正在发送命令输入……"], ["shell_kill", "正在终止任务……"],
      ["http_request", "正在发送请求……"], ["generate_image", "正在生成图片……"],
      ["convert_to_markdown", "正在转换文档……"], ["visualize", "正在生成可视化……"],
      ["todo", "正在更新任务进度……"], ["load_skill", "正在加载技能……"],
      ["simple_question", "正在准备问题……"], ["subagent", "正在调度子代理……"],
    ]);
    const workingLabel = (name) => TOOL_LABELS.get(name) || "正在执行工具……";
    const toolState = () => ({ name: "", calls: new Map() });
    function rememberTool(state, seg) {
      const key = seg.index ?? seg.id ?? seg.tool_call_id;
      if (typeof seg.name === "string" && seg.name) {
        state.name = seg.name;
        if (key != null) state.calls.set(key, seg.name);
      } else if (typeof seg.tool === "string" && seg.tool) {
        state.name = seg.tool;
      } else if (seg.type === "tool" && key != null) {
        state.name = state.calls.get(key) || "";
      }
      // 无 name 的 result/确认段保持当前工具；多工具交错结果不能倒退状态。
    }

    const subagentLabels = {
      thinking: "正在思考……", content: "正在生成回复……", waiting: "等待你的操作",
      retry: "重试中……", done: "已完工", failed: "未完成",
    };
    const subagentLabel = (sub, kind = sub.kind) => subagentLabels[kind] || workingLabel(sub.tool.name);
    let nextSubagentListId = 0;

    function bind(turn) {
      let stopped = false, timer = null, kind = "thinking", segment = "", sourceKey = null;
      let hasSummary = false, line = null, viewport = null, text = null;
      let genericThinking = thinkingLabel(), painted = null, lastValue = genericThinking, lastRich = false;
      let currentTool = toolState();
      let toggle = null, list = null, expanded = false;
      const subagents = new Map(), batch = new Map(), endedSubagents = new Set();
      const labels = { waiting: "等待你的操作", retry: "重试中……" };
      const view = {
        event, refresh, stop,
        activity(id) {
          const sub = subagents.get(id);
          return sub && subagentLabel(sub);
        },
        waiting: (q) => q?.turn?.parentTurn ? schedule() : status("waiting"),
        resume: (q) => {
          if (q?.turn?.parentTurn) {
            subagents.forEach((sub) => { if (sub.questionId === q.id) sub.kind = "working"; });
            schedule();
          } else status("working");
        },
      };
      views.add(view);

      function ensureLine() {
        if (line) return;
        line = el("div", "chat-detail-status");
        const spark = el("span", "chat-detail-spark", "✦");
        spark.setAttribute("aria-hidden", "true");
        viewport = el("div", "chat-detail-viewport");
        viewport.setAttribute("role", "status");
        // 不逐 token 播报；静态阶段标签可由辅助技术按需读取。
        viewport.setAttribute("aria-live", "off");
        text = el("div", "chat-detail-text");
        viewport.appendChild(text);
        line.append(spark, viewport);
      }

      function showSubagentBatch(visible) {
        line.classList.toggle("has-subagents", visible);
        if (visible && !toggle) {
          toggle = el("button", "chat-detail-subagent-toggle");
          toggle.type = "button";
          toggle.setAttribute("aria-label", "子代理工作详情");
          list = el("ul", "chat-detail-subagent-list");
          list.id = "chat-detail-subagents-" + ++nextSubagentListId;
          toggle.setAttribute("aria-controls", list.id);
          toggle.addEventListener("click", () => { expanded = !expanded; refresh(); });
          line.append(toggle, list);
        }
        if (!toggle) return;
        const open = visible && expanded;
        if (toggle.hidden !== !visible) toggle.hidden = !visible;
        const arrow = open ? "▾" : "▸";
        if (toggle.textContent !== arrow) {
          toggle.textContent = arrow;
          toggle.setAttribute("aria-expanded", String(open));
        }
        if (list.hidden !== !open) list.hidden = !open;
        if (!open) return;
        batch.forEach((sub) => {
          const question = turn.questions?.[sub.questionId];
          const kind = sub.kind !== "done" && sub.kind !== "failed" && question && !question.answered ? "waiting" : sub.kind;
          const label = (modelDisplayName(sub.model) || "子代理") + " " + subagentLabel(sub, kind);
          if (!sub.row) {
            sub.row = el("li", "chat-detail-subagent-row", label);
            list.appendChild(sub.row);
          } else if (sub.row.textContent !== label) sub.row.textContent = label;
        });
      }
      function renderInline(value) {
        text.textContent = "";
        if (window.marked?.parseInline && window.DOMPurify?.sanitize) {
          try {
            // 模型 HTML 不可信：先转义，再解析行内 Markdown；无链接、图片、样式及事件属性。
            const escaped = value.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
            text.innerHTML = window.DOMPurify.sanitize(window.marked.parseInline(escaped), {
              ALLOWED_TAGS: ["strong", "em", "code", "del", "s", "b", "i"], ALLOWED_ATTR: [],
            });
            return;
          } catch (_) { /* Markdown 依赖异常不能影响运行订阅和审批。 */ }
        }
        text.textContent = value;
      }

      function refresh() {
        if (timer !== null) window.clearTimeout(timer);
        timer = null;
        if (stopped) return;
        if (mode === "detailed") {
          if (line) line.remove();
          return;
        }
        ensureLine();
        const pending = Object.values(turn.questions || {}).filter((q) => !q.answered);
        const waiting = pending.length > 0;
        const mainWaiting = pending.some((q) => !q.turn?.parentTurn);
        // 主正文已开始时，子代理的任何事件都不能把淡出状态重新点亮。
        const currentKind = kind === "content" ? "content" : ((mode === "standard" ? mainWaiting : waiting) ? "waiting" : kind);
        const parallel = mode === "concise" && currentKind !== "content" && subagents.size > 0 && batch.size > 1;
        showSubagentBatch(parallel);
        if (line.parentElement !== turn.inner || turn.inner.lastElementChild !== line) {
          const restoreFocus = parallel && line.ownerDocument?.activeElement === toggle;
          turn.inner.appendChild(line);
          if (restoreFocus) toggle.focus({ preventScroll: true });
        }
        if (line.dataset.kind !== currentKind) line.dataset.kind = currentKind;
        line.classList.toggle("is-fading", currentKind === "content" || (mode === "standard" && currentKind !== "thinking"));
        // 只有主思考段允许行内 Markdown；固定文案与不可信模型名一律纯文本。
        let rich = false;
        let value = genericThinking;
        if (parallel) value = subagents.size + " 个子代理正在工作";
        else if (mode === "standard" || (currentKind === "thinking" && segment)) {
          value = segment || genericThinking;
          rich = !!segment;
        } else if (currentKind === "content") {
          value = lastValue; rich = lastRich;
        } else {
          const sub = subagents.values().next().value;
          if (sub) {
            const prefix = sub.model ? modelDisplayName(sub.model) + " 子代理" : "子代理";
            value = prefix + subagentLabel(sub);
          } else value = currentKind === "thinking" ? genericThinking
            : currentKind === "working" ? workingLabel(currentTool.name) : labels[currentKind] || "";
          if (waiting && (mainWaiting || sub?.kind !== "waiting")) value = labels.waiting;
        }
        if (!parallel) { lastValue = value; lastRich = rich; }
        const nextPaint = rich + ":" + value;
        if (painted !== nextPaint) {
          painted = nextPaint;
          if (rich) renderInline(value);
          else text.textContent = value;
        }
        viewport.scrollLeft = viewport.scrollWidth;
        followBottom();
      }

      function schedule() {
        if (stopped || timer !== null) return;
        // 约 20fps 上限；即使详细档也保留最新段，切换无需重新回放 NDJSON。
        timer = window.setTimeout(refresh, 50);
      }

      function status(next, fresh = false) {
        if (stopped) return;
        if (next === "thinking" && (kind !== "thinking" || fresh)) genericThinking = thinkingLabel();
        kind = next;
        schedule();
      }

      function subagentEvent(seg) {
        const id = seg.id ?? seg.subagent_id;
        if (id == null || (seg.state !== "done" && endedSubagents.has(id))) return;
        const ev = seg.sub;
        if (seg.state === "done" || ev?.type === "error") {
          const sub = batch.get(id);
          if (sub) {
            if (typeof seg.model === "string" && seg.model) sub.model = seg.model;
            sub.kind = sub.kind === "failed" || ev?.type === "error" || seg.aborted === true || seg.error ? "failed" : "done";
          }
          subagents.delete(id);
          endedSubagents.add(id);
          schedule();
          return;
        }
        const sub = subagents.get(id) || { model: "", kind: "thinking", tool: toolState() };
        if (typeof seg.model === "string" && seg.model) sub.model = seg.model;
        if (seg.state === "model_changed") sub.kind = "thinking";
        if (ev) {
          if (ev.type === "question" || ev.type === "confirm") sub.questionId = ev.id;
          switch (ev.type) {
            case "round_start": sub.tool = toolState(); sub.kind = "thinking"; break;
            case "reasoning": case "reasoning_summary": case "retry_start": sub.kind = "thinking"; break;
            case "tool": case "tool_result": rememberTool(sub.tool, ev); sub.kind = "working"; break;
            case "image_generation": sub.tool.name = "generate_image"; sub.kind = "working"; break;
            case "confirm": rememberTool(sub.tool, ev); sub.kind = ev.auto ? "working" : "waiting"; break;
            case "question": case "run_wait": sub.kind = "waiting"; break;
            case "question_answered": sub.kind = "working"; break;
            case "retry": sub.kind = "retry"; break;
            case "content": sub.kind = "content"; break;
            case "finish": sub.kind = "working"; break;
            default: return; // usage/state/token 等不抢占其它子代理的活动状态。
          }
        }
        if (!subagents.has(id)) {
          // 上一批全数结束后再启动的子代理不属于同一并行组。
          if (subagents.size === 0) {
            batch.forEach((previous) => previous.row?.remove());
            batch.clear();
            expanded = false;
          }
          batch.set(id, sub);
          subagents.set(id, sub);
        }
        schedule();
      }

      function trace(seg, summary) {
        if ((!seg.content && !seg.new) || (!summary && hasSummary)) return;
        const key = summary ? (seg.item_id || "summary") + ":" + (seg.summary_index ?? 0) : "raw";
        if ((summary && !hasSummary) || seg.new || sourceKey !== key) segment = "";
        if (summary) hasSummary = true;
        sourceKey = key;
        // 任意换行或显式新分片切段；只保留当前段、限制 Markdown 解析量。
        const parts = String(seg.content || "").split(/\r\n|[\r\n]/);
        segment = (parts.length > 1 ? parts[parts.length - 1] : segment + parts[0]).slice(-MAX_SEGMENT);
        status("thinking");
      }

      function event(seg) {
        if (stopped) return;
        switch (seg.type) {
          case "round_start":
            hasSummary = false; sourceKey = null; segment = ""; currentTool = toolState(); status("thinking", true); break;
          case "reasoning": trace(seg, false); break;
          case "reasoning_summary": trace(seg, true); break;
          case "content": if (seg.content) status("content"); break;
          case "tool": case "tool_result": rememberTool(currentTool, seg); status("working"); break;
          case "image_generation": currentTool.name = "generate_image"; status("working"); break;
          case "retry": status("retry"); break;
          case "retry_start": hasSummary = false; segment = ""; sourceKey = null; currentTool = toolState(); status("thinking", true); break;
          case "run_wait":
            if (seg.pending?.scope === "subagent") subagentEvent({ id: seg.pending.subagent_id, sub: seg.pending });
            else if (kind === "content" && Object.values(turn.questions || {}).some((q) => !q.answered && q.turn?.parentTurn)) schedule();
            else status("waiting");
            break;
          case "question":
            if (seg.scope === "subagent") subagentEvent({ id: seg.subagent_id, sub: seg });
            else status("waiting");
            break;
          case "confirm":
            if (seg.scope === "subagent") subagentEvent({ id: seg.subagent_id, sub: seg });
            else { rememberTool(currentTool, seg); status(seg.auto ? "working" : "waiting"); }
            break;
          case "question_answered":
            if (seg.scope === "subagent") subagentEvent({ id: seg.subagent_id, sub: seg });
            else if (turn.questions?.[seg.id]?.turn?.parentTurn) {
              subagents.forEach((sub) => { if (sub.questionId === seg.id) sub.kind = "working"; });
              schedule();
            } else status("working");
            break;
          case "subagent": subagentEvent(seg); break;
          case "run_end": stop(); break;
        }
      }

      function stop() {
        stopped = true;
        if (timer !== null) window.clearTimeout(timer);
        timer = null;
        observer?.disconnect();
        subagents.clear(); batch.clear(); endedSubagents.clear(); currentTool = toolState();
        if (line) line.remove();
        line = viewport = text = toggle = list = null;
        views.delete(view);
      }

      // 仅观察直接子节点，给逐字队列后来挂载的正文/确认卡让位，绝不搬动其 DOM。
      const observer = typeof MutationObserver === "function" ? new MutationObserver(() => {
        if (line?.parentElement === turn.inner && turn.inner.lastElementChild !== line) schedule();
      }) : null;
      observer?.observe(turn.inner, { childList: true });
      refresh();
      return view;
    }

    window.addEventListener("nyali:personalization", (event) => {
      mode = valid(event.detail?.detail ?? window.NyaliPersonalization?.detail());
      views.forEach((view) => view.refresh());
    });
    return { bind };
  }

  const chatDetailProjection = makeChatDetailProjection();

  /* 用户消息尾部冻结着本轮时间注记（服务端 engine.ROUND_TIME_MARKER，用于让历史
     前缀逐字节稳定、命中 prompt cache）：展示 / 复制 / 编辑回填时剥离即可，
     state.messages 必须保留原文，下一轮原样回传。 */
  const ROUND_TIME_MARKER = "【本轮本地时间】";
  function stripRoundTime(text) {
    const raw = String(text || "");
    const i = raw.indexOf(ROUND_TIME_MARKER);
    return i < 0 ? raw : raw.slice(0, i).trimEnd();
  }

  /* mount=false：仅构建 DOM 不挂载（历史回放渐进渲染用）
     messageIndex：该条在 state.messages 中的下标，传入才挂操作条（复制 / 编辑） */
  function addUserMsg(rawText, mount = true, messageIndex = null, meta = null) {
    const text = stripRoundTime(rawText);
    const m = el("div", "msg msg-user");
    if (messageIndex !== null) m.dataset.messageIndex = String(messageIndex);
    const inner = el("div", "msg-inner");
    inner.appendChild(el("div", "msg-bubble", text));
    if (meta) inner.appendChild(renderUserMeta(meta, state.convId));
    if (messageIndex !== null) mountUserActions(inner, messageIndex, text);
    m.appendChild(inner);
    if (mount) {
      els.thread.appendChild(m);
      followBottom();
    }
    return m;
  }

  /* 一条用户消息 → 一个 turn；turn 内按「模型轮次」分组渲染。
     每轮（一次模型请求）以 finish 段为界：思考/正文/工具各自独立成组，
     互不粘连；工具 chip 以「轮次:index」为 key，避免跨轮 index 重置导致合并。 */
  /* mount=false：仅构建 DOM 不挂载（历史回放渐进渲染用） */
  function makeTurn(mount = true) {
    const wrap = el("div", "msg msg-assistant");
    const inner = el("div", "msg-inner");
    wrap.appendChild(inner);
    if (mount) els.thread.appendChild(wrap);
    return {
      wrap,
      inner,
      writer: mount ? makeStreamWriter() : null,
      phases: [],   // 已闭合的轮次
      phase: null,  // 当前轮次（null = 等待下一轮开始）
      lastPhase: null, // 最近闭合的轮次（工具执行提示追加到它下面）
      phaseIndex: 0,
      reasoning: "", // 详细 CoT 汇总（写入对话历史用）
      reasoningSummary: {}, // 隐式 CoT 摘要：key → 文本
      content: "",
      ended: false,
      seg: null,    // 回放构建时归属的问答回合（渐进挂载用）
      responseStart: null, // 该回复在 state.messages 中的首条 Agent 消息索引
      responseEnd: null,   // 该回复（含工具结果）的最后消息索引
      actions: null,
    };
  }

  function onRoundStart(turn, seg) {
    const round = Math.max(1, Number(seg.round) || 1);
    if (turn.phase && turn.round !== round) finalizePhase(turn, true);
    turn.round = round;
    clearRetryWait(turn);
    ensurePhase(turn);
  }

  function onRetry(turn, seg) {
    if (seg.partial) {
      const phase = turn.phase || turn.lastPhase;
      if (phase) {
        phase.normal = false;
        Object.values(phase.chips).forEach((chip) => {
          if (chip.dataset.resolved === "true") return;
          chip.dataset.resolved = "true";
          queueVisual(turn, () => appendToolResult(chip, "未执行 · 输出中断", false, undefined, undefined, true));
        });
      }
      finalizePhase(turn, false);
    }
    clearRetryWait(turn);
    const delay = Number(seg.delay);
    const retryAt = Number(seg.retry_at) * 1000;
    const root = turn.parentTurn || turn;
    if (!Number.isFinite(delay) || delay <= 0 || !Number.isFinite(retryAt) || !ownsTurn(root)) return;

    const card = el("div", "run-retry-status run-retry-wait");
    const header = el("div", "run-retry-head");
    const title = el("strong", "", `等待重试 ${seg.attempt || 1}/${seg.max_retries || 5}`);
    const clock = el("span", "run-retry-clock");
    const bar = el("progress", "run-retry-progress");
    bar.max = delay;
    bar.setAttribute("aria-label", "重试等待进度");
    header.append(title, clock);
    card.append(header, bar);
    if (seg.content) card.appendChild(el("div", "run-retry-reason", seg.content));
    const view = { id: seg.retry_id, card, timer: null };
    turn.retryView = view;

    let action = null;
    let submitting = false;
    if (!turn.parentTurn && seg.can_retry_now && typeof view.id === "string") {
      action = el("button", "run-retry-action", "立即重试");
      action.type = "button";
      const result = el("span", "run-retry-result");
      result.setAttribute("role", "status");
      const row = el("div", "run-retry-actions");
      row.append(action, result);
      card.appendChild(row);
      action.addEventListener("click", async () => {
        if (submitting || turn.retryView !== view || !ownsTurn(root) || root.terminal || Date.now() >= retryAt) return;
        submitting = true;
        action.disabled = true;
        result.textContent = "";
        try {
          const resp = await fetch("/api/conversations/" + encodeURIComponent(root.convId) + "/retry-now", {
            method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ retry_id: view.id }), signal: root.controller?.signal,
          });
          if (turn.retryView !== view || !ownsTurn(root)) return;
          if (resp.ok) result.textContent = "已请求立即重试";
          else if (resp.status === 409) result.textContent = "本次等待已失效";
          else throw new Error("retry-now failed");
        } catch (_) {
          if (turn.retryView !== view || !ownsTurn(root)) return;
          submitting = false;
          result.textContent = "未确认，仍按原计划重试";
          update();
        }
      });
    }

    function update() {
      if (!ownsTurn(root) || root.terminal) {
        clearRetryWait(turn, view.id);
        return false;
      }
      const remaining = Math.max(0, Math.min(delay, (retryAt - Date.now()) / 1000));
      const seconds = Math.ceil(remaining);
      bar.value = delay - remaining;
      clock.textContent = remaining > 0
        ? `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`
        : "正在重试…";
      if (action) action.disabled = submitting || !remaining;
      return remaining;
    }

    function tick() {
      const remaining = update();
      if (remaining > 0) view.timer = setTimeout(tick, Math.min(1000, remaining * 1000));
    }
    tick();
    queueVisual(turn, () => {
      if (turn.retryView !== view) return;
      turn.inner.appendChild(card);
      followBottom();
    });
  }

  function clearRetryWait(turn, id) {
    const view = turn.retryView;
    if (!view || (id != null && id !== view.id)) return;
    clearTimeout(view.timer);
    view.card.remove();
    turn.retryView = null;
  }

  function clearRunRetryWaits(turn) {
    clearRetryWait(turn);
    Object.values(turn.subagents || {}).forEach((sa) => clearRetryWait(sa.subTurn));
  }

  function ensurePhase(turn) {
    if (turn.phase) return turn.phase;
    // 新一轮开始：上一轮的工具结果已全部到达（tool_result 段在 finish 后、下一轮前产出），
    // 给仍未填结果的工具卡片补 fallback，再画分隔线
    if (turn.lastPhase && turn.lastPhase.normal) settleChips(turn.lastPhase, turn);
    const round = turn.round || turn.phases.length + 1;
    if (round > 1 && turn.displayedRound !== round) addRoundDivider(turn, round);
    turn.displayedRound = round;
    const p = {
      index: turn.phaseIndex++,
      summaryWrap: null,
      summaryList: null,
      summaryItems: {},
      summaryTexts: {},
      contentWrap: null,
      chips: {},
      imageCalls: {},
      reasoning: "",
      reasoningSummary: {},
      content: "",
      done: false,
    };
    turn.phase = p;
    return p;
  }

  function addRoundDivider(turn, round) {
    const d = el("div", "round-divider");
    d.appendChild(el("span", "round-divider-label", "第 " + round + " 轮"));
    queueVisual(turn, () => {
      turn.inner.appendChild(d);
      followBottom();
    });
  }

  /* 摘要分点收束：当前活动分点结束（\n\n 续段、上游新分片、正文/工具开始）时，
     把它从流式裸文本换成 Markdown 渲染。渲染动作入逐字队列，保证排在该分点
     全部文本落地之后；回放/无 writer 路径 emit 已即时渲染，无需重复。 */
  function sealSummaryPart(turn, p) {
    const partKey = p.summaryActive;
    if (!partKey) return;
    p.summaryActive = null;
    if (!p.summaryStreamed || !p.summaryStreamed[partKey]) return;
    queueVisual(turn, () => {
      const body = p.summaryItems[partKey];
      renderTraceBody(body, p.summaryTexts[partKey] || "");
      body.classList.add("rendered");
      followBottom();
    });
  }

  /* 思考轨迹自动收起：每个阶段只自动收一次，用户手动展开后不再被抢回去 */
  function collapseSummary(p) {
    if (!p.summaryWrap || p.summaryAutoDone) return;
    p.summaryAutoDone = true;
    p.summaryWrap.classList.add("closed");
    if (p.summaryHead) p.summaryHead.setAttribute("aria-expanded", "false");
  }

  /* 摘要整体结束（正文/工具开始）：收束活动分点，并重置分点游标 */
  function endSummary(turn, p) {
    sealSummaryPart(turn, p);
    p.summaryFlow = {};
  }

  /* 隐式 CoT 摘要：按 item_id + summary_index 分项，以紧凑轨迹展示（标题「思考轨迹」）。 */
  function onReasoningSummary(turn, seg, replay) {
    const text = seg.content || "";
    if (!text) return;
    const key = (seg.item_id || "summary") + ":" + (seg.summary_index ?? 0);
    if (!turn.reasoningSummary) turn.reasoningSummary = {};
    if (seg.new || !(key in turn.reasoningSummary)) turn.reasoningSummary[key] = "";
    turn.reasoningSummary[key] += text;
    pushTrace(turn, key, text, !!seg.new, replay, "思考轨迹");
  }

  /* 轨迹渲染核心：摘要（思考轨迹）与完整思维链（深度思考）共用同一套样式与分点逻辑。
     key：分片标识；isNew：该 key 重新开始；label：头栏标题（先创建的一方决定）。 */
  function pushTrace(turn, key, text, isNew, replay, label) {
    const p = ensurePhase(turn);
    if (!p.summaryWrap) {
      // 回放：收起态落地；实时：展开，正文开始/轮次结束时自动收起一次
      p.summaryWrap = el("div", "reasoning-summary" + (replay ? " replay closed" : " live"));
      const head = el("button", "reasoning-summary-head");
      head.type = "button";
      head.setAttribute("aria-expanded", String(!replay));
      head.appendChild(el("span", "reasoning-summary-spark", "✦"));
      head.appendChild(el("span", "", label));
      const chev = el("span", "reasoning-summary-chev");
      chev.appendChild(chevronIcon(true)); // 展开 ▼；收起时由 CSS 旋转为 ▶
      head.appendChild(chev);
      head.addEventListener("click", () => {
        const closed = p.summaryWrap.classList.toggle("closed");
        head.setAttribute("aria-expanded", String(!closed));
        p.summaryAutoDone = true; // 用户接管后不再自动收起
      });
      p.summaryHead = head;
      p.summaryList = el("div", "reasoning-summary-list");
      const bodyWrap = el("div", "reasoning-summary-body");
      const bodyInner = el("div", "reasoning-summary-body-inner");
      bodyInner.appendChild(p.summaryList);
      bodyWrap.appendChild(bodyInner);
      p.summaryWrap.append(head, bodyWrap);
      queueVisual(turn, () => {
        turn.inner.appendChild(p.summaryWrap);
        followBottom();
      });
    }
    /* 分点规则：上游的 (item_id, summary_index) 首次出现 = 新分片（实心圆）；
       分片内的空行（\n\n 及以上）另起一行但只是续段（空心圆）。分隔符可能被拆在两个 delta 之间，因此换行先挂起计数（pending），
       见到下一个非换行字符才决定：≥2 个 → 新分点（丢弃分隔符）；1 个 → 并入当前分点。
       尾部挂起的换行直接丢弃（等同去除尾随空白）。 */
    if (!p.summaryFlow) { p.summaryFlow = {}; p.summarySeq = 0; }
    let flow = p.summaryFlow[key];
    if (isNew || !flow) flow = p.summaryFlow[key] = { partKey: null, pending: 0 };

    const touched = new Set(); // 无逐字动画时本次调用涉及的分点（调用末尾统一渲染）
    const emit = (partKey, piece) => {
      p.summaryTexts[partKey] += piece;
      if (turn.writer && !replay) {
        if (!p.summaryStreamed) p.summaryStreamed = {};
        p.summaryStreamed[partKey] = true;
        queueStreamText(turn, p.summaryItems[partKey], piece);
      } else {
        touched.add(partKey);
      }
    };
    const startPart = () => {
      sealSummaryPart(turn, p); // 新分点开始 = 上一个活动分点结束（不论 \n\n 还是上游新分片）
      const partKey = key + "#" + (p.summarySeq++); // 全阶段唯一：seg.new 重开同 key 也不会冲突
      // 该 key 的首段 = 真正的新分片（实心圆）；空行切出的续段 = 空心圆（.sub）
      const row = el("div", "reasoning-summary-item" + (flow.partKey ? " sub" : ""));
      row.appendChild(el("span", "reasoning-summary-dot", ""));
      const body = el("div", "reasoning-summary-text");
      row.appendChild(body);
      p.summaryItems[partKey] = body;
      p.summaryTexts[partKey] = "";
      const animate = !!(turn.writer && !replay); // 回放批量落地不做入场动画
      queueVisual(turn, () => {
        if (animate) {
          row.classList.add("enter");
          row.addEventListener("animationend", (e) => {
            if (e.target === row) row.classList.remove("enter");
          }, { once: true });
        }
        p.summaryList.appendChild(row);
        followBottom();
      });
      flow.partKey = partKey;
      flow.pending = 0;
      p.summaryActive = partKey;
    };

    for (const chunk of text.replace(/\r/g, "").split(/(\n+)/)) {
      if (!chunk) continue;
      if (chunk[0] === "\n") { flow.pending += chunk.length; continue; }
      if (flow.pending > 0 && !chunk.trim()) continue; // 换行之间夹带的纯空白：忽略
      if (!flow.partKey || flow.pending >= 2) {
        startPart();
      } else if (flow.pending === 1) {
        emit(flow.partKey, "\n"); // 单个换行属于段内软换行
        flow.pending = 0;
      }
      emit(flow.partKey, chunk);
    }
    // 回放 / 恢复快照：每个分点每次调用只渲染一次（逐行重渲染整段是 O(行²)）
    if (touched.size) {
      touched.forEach((partKey) => {
        const body = p.summaryItems[partKey];
        renderWhenMounted(turn, body, () => renderTraceBody(body, p.summaryTexts[partKey]));
      });
      followBottom();
    }
  }

  /* 完整思维链（标题「深度思考」）：与摘要共用 pushTrace 的轨迹样式。
     turn.reasoning / p.reasoning 仍累积原文（写入对话历史用）。
     replay=true：回放历史——收起态落地、无入场动画。 */
  function onReasoning(turn, text, replay) {
    if (!text) return;
    turn.reasoning += text;
    const p = ensurePhase(turn);
    p.reasoning += text;
    pushTrace(turn, "cot:0", text, false, replay, "深度思考");
  }

  function onContent(turn, text) {
    if (!text) return;
    turn.content += text;
    const p = ensurePhase(turn);
    p.content += text;
    if (!p.contentWrap) {
      endSummary(turn, p); // 正文开始 = 思考摘要结束：收束最后一个分点
      p.contentWrap = el("div", "content");
      p.genuiContext = {
        convId: turn.convId || state.convId,
        navigationSeq: state.navigationSeq,
        allowSend: !turn.parentTurn,
      };
      queueVisual(turn, () => {
        turn.inner.appendChild(p.contentWrap);
        // CoT 结束（正文开始输出）：思考轨迹 / 深度思考自动收起
        collapseSummary(p);
        followBottom();
      });
    }
    if (window.NyaGenUI && (p.genuiMode || p.content.includes("<g"))) {
      p.genuiMode = true;
      if (!p.genuiRenderQueued) {
        p.genuiRenderQueued = true;
        queueVisual(turn, () => {
          p.genuiRenderQueued = false;
          renderAssistantBody(p.contentWrap, p.content, false, p.genuiContext);
          followBottom();
        });
      }
    } else queueStreamText(turn, p.contentWrap, text);
    if (!turn.writer) followBottom();
  }

  function onTool(turn, seg) {
    const p = ensurePhase(turn);
    const key = p.index + ":" + (seg.index ?? 0);
    if (seg.new || !p.chips[key]) {
      endSummary(turn, p); // 工具调用开始 = 思考摘要结束：收束最后一个分点
      const registeredName = seg.name || "tool";
      const displayName = seg.display_name || toolDisplayName(registeredName);
      const chip = makeToolChip({
        key,
        id: seg.id || "",
        name: registeredName,
        displayName,
        argumentsRaw: seg.content || "",
        resolved: false,
        live: !!turn.writer,
      });
      if (turn.subagentRecord?.id) chip.dataset.subagentId = turn.subagentRecord.id;
      p.chips[key] = chip;
      queueVisual(turn, () => {
        turn.inner.appendChild(chip);
        followBottom();
      });
    } else {
      // 增量追加、完成快照替换；复用卡片并同步刷新已打开的参数详情。
      toolDetailAlert.appendInput(p.chips[key], seg.content || "", !!seg.replace);
    }
    if (!turn.writer) followBottom();
  }

  function onImageGeneration(turn, seg) {
    const p = ensurePhase(turn);
    const key = seg.id || "image-generation";
    let status = p.imageCalls[key];
    if (!status) {
      status = el("div", "image-generation-status");
      status.appendChild(el("span", "image-generation-dot", ""));
      status.appendChild(el("span", "image-generation-label", "正在生成图片…"));
      p.imageCalls[key] = status;
      queueVisual(turn, () => turn.inner.appendChild(status));
    }
    const done = seg.status === "completed";
    queueVisual(turn, () => {
      status.classList.toggle("done", done);
      status.querySelector(".image-generation-label").textContent = done ? "图片生成完成" : "正在生成图片…";
      followBottom();
    });
  }

  function generatedImageUrl(image) {
    if (image.url) return image.url;
    if (!state.convId || !image.id) return "";
    return "/api/conversations/" + encodeURIComponent(state.convId)
      + "/generated-images/" + encodeURIComponent(image.id);
  }

  function onImage(turn, image) {
    if (!image || !image.id) return;
    onImageGeneration(turn, { id: image.call_id || image.id, status: "completed" });
    const src = generatedImageUrl(image);
    if (!src) return;
    const figure = el("figure", "generated-image");
    const link = el("a", "generated-image-link");
    link.href = src;
    link.target = "_blank";
    link.rel = "noopener";
    const img = el("img");
    img.src = src;
    img.alt = image.revised_prompt || image.filename || "模型生成的图片";
    img.loading = "lazy";
    img.addEventListener("load", followBottom, { once: true });
    img.addEventListener("error", () => figure.classList.add("error"), { once: true });
    link.appendChild(img);
    const details = [image.filename || "生成图片", image.dimensions || ""].filter(Boolean).join(" · ");
    const caption = el("figcaption", "generated-image-caption", details);
    if (image.path) caption.title = image.path;
    figure.append(link, caption);
    queueVisual(turn, () => {
      turn.inner.appendChild(figure);
      followBottom();
    });
  }

  /* 闭合一轮：先立即封存数据边界，再把最终 Markdown 装订排到逐字队列末尾。
     这样后续 NDJSON 轮次可以继续入队，同时视觉顺序仍严格保持。 */
  function finalizePhase(turn, markChipsDone) {
    const p = turn.phase;
    if (!p || p.done) return;
    p.done = true;
    turn.phase = null;
    p.normal = markChipsDone;
    turn.phases.push(p);
    turn.lastPhase = p;

    const hasStreamText = !!(p.reasoning || p.content || Object.keys(p.summaryTexts).length);
    if (turn.writer && hasStreamText) turn.writer.enqueuePause(STREAM_CHAR_FADE_MS);
    queueVisual(turn, () => {
      if (p.summaryWrap) {
        p.summaryWrap.classList.remove("live");
        p.summaryWrap.classList.add("done");
        collapseSummary(p); // 工具轮等无正文场景：轮次结束兜底收起
        Object.entries(p.summaryItems).forEach(([key, body]) => {
          renderWhenMounted(turn, body, () => renderTraceBody(body, p.summaryTexts[key] || ""));
        });
      }
      if (p.contentWrap && p.content) {
        const wrap = p.contentWrap;
        renderWhenMounted(turn, wrap, () => {
          renderAssistantBody(wrap, p.content, true, p.genuiContext);
        });
      }
      // 追加收起按钮 + 重排正文会撑高内容：若用户本就贴着底部，把视口带回到最底。
      followBottom();
    });
  }

  /* 工具执行结果：优先按 tool_call_id 精确归属；兼容旧流时再回退到
     下一个未完成胶囊。同一工具可附加多条结果简述，但只保留一份原始结果。 */
  function onToolResult(turn, seg) {
    const p = turn.lastPhase || ensurePhase(turn);
    const all = Object.values(p.chips);
    const chip = (seg.tool_call_id && all.find((c) => c.dataset.callId === seg.tool_call_id))
      || all.find((c) => c.dataset.resolved !== "true");
    if (!chip) return;
    // 先标记逻辑状态，避免视觉队列尚未执行时后续结果误归属到同一未完成胶囊。
    chip.dataset.resolved = "true";
    queueVisual(turn, () => {
      const rawResult = Object.prototype.hasOwnProperty.call(seg, "raw_json")
        ? seg.raw_json
        : undefined;
      appendToolResult(
        chip,
        seg.content,
        seg.ok,
        rawResult
      );
      mountAppBlock(chip, rawResult);
      followBottom();
    });
  }

  /* ---------- 子代理卡片（subagent 流段） ----------

     协议（server/engine.py 产出）：
       {'type':'subagent', 'id', 'state':'start', 'task', 'agent_type'} → 建卡片
       {'type':'subagent', 'id', 'sub': {reasoning|content|tool|tool_result|finish|state}}
                                                              → 渲染进卡片
       {'type':'subagent', 'id', 'state':'done', 'result', 'tokens'} → 完成态

     agent_type：read（只读）/ work（执行）/ fork（分叉），旧数据缺省时不显示类型徽标。
     sub.state（namespace=todo）是子代理自己的独立待办，渲染在卡片工作过程顶部。

     复用主对话的渲染函数：每个子代理持有一个「子 turn 壳」
     （inner/phase/phases/chips 等字段与主 turn 同构），
     onReasoning/onContent/onTool/onToolResult/finalizePhase 直接作用于它。 */
  const SUBAGENT_TYPES = {
    read: { label: "只读", hint: "只读子代理：独立上下文，只携带只读工具" },
    work: { label: "执行", hint: "执行子代理：独立上下文，携带可写工具集" },
    fork: { label: "分叉", hint: "分叉子代理：继承主代理完整上下文，沿用主模型与推理强度" },
  };

  function modelDisplayName(id) {
    const model = state.models.find((item) => item.id === id);
    return model ? (model.display_name || model.id) : String(id || "");
  }

  /* 子代理控制只对本页正在订阅的活跃卡片开放（停止或换模型）。 */
  function subagentControlGate(turn, sa) {
    const root = turn.parentTurn || turn;
    if (sa.done) return { ok: false, reason: "子代理已结束" };
    if (sa.subTurn.historical || root.historical || root.replaying) return { ok: false, reason: "历史记录不可控制" };
    if (state.readOnly) return { ok: false, reason: "只读会话不可控制" };
    if (!ownsTurn(root) || root.terminal) return { ok: false, reason: "所属运行已结束或不在本页订阅中" };
    return { ok: true };
  }

  function subagentResumeGate(sa) {
    if (!sa.done || !sa.aborted || sa.convId !== state.convId || state.readOnly || authBlocked()) {
      return { ok: false };
    }
    const resumeId = state.conv?.subagent_resumes?.[sa.id];
    return {
      ok: typeof resumeId === "string" && !state.busy,
      resumeId,
      reason: state.busy ? "会话运行结束后才能继续子代理" : "",
    };
  }

  async function sendSubagentControl(sa, payload) {
    const { convId, id } = sa;
    if (payload.action !== "resume") return WB.subagent.sendControl(fetch, convId, id, payload);
    const epoch = state.epoch;
    setBusyUI(true);
    const result = await WB.subagent.sendControl(fetch, convId, id, payload);
    if (authBlocked() || state.epoch !== epoch || state.convId !== convId) return result;
    if (result.ok || result.status === 409 || result.status === 0 || result.status >= 500) {
      // 请求可能已经被接受，只读取运行状态；不会自动再次发起继续请求。
      void attachRun(convId, result.ok ? {} : { notice: result.text });
    } else {
      setBusyUI(false);
    }
    return result;
  }

  /* 根回合结束（完成 / 失败 / 取消）时仍未收到 done 的子代理：如实标成「未完成」，不再显示运行中。 */
  function settleSubagents(turn) {
    Object.values(turn.subagents || {}).forEach((sa) => {
      if (sa.done) return;
      sa.done = true;
      sa.aborted = true;
      sa.toggle.disabled = false;
      if (sa.controls) sa.controls.setActive(false);
      queueVisual(turn, () => {
        sa.card.classList.remove("is-active");
        sa.card.classList.add("error", "is-ended");
        const note = el("div", "subagent-result");
        note.appendChild(el("span", "subagent-result-mark-warn", "⚠"));
        note.appendChild(el("span", "subagent-result-text", "运行已结束，子代理没有返回完成结果"));
        sa.log.appendChild(note);
        updateChildStatus(sa);
      });
    });
  }

  function updateSubagentType(sa, seg) {
    const info = seg && SUBAGENT_TYPES[seg.agent_type];
    if (!sa || !info) return;
    sa.typeEl.textContent = info.label;
    sa.typeEl.dataset.type = seg.agent_type;
    sa.typeEl.title = info.hint;
    sa.typeEl.hidden = false;
  }

  /* 聊天详情和侧栏共用同一份快照，不合并进主代理的 rail.todo。 */
  function onSubagentState(turn, sa, ev) {
    if (!ev || ev.namespace !== "todo") return;
    const data = Array.isArray(ev.data) ? ev.data : [];
    sa.todos = data;
    if (sa.row && rail.childTurn === turn) updateChildRow(sa);
    queueVisual(turn, () => {
      if (!data.length) {
        if (sa.todoBlock) sa.todoBlock.remove();
        sa.todoBlock = null;
        return;
      }
      if (!sa.todoBlock) {
        const block = el("section", "state-block subagent-todo");
        block.dataset.ns = "todo";
        block.appendChild(el("h4", "state-block-title", "子代理待办"));
        block.appendChild(el("div", "state-block-body"));
        // 详情悬浮卡与侧栏状态卡同一套（侧栏的事件委托挂在 agentProgress 上，这里单独绑定）
        block.addEventListener("mouseover", (e) => {
          const li = e.target.closest(".todo-item.has-detail");
          if (li) showTodoTip(li, li.dataset.detail);
        });
        block.addEventListener("mouseout", (e) => {
          if (e.target.closest(".todo-item")) hideTodoTip();
        });
        const body = sa.subTurn.inner;
        body.insertBefore(block, body.firstChild);
        sa.todoBlock = block;
      }
      renderTodoList(sa.todoBlock.querySelector(".state-block-body"), data);
    });
  }

  // 同批成员可能被普通工具隔开；只认引擎批次，不按到达时间猜测旧记录。
  function mountChildCard(turn, sa, seg) {
    if (!seg.group_id || !(seg.group_size > 1) || seg.resumed) {
      turn.inner.appendChild(sa.card);
      return;
    }
    const groups = turn.childGroups ||= new Map();
    let group = groups.get(seg.group_id);
    if (!group) {
      const box = el("section", "subagent-group");
      const head = el("div", "subagent-group-head");
      const count = el("span", "subagent-group-count");
      const bar = el("progress", "subagent-group-progress");
      bar.max = seg.group_size;
      bar.setAttribute("aria-label", "子代理结束进度");
      const all = el("button", "subagent-all");
      all.type = "button";
      const grid = el("div", "subagent-grid");
      head.append(el("strong", null, "并行子代理"), bar, count, all);
      box.append(head, grid);
      turn.inner.appendChild(box);
      group = { box, grid, all, count, bar, members: new Set() };
      all.addEventListener("click", () => {
        const expand = [...group.members].some(child => child.card.classList.contains("collapsed"));
        group.expandAll = expand;
        for (const child of group.members) {
          child.userExpanded = expand;
          setChildExpanded(child, expand || child.toggle.disabled);
        }
      });
      groups.set(seg.group_id, group);
    }
    group.members.add(sa);
    sa.group = group;
    group.grid.appendChild(sa.card);
    if (group.expandAll) {
      sa.userExpanded = true;
      setChildExpanded(sa, true);
    }
    updateChildGroup(group);
  }

  function updateChildGroup(group) {
    const members = [...group.members];
    if (members.length === 0) { group.box.remove(); return; }
    const finished = members.filter(sa => sa.done).length;
    const failed = members.filter(sa => sa.aborted).length;
    const open = members.filter(sa => !sa.card.classList.contains("collapsed")).length;
    group.grid.style.setProperty("--open", Math.max(open, 1));
    group.all.textContent = open === members.length ? "全部收起" : "全部展开";
    group.all.disabled = members.every(sa => sa.toggle.disabled);
    group.bar.value = finished;
    group.count.textContent = `${finished}/${group.bar.max} ` + (failed ? `已结束 · ${failed} 未完成` : "已完成");
    group.count.classList.toggle("is-error", !!failed);
  }

  function updateChildStatus(sa) {
    const turn = sa.subTurn.parentTurn;
    const text = sa.done ? (sa.aborted ? "未完成" : "已完成") : sa.waiting ? "等待操作"
      : turn.detailView?.activity(sa.id) || "执行中";
    if (sa.activity.textContent === text) return;
    sa.activity.textContent = text;
    sa.card.classList.toggle("is-waiting", !!sa.waiting && !sa.done);
    sa.badge.textContent = sa.done ? (sa.aborted ? "⚠" : "✓") : "◈";
    if (sa.group && sa.done) updateChildGroup(sa.group);
    if (sa.row && rail.childTurn === turn) updateChildRow(sa);
  }

  function setChildFocus(sa, focused) {
    sa.card.classList.toggle("is-focused", focused);
    sa.focusBtn.setAttribute("aria-pressed", String(focused));
    sa.focusBtn.title = focused ? "还原布局 (Esc)" : "专注查看";
    sa.focusBtn.setAttribute("aria-label", sa.focusBtn.title);
    sa.focusBtn.textContent = focused ? "⤡" : "⤢";
    if (sa.group) sa.group.focused = focused ? sa : null;
  }

  // 观察实际排版而不是事件到达时间：流式书写、Markdown 和图片会在不同帧改变高度。
  function bindChildScroll(sa) {
    const { pane, log, latest } = sa;
    let follow = !sa.done;
    let lastTop = 0;
    const atBottom = () => pane.scrollHeight - pane.scrollTop - pane.clientHeight <= 4;
    function sync() {
      if (!pane.clientHeight || sa.card.classList.contains("collapsed")) return;
      if (follow && !sa.waiting) {
        pane.scrollTop = pane.scrollHeight;
        lastTop = pane.scrollTop;
      }
      latest.hidden = atBottom();
    }
    const observer = new ResizeObserver(sync);
    observer.observe(log);
    observer.observe(pane);
    pane.addEventListener("scroll", () => {
      if (!pane.clientHeight || sa.card.classList.contains("collapsed")) return;
      // 上一帧自动滚动的事件可能晚于下一批输出；只有向上离开底部才暂停。
      const bottom = atBottom();
      if (bottom || pane.scrollTop < lastTop) follow = bottom;
      lastTop = pane.scrollTop;
      latest.hidden = bottom;
    }, { passive: true });
    latest.addEventListener("click", () => {
      follow = true;
      pane.focus({ preventScroll: true });
      pane.scrollTop = pane.scrollHeight;
      lastTop = pane.scrollTop;
      latest.hidden = true;
    });
    log.querySelector("summary").addEventListener("click", () => { follow = false; });
    sa.scrollBound = true;
  }

  function setChildExpanded(sa, expanded) {
    sa.card.classList.toggle("collapsed", !expanded);
    sa.toggle.setAttribute("aria-expanded", String(expanded));
    if (!expanded) {
      sa.card.classList.remove("is-inspecting");
      if (sa.card.classList.contains("is-focused")) setChildFocus(sa, false);
    } else if (!sa.scrollBound) bindChildScroll(sa);
    if (sa.group) updateChildGroup(sa.group);
    if (expanded && sa.historyDetail) void loadSubagentHistory(sa.subTurn.parentTurn, sa);
    if (expanded && sa.resultEl && !sa.resultEl.hasChildNodes()) renderContent(sa.resultEl, sa.result);
  }

  function onSubagent(turn, seg) {
    if (!turn.subagents) turn.subagents = Object.create(null);
    let sa = turn.subagents[seg.id];
    if (!sa) {
      // 手动继续的活跃卡片单独放在末尾，避免旧中断卡片重复显示。
      const cards = state.subagentResumeCards ||= new Map();
      const previous = seg.resumed && !turn.seg ? cards.get(seg.id) : null;
      if (previous) {
        previous.card.remove();
        if (previous.group) {
          const group = previous.group;
          group.members.delete(previous);
          group.bar.max -= 1;
          updateChildGroup(group);
        }
      }
      // 即使 start 丢失也建占位卡；完整 recovery 正常会先重放 start。
      const card = el("div", "subagent-card");
      const head = el("div", "subagent-head");
      const badge = el("span", "subagent-badge", "◈");
      const title = el("span", "subagent-title");
      const activity = el("span", "subagent-activity");
      head.append(badge, activity);
      const typeEl = el("span", "subagent-type");
      typeEl.hidden = true;
      head.appendChild(typeEl);
      const costEl = el("span", "subagent-cost");
      costEl.setAttribute("aria-live", "polite");
      head.appendChild(costEl);
      const toggle = el("button", "subagent-toggle");
      toggle.type = "button";
      toggle.appendChild(title);
      toggle.addEventListener("click", () => {
        const expand = card.classList.contains("collapsed");
        sa.userExpanded = expand;
        if (sa.group && !expand) sa.group.expandAll = false;
        setChildExpanded(sa, expand);
      });
      const focusBtn = el("button", "subagent-focus");
      focusBtn.type = "button";
      focusBtn.addEventListener("click", () => {
        setChildFocus(sa, !card.classList.contains("is-focused"));
        head.scrollIntoView({ block: "nearest" });
      });
      card.addEventListener("keydown", e => {
        if (e.key !== "Escape" || e.defaultPrevented || !card.classList.contains("is-focused")) return;
        e.stopPropagation();
        setChildFocus(sa, false);
        focusBtn.focus();
      });
      head.append(toggle, focusBtn);
      const task = el("details", "subagent-task");
      const taskEl = el("div", null, seg.task || "（无任务描述）");
      task.append(el("summary", null, "任务指令"), taskEl);
      const body = el("div", "subagent-body");
      const pane = el("div", "subagent-scroll");
      pane.tabIndex = 0;
      pane.setAttribute("role", "region");
      pane.setAttribute("aria-label", "子代理执行详情");
      const log = el("div", "subagent-log");
      log.append(task, body);
      pane.appendChild(log);
      const latest = el("button", "subagent-latest", "↓ 最新");
      latest.type = "button";
      latest.hidden = true;
      latest.title = "滚到底部并跟随最新输出";
      card.append(head, pane, latest);
      card.classList.add("is-active");
      sa = turn.subagents[seg.id] = {
        id: seg.id, convId: turn.convId || state.convId,
        card, toggle, focusBtn, pane, log, latest, badge, title, activity, costEl, taskEl, typeEl, todoBlock: null,
        todos: Array.isArray(seg.todos) ? seg.todos : previous?.todos || [],
        cost: 0, costComplete: false, model: seg.model,
        subTurn: {
          inner: body, writer: turn.writer || null, phase: null, phases: [], phaseIndex: 0,
          lastPhase: null, chips: {}, reasoning: "", reasoningSummary: {}, content: "", ended: false,
          seg: null, convId: turn.convId, parentTurn: turn, replaying: turn.replaying,
        },
      };
      sa.subTurn.subagentRecord = sa;
      setChildFocus(sa, false);
      setChildExpanded(sa, false);
      title.textContent = "子代理";
      // 停止和切换模型走活跃控制；继续走可用的历史检查点。
      sa.controls = WB.subagent.createHeader({
        el,
        head,
        modelName: modelDisplayName,
        models: () => state.models,
        effortName: subagentEffortName,
        canControl: () => subagentControlGate(turn, sa),
        canResume: () => subagentResumeGate(sa),
        send: (payload) => sendSubagentControl(sa, payload),
      });
      cards.set(sa.id, sa);
      card.insertBefore(sa.controls.form, pane);
      card.insertBefore(sa.controls.status, pane);
      sa.controls.update({ model: seg.model, effort: seg.effort });
      updateSubagentCost(sa, seg);
      updateSubagentType(sa, seg);
      queueVisual(turn, () => mountChildCard(turn, sa, seg));
      if (previous?.todos.length) onSubagentState(turn, sa, { namespace: "todo", data: sa.todos });
    }
    if (rail.childTurn === turn && !sa.row) addChildRow(sa);
    if (seg.state === "start") {
      if (seg.task) {
        sa.taskEl.textContent = seg.task;
        const parts = seg.task.trim().split(/[\r\n。；]+/, 4).map(s => s.trim()).filter(Boolean);
        const first = parts.find(s => !/^(项目|工作目录|仓库|目录)\s*[:：]?\s*(?:[A-Za-z]:[\\/]|\/)/.test(s)) || parts[0] || "子代理";
        sa.title.textContent = first.length > 80 ? first.slice(0, 79) + "…" : first;
        sa.toggle.title = sa.title.textContent;
        sa.pane.setAttribute("aria-label", sa.title.textContent + " · 执行详情");
      }
      updateChildStatus(sa);
      updateSubagentCost(sa, seg);
      updateSubagentType(sa, seg);
      sa.controls.update({ model: seg.model, effort: seg.effort });
      sa.controls.refresh();
      return;
    }
    if (seg.state === "model_changed") {
      clearRetryWait(sa.subTurn);
      updateSubagentCost(sa, seg);
      sa.controls.update({ model: seg.model, effort: seg.effort });
      updateChildStatus(sa);
      if (sa.row) updateChildRow(sa);
      if (seg.model) sa.controls.setStatus("已切换到 " + modelDisplayName(seg.model), false, seg.effort);
      return;
    }
    const st = sa.subTurn;
    st.replaying = turn.replaying;
    if (seg.sub) {
      const ev = seg.sub;
      if (!sa.done && !turn.seg) updateChildStatus(sa);
      switch (ev.type) {
        case "round_start": onRoundStart(st, ev); break;
        case "retry": onRetry(st, ev); break;
        case "retry_start": clearRetryWait(st, ev.retry_id); break;
        case "reasoning": onReasoning(st, ev.content || "", turn.replaying); break;
        case "reasoning_summary": onReasoningSummary(st, ev, turn.replaying); break;
        case "content": onContent(st, ev.content || ""); break;
        case "tool": onTool(st, ev); break;
        case "image_generation": onImageGeneration(st, ev); break;
        case "image": onImage(st, ev.image || ev); break;
        case "tool_result": onToolResult(st, ev); break;
        case "usage": onUsage(st, ev); break;
        case "question": onQuestion(st, ev); break;
        case "confirm": onConfirm(st, ev); break;
        case "question_answered": {
          const q = turn.questions && turn.questions[ev.id];
          if (q) markAnswered(q, ev.answer);
          break;
        }
        case "finish": clearRetryWait(st); finalizePhase(st, true); break;
        case "error":
          clearRetryWait(st);
          queueVisual(turn, () => {
            sa.card.classList.add("error");
            // 简洁档摊平卡片后没有错误边框，用独立安全文本保留错误信息。
            sa.card.appendChild(el("div", "chat-detail-subagent-error run-retry-status", ev.content || "子代理发生错误"));
          });
          break;
        case "state": onSubagentState(turn, sa, ev); break;
      }
    } else if (seg.state === "done" && !sa.done) {
      sa.done = true;
      clearRetryWait(st);
      updateSubagentType(sa, seg);
      // 未完成（轮数超限 / 重试耗尽 / 上游报错 / 用户取消）由引擎在 done 段与
      // 落库的 role='subagent' 消息里给出 aborted + error；写回主调用的 result
      // 本身就是「⚠ 未完成」说明，卡片不能再标成绿色成功。缺字段的旧数据按成功渲染。
      const aborted = seg.aborted === true || !!seg.error;
      sa.aborted = aborted;
      finalizePhase(st, true);
      updateSubagentCost(sa, seg);
      sa.controls.update({ model: seg.model, effort: seg.effort });
      sa.toggle.disabled = false;
      sa.controls.setActive(false);
      queueVisual(turn, () => {
        sa.card.classList.remove("is-active");
        sa.card.classList.add(aborted ? "error" : "done");
        sa.result = seg.result || seg.error;
        if (sa.result) {
          const res = el("div", "subagent-result");
          res.appendChild(aborted
            ? el("span", "subagent-result-mark-warn", "⚠")
            : el("span", "subagent-result-mark", "✓"));
          // 收起时只有纯文本；链接、图片和完整 Markdown 在用户展开后才挂载。
          const preview = sa.result.slice(0, 240).trim().replace(/^#{1,6}\s*/, "").replace(/\*\*|`/g, "");
          sa.resultEl = el("div", "subagent-result-text");
          res.append(el("span", "subagent-preview", preview), sa.resultEl);
          if (!sa.card.classList.contains("collapsed")) renderContent(sa.resultEl, sa.result);
          sa.log.appendChild(res);
        }
        if (!sa.userExpanded && !sa.aborted) setChildExpanded(sa, false);
        updateChildStatus(sa);
        followBottom();
      });
    }
  }

  function questionTurn(turn, seg) {
    if (seg.scope !== "subagent" || !seg.subagent_id) return turn;
    if (!turn.subagents || !turn.subagents[seg.subagent_id]) {
      onSubagent(turn, { id: seg.subagent_id, state: "start" });
    }
    return turn.subagents[seg.subagent_id].subTurn;
  }

  function setQuestionEnabled(q, enabled) {
    q.enabled = enabled;
    [...(q.controls || []), ...(q.buttons || [])].forEach((control) => { control.disabled = !enabled; });
  }

  function activateQuestion(q) {
    if (q.answered || !ownsTurn(q.turn)) return;
    setQuestionEnabled(q, true);
    q.resolved = false;
    const sa = q.turn.subagentRecord;
    if (sa) {
      sa.waiting = true;
      if (sa.group?.focused && sa.group.focused !== sa) setChildFocus(sa.group.focused, false);
      sa.toggle.disabled = true;
      setChildExpanded(sa, true);
      updateChildStatus(sa);
      q.card.scrollIntoView({ block: "nearest" });
    }
    state.waiting = true;
    syncSkyRun();
    (q.turn.parentTurn || q.turn).detailView?.waiting(q);
    if (q.focusTarget) q.focusTarget.focus();
  }

  // 恢复准备失败时，服务端会重新发布同一 qid。它不是重复展示，
  // 而是明确告知旧回答尚未消费检查点；实时流与 recovery 回放均须重新开放。
  function reopenQuestion(q) {
    q.generation = (q.generation || 0) + 1;
    q.answered = false;
    q.resolved = false;
    q.card.classList.remove("answered");
    q.card.querySelectorAll(".question-answer").forEach((node) => node.remove());
    const root = q.turn.parentTurn || q.turn;
    q.turn.pendingQ = q;
    root.pendingQ = q;
    setQuestionEnabled(q, false);
    if (!root.replaying && !q.turn.historical) activateQuestion(q);
  }

  function registerQuestion(turn, q) {
    const root = turn.parentTurn || turn;
    q.turn = turn;
    root.questions = root.questions || {};
    root.questions[q.id] = q;
    turn.pendingQ = q;
    root.pendingQ = q;
    q.resolve = (value) => handleAnswer(turn, q, value);
    setQuestionEnabled(q, false);
    if (!root.replaying && !turn.historical) activateQuestion(q);
  }

  /* ---------- 状态卡（会话级状态，agent 单向维护、前端只读展示） ---------- */

  /* 待办列表渲染器：data 与引擎 state 段 / 恢复 API 同构
     [{key, value: {title, detail, status}, updated_at}]

     支持收起：标题行内嵌收起按钮；收起后仅显示任务进度条，
     列表整体以 grid-rows 动画收起。收起状态存于 .state-block 的
     dataset.collapsed，state 段重渲染时保留。 */
  function renderTodoList(box, data) {
    const block = box.closest(".state-block");
    const collapsed = !!(block && block.dataset.collapsed === "1");
    box.innerHTML = "";
    const items = (data || []).map((r) => ({ id: r.key, ...(r.value || {}) }));
    const total = items.length;
    // 进度语义：x = 已完结（completed）或已抛弃（cancelled）的任务数，y = 总数
    const done = items.filter((it) =>
      it.status === "completed" || it.status === "cancelled").length;

    // 标题行：收起按钮（▾/▸）+ 任务进度条（收起时可见）
    if (block) {
      const title = block.querySelector(".state-block-title");
      if (title) {
        let toggle = title.querySelector(".todo-toggle");
        if (!toggle) {
          toggle = el("button", "todo-toggle", "");
          toggle.type = "button";
          toggle.setAttribute("aria-label", "收起 / 展开待办列表");
          toggle.addEventListener("click", () => {
            const b = box.closest(".state-block");
            if (!b) return;
            const next = b.dataset.collapsed === "1" ? "0" : "1";
            b.dataset.collapsed = next;
            b.classList.toggle("collapsed", next === "1");
            const t = b.querySelector(".todo-toggle");
            if (t) t.textContent = next === "1" ? "▸" : "▾";
          });
          title.appendChild(toggle);
        }
        toggle.textContent = collapsed ? "▸" : "▾";
        let summary = title.querySelector(".todo-summary");
        if (!summary) {
          summary = el("span", "todo-summary", "");
          summary.setAttribute("role", "progressbar");
          summary.setAttribute("aria-valuemin", "0");
          const track = el("span", "todo-progress-track");
          track.appendChild(el("span", "todo-progress-fill"));
          const text = el("span", "todo-progress-text", "");
          summary.append(track, text);
          title.appendChild(summary);
        }
        const pct = total ? Math.round((done / total) * 100) : 0;
        summary.setAttribute("aria-valuemax", String(total));
        summary.setAttribute("aria-valuenow", String(done));
        summary.querySelector(".todo-progress-fill").style.width = pct + "%";
        summary.querySelector(".todo-progress-text").textContent = `${done}/${total}`;
      }
    }

    const wrap = el("div", "todo-collapse");
    const list = el("ul", "todo-list");
    items.forEach((it) => list.appendChild(buildTodoItem(it)));
    wrap.appendChild(list);
    box.appendChild(wrap);
  }

  /* 右栏显示编号与详情，旧状态卡保留悬浮详情。 */
  function buildTodoItem(it, index) {
    const st = it.status === "completed" ? "completed"
      : (it.status === "in_progress" ? "in_progress"
        : (it.status === "cancelled" ? "cancelled" : "pending"));
    const li = el("li", "todo-item todo-" + st);
    const numbered = index !== undefined;
    const detail = it.detail && it.detail.trim() ? it.detail : "";
    if (detail && !numbered) {
      li.dataset.detail = detail;
      li.classList.add("has-detail");
    }
    const mark = el("span", "todo-mark", numbered ? String(index + 1) : "");
    if (!numbered) mark.setAttribute("aria-hidden", "true");
    const body = el("span", "todo-body");
    body.appendChild(el("span", "todo-title", it.title || "（无标题）"));
    const labels = { completed: "已完成", in_progress: "进行中", cancelled: "已放弃", pending: "待开始" };
    body.appendChild(el("span", "sr-only", "（" + labels[st] + "）" + (!numbered && detail ? "：" + detail : "")));
    if (numbered && detail) body.appendChild(el("span", "todo-detail", detail));
    li.append(mark, body);
    return li;
  }

  /* 计划任务：只在进入「计划」标签、点刷新、或操作（触发 / 取消）响应时读取；
     倒计时每秒在本地刷新文字与进度，到点显示「等待执行」，绝不为此请求服务端。 */
  function refreshScheduleCountdowns() {
    if (document.hidden || rail.tab !== "schedule") return;
    els.wbScheduleBody.querySelectorAll(".wb-schedule-progress").forEach((node) => WB.rail.updateCountdown(node));
  }

  async function performScheduleAction(taskId, action, card) {
    const cid = state.convId;
    if (!cid) return;
    if (state.readOnly || authBlocked()) {
      announce(state.readOnly ? "只读会话不能操作计划任务" : "尚未通过认证，无法操作计划任务");
      return;
    }
    if (action !== "trigger" && action !== "cancel") return;
    const buttons = card.querySelectorAll("button.wb-mini-btn");
    buttons.forEach((button) => { button.disabled = true; });
    try {
      const suffix = action === "trigger"
        ? "/schedule/" + encodeURIComponent(taskId) + "/trigger"
        : "/schedule/" + encodeURIComponent(taskId);
      const payload = await fetchJsonOrThrow(
        "/api/conversations/" + encodeURIComponent(cid) + suffix,
        { method: action === "trigger" ? "POST" : "DELETE" }
      );
      if (cid !== state.convId) return;
      onState({ namespace: "schedule", data: payload.data || [], latest_run_at: payload.latest_run_at });
      railStamp(els.wbScheduleStamp, "已更新");
      announce(action === "trigger" ? "已提前触发计划任务" : "已取消计划任务");
    } catch (error) {
      announce(error && error.message ? error.message : "计划任务操作失败");
      buttons.forEach((button) => { if (button.isConnected) button.disabled = false; });
    }
  }

  /* ---------- todo detail 悬浮卡片（hover 临时查看，移开即消失） ---------- */

  /* 共享悬浮卡挂在 body 上（避免被 .agent-progress 的 overflow 裁剪），
     position: fixed + translateX(-100%) 向左展开，不遮挡右侧列表 */
  const todoTip = el("div", "todo-tip");
  todoTip.id = "todoTip";
  document.body.appendChild(todoTip);

  function showTodoTip(li, detail) {
    const rect = li.getBoundingClientRect();
    todoTip.textContent = detail;
    todoTip.classList.remove("show"); // 连续 hover 快速切换时重置过渡状态
    void todoTip.offsetWidth;         // 强制 reflow，保证入场动画从头播放
    // 测量实际尺寸（transform / opacity 不影响 offsetWidth/Height）
    const tw = todoTip.offsetWidth;
    const th = todoTip.offsetHeight;
    // 卡片右缘在条目左缘左侧 10px；clamp 到视口内：
    // 最后一条贴近容器/视口底部时上移，避免悬浮卡超出视口不可见
    const left = Math.max(rect.left - 10, tw + 8); // 卡片左缘至少距视口左缘 8px
    const top = Math.max(
      th / 2 + 8, // 不超出视口顶部
      Math.min(rect.top + rect.height / 2, window.innerHeight - th / 2 - 8) // 不超出视口底部
    );
    todoTip.style.left = left + "px";
    todoTip.style.top = top + "px";
    todoTip.classList.add("show");
  }

  function hideTodoTip() {
    todoTip.classList.remove("show");
  }

  /* 事件委托（列表重渲染不失效）：hover 有 detail 的条目显示悬浮卡片；
     移出条目 / 滚动列表时收起 */
  els.agentProgress.addEventListener("mouseover", (e) => {
    const li = e.target.closest(".todo-item.has-detail");
    if (li) showTodoTip(li, li.dataset.detail);
  });
  els.agentProgress.addEventListener("mouseout", (e) => {
    if (e.target.closest(".todo-item")) hideTodoTip();
  });
  els.agentProgress.addEventListener("scroll", hideTodoTip, { passive: true });

  /* ---------- 右栏工作台：工具 / 上下文 / 待办 / 计划 / 后台 ----------
     固定头（角色 + 当前对话）之下的五个标签。数据按会话代次（rail.seq）隔离：
     切换会话后迟到的响应一律丢弃。计划任务只在进入标签 / 刷新 / 操作响应时读取。 */
  const RAIL_TABS = ["tools", "context", "todo", "schedule", "async"];
  const rail = {
    tab: "tools",
    userPicked: false,       // 用户手动选过标签后，不再自动切到「待办」
    seq: 0,                  // 会话代次
    loading: {},
    tools: null, toolsError: "", toolsPending: new Set(), toolsExpanded: new Set(),
    context: null, contextError: "",
    todo: [], childTurn: null,
    schedule: null, scheduleError: "", scheduleExpanded: new Set(),
    asyncTasks: null, asyncError: "",
  };

  const railTabs = WB.rail.createTabs({
    tablist: els.wbTabs,
    tabs: RAIL_TABS.map((key) => {
      const suffix = key[0].toUpperCase() + key.slice(1);
      return { key, tab: document.getElementById("wbTab" + suffix), panel: document.getElementById("wbPanel" + suffix) };
    }),
    onSelect(key, info) {
      rail.tab = key;
      if (info.user) rail.userPicked = true;
      railEnter(key, !!info.user);
    },
  });

  function convUrl(cid, path) {
    return "/api/conversations/" + encodeURIComponent(cid) + path;
  }

  function railNote(text, cls) {
    const node = el("p", "wb-empty" + (cls ? " " + cls : ""), text);
    node.setAttribute("role", "status");
    return node;
  }

  function railStamp(node, text) {
    if (!node) return;
    node.textContent = text ? text + " " + new Date().toLocaleTimeString() : "进入本标签时读取";
  }

  /* 切换 / 新建 / 清空会话：丢弃上一会话的全部工作台数据。 */
  function railReset() {
    rail.seq += 1;
    rail.loading = {};
    rail.tools = null; rail.toolsError = ""; rail.toolsPending.clear(); rail.toolsExpanded.clear();
    rail.context = null; rail.contextError = "";
    rail.todo = [];
    rail.childTurn = null;
    els.wbTodoBody.replaceChildren();
    rail.schedule = null; rail.scheduleError = ""; rail.scheduleExpanded.clear();
    rail.asyncTasks = null; rail.asyncError = "";
    railStamp(els.wbScheduleStamp, "");
    railStamp(els.wbAsyncStamp, "");
    updateRailBadges();
    // 用户没手动选过标签时，新会话从「工具」开始；有待办会在恢复后自动带到「待办」。
    if (!rail.userPicked && rail.tab !== "tools") railTabs.select("tools");
  }

  /* 渲染当前标签；缺数据的读取型标签补读一次（计划 / 后台在本会话尚未读取时才读）。 */
  function railRender() {
    railEnter(rail.tab, false);
    updateRailBadges();
  }

  function railEnter(key, user) {
    const cid = state.convId;
    if (key === "tools") {
      if (cid && (user || !rail.tools) && !rail.loading.tools) void loadTools();
      renderToolsPanel();
    } else if (key === "context") {
      if (cid && (user || !rail.context) && !rail.loading.context) void loadContext();
      renderContextPanel();
    } else if (key === "todo") {
      renderTodoPanel();
    } else if (key === "schedule") {
      if (cid && (user || rail.schedule === null) && !rail.loading.schedule) void loadSchedule();
      renderSchedulePanel();
    } else if (key === "async") {
      if (cid && (user || rail.asyncTasks === null) && !rail.loading.async) void loadAsync();
      renderAsyncPanel();
    }
  }

  function updateRailBadges() {
    const setBadge = (node, text) => {
      if (!node) return;
      node.hidden = !text;
      node.textContent = text || "";
    };
    const off = rail.tools && Array.isArray(rail.tools.tools) ? rail.tools.tools.filter((t) => !t.enabled).length : 0;
    setBadge(els.wbBadgeTools, off ? off + " 停用" : "");
    const progress = WB.rail.todoProgress(rail.todo);
    setBadge(els.wbBadgeTodo, progress.total ? progress.done + "/" + progress.total : "");
    setBadge(els.wbBadgeSchedule, rail.schedule && rail.schedule.length ? String(rail.schedule.length) : "");
  }

  /* 通用读取：会话代次或会话变化后丢弃结果；返回 undefined 表示已过期。 */
  async function railLoad(key, path, apply, stampNode) {
    const cid = state.convId;
    const seq = rail.seq;
    if (!cid || authBlocked()) return;
    rail.loading[key] = true;
    renderRailPanel(key);
    try {
      const data = await fetchJsonOrThrow(convUrl(cid, path));
      if (cid !== state.convId || seq !== rail.seq) return;
      apply(data, null);
      if (stampNode) railStamp(stampNode, "读取于");
    } catch (error) {
      if (cid !== state.convId || seq !== rail.seq) return;
      apply(null, error);
    } finally {
      if (seq === rail.seq) {
        rail.loading[key] = false;
        renderRailPanel(key);
        updateRailBadges();
      }
    }
  }

  function renderRailPanel(key) {
    if (key === "tools") renderToolsPanel();
    else if (key === "context") renderContextPanel();
    else if (key === "schedule") renderSchedulePanel();
    else if (key === "async") renderAsyncPanel();
    else if (key === "todo") renderTodoPanel();
  }

  /* ---- 工具 ---- */
  function loadTools() {
    return railLoad("tools", "/tools", (data, error) => {
      if (error) rail.toolsError = error.message;
      else { rail.tools = data; rail.toolsError = ""; }
    });
  }

  function renderToolsPanel() {
    const box = els.agentTools;
    if (!state.convId) {
      box.replaceChildren(railNote("进入会话后，这里列出本会话可用的工具，并可逐个停用。"));
      return;
    }
    if (!rail.tools) {
      box.replaceChildren(rail.toolsError
        ? railNote("读取工具失败：" + rail.toolsError, "is-error")
        : railNote("正在读取工具…", "is-loading"));
      return;
    }
    const names = (rail.tools.tools || []).map((t) => t.name);
    WB.rail.renderTools(box, rail.tools, {
      el,
      readOnly: state.readOnly,
      // 开关请求串行：有请求在途时全部开关暂不可点，避免并发写覆盖。
      pending: rail.toolsPending.size ? new Set(names) : rail.toolsPending,
      expanded: rail.toolsExpanded,
      emptyText: state.readOnly ? "该角色已退役，没有可开关的工具" : "这个会话没有可开关的工具",
      onToggle: toggleTool,
    });
    if (rail.toolsError) box.insertBefore(railNote(rail.toolsError, "is-error"), box.firstChild);
  }

  function renderToolsPanelLocks() {
    if (rail.tab === "tools" && rail.tools) renderToolsPanel();
  }

  async function toggleTool(name, enable) {
    const cid = state.convId;
    const seq = rail.seq;
    if (!cid || !rail.tools || state.readOnly || rail.toolsPending.size) return;
    const disabled = new Set((rail.tools.tools || []).filter((t) => !t.enabled).map((t) => t.name));
    if (enable) disabled.delete(name);
    else disabled.add(name);
    rail.toolsPending.add(name);
    rail.toolsError = "";
    renderToolsPanel();
    try {
      const data = await fetchJsonOrThrow(convUrl(cid, "/tools"), {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ disabled: Array.from(disabled).sort() }),
      });
      if (cid !== state.convId || seq !== rail.seq) return;
      rail.tools = data;
      announce((enable ? "已启用 " : "已停用 ") + toolDisplayName(name) + "（只影响之后的调用）");
    } catch (error) {
      if (cid !== state.convId || seq !== rail.seq) return;
      rail.toolsError = "修改工具开关失败：" + error.message;
      announce(rail.toolsError);
    } finally {
      rail.toolsPending.delete(name);
      if (seq === rail.seq) {
        renderToolsPanel();
        updateRailBadges();
      }
    }
  }

  /* ---- 上下文字节 ---- */
  function loadContext() {
    return railLoad("context", "/context", (data, error) => {
      if (error) rail.contextError = error.message;
      else { rail.context = data; rail.contextError = ""; }
    });
  }

  function renderContextPanel() {
    const box = els.wbContextBody;
    if (!state.convId) {
      box.replaceChildren(railNote("进入会话后，这里按类别显示发给模型的内容体积。"));
      return;
    }
    if (!rail.context) {
      box.replaceChildren(rail.contextError
        ? railNote("读取失败：" + rail.contextError, "is-error")
        : railNote("正在读取…", "is-loading"));
      return;
    }
    WB.rail.renderContext(box, rail.context, { el, formatBytes: WB.usage.formatBytes });
  }

  /* NDJSON context_usage 段：与 GET /context 同一份快照，实时刷新。 */
  function onContextUsage(snapshot) {
    if (!snapshot || typeof snapshot !== "object") return;
    rail.context = snapshot;
    rail.contextError = "";
    if (rail.tab === "context") renderContextPanel();
  }

  /* ---- 待办：主任务与每个子代理单独计数 ---- */
  function setChildTurn(turn) {
    for (const sa of Object.values(rail.childTurn?.subagents || {})) sa.row = null;
    rail.childTurn = turn || null;
    els.wbTodoBody.replaceChildren();
    renderTodoPanel();
    for (const sa of Object.values(turn?.subagents || {})) addChildRow(sa);
  }

  function addChildRow(sa) {
    const box = els.wbTodoBody;
    let heading = box.querySelector(".wb-children-title");
    if (!heading) {
      box.querySelector(".wb-empty")?.remove();
      heading = el("div", "wb-children-title");
      box.appendChild(heading);
    }
    const card = el("section", "wb-subagent");
    const head = el("div", "wb-child-head");
    const jump = el("button", "wb-child-jump");
    jump.type = "button";
    jump.addEventListener("click", () => {
      if (!sa.card.isConnected) return;
      if (document.getElementById("mAgentBtn")?.getAttribute("aria-expanded") === "true") {
        document.getElementById("mAgentClose")?.click();
      }
      if (state.followBottom) setFollowBottom(false);
      if (sa.group?.focused && sa.group.focused !== sa) setChildFocus(sa.group.focused, false);
      sa.card.classList.add("is-inspecting");
      sa.userExpanded = true;
      setChildExpanded(sa, true);
      const target = sa.waiting && !sa.done ? sa.subTurn.pendingQ?.focusTarget : sa.toggle;
      target?.focus({ preventScroll: true });
      (sa.waiting && !sa.done ? sa.subTurn.pendingQ.card : sa.card).scrollIntoView({ block: "start" });
    });
    const toggle = el("button", "wb-child-toggle");
    toggle.type = "button";
    const status = el("span", "wb-child-state");
    const meta = el("div", "wb-child-meta");
    const body = el("div", "wb-child-body");
    head.append(jump, status, toggle);
    card.append(head, meta, body);
    box.appendChild(card);
    sa.row = { card, jump, status, toggle, meta, body, heading };
    toggle.addEventListener("click", () => {
      sa.row.open = body.hidden;
      updateChildRow(sa);
    });
    updateChildRow(sa);
    if (!sa.done && !rail.userPicked && rail.tab !== "todo") railTabs.select("todo");
  }

  function updateChildRow(sa) {
    const row = sa.row;
    const { card, jump, status, toggle, meta, body, heading } = row;
    const name = sa.title.textContent;
    jump.textContent = name;
    jump.title = "定位到对话 · " + name;
    card.classList.toggle("is-error", !!sa.aborted);
    card.classList.toggle("is-waiting", !!sa.waiting && !sa.done);
    const progress = WB.rail.todoProgress(sa.todos);
    const open = row.open ?? (!sa.done || !!sa.aborted);
    const count = progress.total ? `${progress.done}/${progress.total}` : "";
    status.textContent = sa.done ? (sa.aborted ? "未完成" : "✓ 已完成") : sa.waiting ? "等待操作" : "";
    toggle.hidden = !progress.total;
    toggle.setAttribute("aria-label", `${open ? "收起" : "展开"}${name}的待办 ${count}`);
    toggle.setAttribute("aria-expanded", String(!!open));
    toggle.textContent = open ? "▾" : `${count} ▸`;
    meta.hidden = sa.done && !open;
    meta.textContent = [sa.model && modelDisplayName(sa.model), !sa.done && !sa.waiting && sa.activity.textContent].filter(Boolean).join(" · ");
    body.hidden = !open || !progress.total;
    if (row.snapshot !== sa.todos) {
      row.snapshot = sa.todos;
      body.replaceChildren();
      appendTodoList(body, sa.todos);
    }
    const children = Object.values(rail.childTurn.subagents);
    const running = children.filter(child => !child.done).length;
    heading.textContent = `子代理 · ${children.length}` + (running ? `　${running} 个进行中` : "");
  }

  function renderTodoPanel() {
    const box = els.wbTodoBody;
    box.querySelectorAll(":scope > .wb-todo-head, :scope > .wb-todo-list, :scope > .wb-empty").forEach(node => node.remove());
    hideTodoTip();
    if (!state.convId) {
      box.appendChild(railNote("进入会话后，Agent 规划的待办会实时显示在这里。"));
      return;
    }
    if (rail.todo.length) {
      const fragment = document.createDocumentFragment();
      appendTodoList(fragment, rail.todo);
      box.prepend(fragment);
    } else if (!box.querySelector(".wb-subagent")) {
      box.appendChild(railNote("还没有待办。Agent 规划多步任务时会在这里实时更新。"));
    }
  }

  function appendTodoList(box, data) {
    const items = WB.rail.todoItems(data);
    if (items.length) {
      const progress = WB.rail.todoProgress(data);
      const head = el("div", "wb-todo-head");
      const bar = el("span", "wb-todo-bar");
      bar.setAttribute("role", "progressbar");
      bar.setAttribute("aria-label", "待办进度");
      bar.setAttribute("aria-valuemin", "0");
      bar.setAttribute("aria-valuemax", String(progress.total));
      bar.setAttribute("aria-valuenow", String(progress.done));
      const order = ["completed", "in_progress", "pending", "cancelled"];
      const statuses = items.map(it => it.status || "pending");
      statuses.sort((a, b) => order.indexOf(a) - order.indexOf(b)).forEach((status) => {
        const segment = el("span", "wb-todo-segment");
        segment.dataset.status = status;
        bar.appendChild(segment);
      });
      const label = progress.done === progress.total ? "已完结" : "待办进度";
      head.append(el("span", "wb-todo-label", label), bar, el("span", "wb-todo-count", progress.done + "/" + progress.total));
      box.appendChild(head);
      const list = el("ul", "todo-list wb-todo-list");
      items.forEach((it, index) => list.appendChild(buildTodoItem(it, index)));
      box.appendChild(list);
    }
  }

  /* ---- 计划任务 ---- */
  function loadSchedule() {
    return railLoad("schedule", "/state?namespace=schedule", (data, error) => {
      if (error) {
        rail.scheduleError = error.message;
        return;
      }
      rail.scheduleError = "";
      onState({ namespace: "schedule", data: data.data || [], latest_run_at: data.latest_run_at });
    }, els.wbScheduleStamp);
  }

  function renderSchedulePanel() {
    const box = els.wbScheduleBody;
    if (!state.convId) {
      box.replaceChildren(railNote("进入会话后，可在这里查看该会话的计划任务。"));
      return;
    }
    if (rail.schedule === null) {
      box.replaceChildren(rail.scheduleError
        ? railNote("读取失败：" + rail.scheduleError, "is-error")
        : railNote(rail.loading.schedule ? "正在读取…" : "点「刷新」读取计划任务", rail.loading.schedule ? "is-loading" : ""));
      return;
    }
    WB.rail.renderSchedule(box, rail.schedule, {
      el,
      readOnly: state.readOnly,
      expanded: rail.scheduleExpanded,
      onAction: performScheduleAction,
    });
    if (rail.scheduleError) box.insertBefore(railNote("刷新失败：" + rail.scheduleError, "is-error"), box.firstChild);
  }

  /* ---- 后台异步命令 ---- */
  function loadAsync() {
    return railLoad("async", "/async-tasks", (data, error) => {
      if (error) rail.asyncError = error.message;
      else { rail.asyncTasks = Array.isArray(data.tasks) ? data.tasks : []; rail.asyncError = ""; }
    }, els.wbAsyncStamp);
  }

  function renderAsyncPanel() {
    const box = els.wbAsyncBody;
    if (!state.convId) {
      box.replaceChildren(railNote("进入会话后，可在这里查看 Agent 启动的后台命令。"));
      return;
    }
    if (rail.asyncTasks === null) {
      box.replaceChildren(rail.asyncError
        ? railNote("读取失败：" + rail.asyncError, "is-error")
        : railNote("正在读取…", "is-loading"));
      return;
    }
    WB.rail.renderAsync(box, rail.asyncTasks, { el });
    if (rail.asyncError) box.insertBefore(railNote("刷新失败：" + rail.asyncError, "is-error"), box.firstChild);
  }

  function maybeSyncScheduledMessages(data, latestRunAt) {
    if (authBlocked()) return; // 认证阻断不进入写入或恢复路径。
    const rowLatest = (data || []).reduce((max, row) => {
      const value = row && row.value || {};
      return Math.max(max, Number(value.last_run_at) || 0);
    }, 0);
    // 一次性任务结束后会立刻从 data 中移除，因此优先使用服务端独立返回的
    // 会话级水位；旧 state 流未携带该字段时仍兼容任务行的 last_run_at。
    const latest = Math.max(Number(latestRunAt) || 0, rowLatest);
    if (!latest || latest <= state.scheduleLatestRunAt) return;
    state.scheduleLatestRunAt = latest;
    // 当前前台轮次由自己的 NDJSON 流维护；空闲时才把计划任务已持久化的新消息回放到页面。
    if (state.busy || !state.convId) return;
    const cid = state.convId;
    const epoch = state.epoch;
    syncMessages(cid, epoch).then((synced) => {
      // 增量同步：服务端未变化时 DOM 已与可信窗口一致，不必重放
      if (!synced || synced.unchanged || cid !== state.convId || epoch !== state.epoch || state.busy) return;
      replayHistory(state.messages);
      followBottom();
      refreshConvs();
    }).catch(() => {});
  }

  /* state 流段 / 状态恢复分发：todo、schedule 进入对应标签。
     用户还没手动选过标签时，有待办就把视图带到「待办」（与旧版状态卡常驻可见一致）。 */
  function onState(seg) {
    if (!seg || !seg.namespace) return;
    const data = Array.isArray(seg.data) ? seg.data : [];
    if (seg.namespace === "todo") {
      rail.todo = data;
      updateRailBadges();
      if (data.length && !rail.userPicked && rail.tab !== "todo") railTabs.select("todo");
      else if (rail.tab === "todo") renderTodoPanel();
    } else if (seg.namespace === "schedule") {
      maybeSyncScheduledMessages(data, seg.latest_run_at);
      rail.schedule = data;
      updateRailBadges();
      if (rail.tab === "schedule") renderSchedulePanel();
    }
  }

  /* 打开会话 / 新建对话时恢复待办状态（计划任务不在这里读，见 loadSchedule）。 */
  async function refreshProgress(convId) {
    if (authBlocked()) return; // 认证阻断不进入写入或恢复路径。
    const epoch = state.epoch;
    if (!convId) {
      railRender();
      return;
    }
    try {
      const data = await fetchJsonOrThrow(convUrl(convId, "/state?namespace=todo"));
      if (convId !== state.convId || epoch !== state.epoch) return;
      onState({ namespace: "todo", data: data.data || [] });
    } catch (_) { /* 状态恢复失败时静默 */ }
  }

  /* 轮次收尾：缺失结果只标记未知/失败，不能伪装为「已执行」。
     实时 turn 的状态更新排入同一视觉队列，避免结果文字抢在胶囊入场前出现。 */
  function settleChips(p, turn) {
    Object.values(p.chips).forEach((chip) => {
      if (chip.dataset.resolved !== "true") {
        chip.dataset.resolved = "true";
        queueVisual(turn, () => appendToolResult(chip, "未收到执行结果", false, undefined, "fallback"));
      }
    });
  }

  /* Web 挂起式提问（simple_question 等）：闭合当前轮并按 question 段渲染
     问答题、单选题或多选题。选择题始终提供“自定义回答”入口。 */
  function onQuestion(turn, seg) {
    const root = turn.parentTurn || turn;
    if (root.questions && root.questions[seg.id]) {
      reopenQuestion(root.questions[seg.id]);
      return;
    }
    finalizePhase(turn, true); // 问题卡片独立于轮次排版，先闭合当前轮

    const options = Array.isArray(seg.options)
      ? [...new Set(seg.options.filter((item) => typeof item === "string").map((item) => item.trim()).filter(Boolean))]
      : [];
    const isRetry = seg.tool === "__model_retry__";
    const retryActions = isRetry && Array.isArray(seg.retry_actions)
      ? seg.retry_actions.filter((action) => action && ["retry", "retry_without_reasoning", "stop"].includes(action.value) && typeof action.label === "string")
      : [];
    const isChoice = !isRetry && options.length >= 2;
    const multiple = isChoice && seg.multiple === true;

    const card = el("div", "question-card" + (isChoice ? " question-choice-card" : ""));
    card.dataset.qid = seg.id || "";

    const title = isRetry ? "· 模型请求暂停" : (isChoice ? (multiple ? "· 多选题" : "· 单选题") : "· 问答题");
    const header = el("div", "question-header", title);
    const text = el("div", "question-text content");
    renderContent(text, seg.question || "");

    const pending = {
      id: seg.id || "",
      card,
      input: null,
      btn: null,
      controls: [],
      focusTarget: null,
      resolved: false,
      resolve: null,
    };
    card.append(header, text);

    let readAnswer;
    if (isRetry) {
      card.appendChild(el("div", "question-text", "暂停无超时；重试可能再次计费。停止会停止整个根回合。不回放历史推理状态仅跳过旧内部状态，不删除历史，也不关闭新的思考。"));
      const row = el("div", "question-row question-choice-actions");
      pending.retryButtons = [];
      const profile = seg.code === "oauth_reauth_required" && seg.reauth_profile;
      if (profile && $("#auth-mode-badge")?.dataset.mode === "local" && retryActions.some(a => a.value === "retry")) {
        row.style.flexWrap = "wrap";
        const status = el("div", "question-text", `ChatGPT 账号：${profile}`);
        status.setAttribute("role", "status");
        card.appendChild(status);
        const login = el("button", "question-btn", "重新登录并继续");
        login.type = "button";
        pending.controls.push(login);
        pending.focusTarget = login;
        row.appendChild(login);
        login.addEventListener("click", async () => {
          const generation = pending.generation;
          const active = () => ownsTurn(turn) && !root.terminal && !root.controller?.signal.aborted
            && root.pendingQ === pending && pending.enabled && !pending.resolved && pending.generation === generation;
          if (!active() || login.disabled || state.run.cancelling) return;
          const buttons = [login, ...pending.retryButtons.filter(a => a.value !== "stop").map(a => a.btn)];
          buttons.forEach(btn => { btn.disabled = true; });
          status.textContent = `请在系统浏览器中重新授权 ${profile}，5 分钟内有效。`;
          try {
            await requestPlanAction({ action: "login", profile });
            if (!active()) return;
            status.textContent = `${profile} 已登录。`;
            if (!state.run.cancelling) submit("retry");
          } catch (error) {
            if (active()) status.textContent = `${profile}：${error.message}`;
          } finally {
            if (active()) {
              buttons.forEach(btn => { btn.disabled = false; });
              login.focus();
            }
          }
        });
      }
      retryActions.forEach((action) => {
        const label = profile && action.value === "retry" ? "已登录，继续重试" : action.label;
        const btn = el("button", "question-btn", label);
        btn.type = "button";
        row.appendChild(btn);
        pending.controls.push(btn);
        pending.retryButtons.push({ btn, value: action.value });
        if (!pending.focusTarget) pending.focusTarget = btn;
      });
      if (!retryActions.length) row.appendChild(el("span", null, "未收到可用操作，请恢复运行状态。"));
      card.appendChild(row);
    } else if (!isChoice) {
      const row = el("div", "question-row");
      const input = el("input", "question-input");
      input.type = "text";
      input.placeholder = "输入你的回答…";
      input.autocomplete = "off";
      const btn = el("button", "question-btn", "回答");
      btn.type = "button";
      row.append(input, btn);
      card.appendChild(row);
      pending.input = input;
      pending.btn = btn;
      pending.controls.push(input, btn);
      pending.focusTarget = input;
      readAnswer = () => input.value.trim();
      input.addEventListener("keydown", (e) => {
        if (e.key === "Enter" && !e.isComposing) {
          e.preventDefault();
          submit();
        }
      });
    } else {
      const fieldset = el("fieldset", "question-options");
      fieldset.appendChild(el("legend", "sr-only", multiple ? "可多选的答案" : "请选择一个答案"));
      const groupName = "question-" + (seg.id || Math.random().toString(36).slice(2));
      const choices = [];

      options.forEach((option, index) => {
        const label = el("label", "question-option");
        const choice = el("input", "question-option-control");
        choice.type = multiple ? "checkbox" : "radio";
        choice.name = groupName;
        choice.value = option;
        const copy = el("span", "question-option-text", option);
        label.append(choice, copy);
        fieldset.appendChild(label);
        choices.push(choice);
        pending.controls.push(choice);
        if (index === 0) pending.focusTarget = choice;
      });

      const customRow = el("div", "question-option question-custom-option");
      const customToggle = el("label", "question-custom-toggle");
      const customChoice = el("input", "question-option-control");
      customChoice.type = multiple ? "checkbox" : "radio";
      customChoice.name = groupName;
      customChoice.dataset.custom = "true";
      const customCopy = el("span", "question-option-text", "自定义回答");
      const customInput = el("input", "question-input question-custom-input");
      customInput.type = "text";
      customInput.placeholder = "输入自定义回答…";
      customInput.autocomplete = "off";
      customToggle.append(customChoice, customCopy);
      customRow.append(customToggle, customInput);
      fieldset.appendChild(customRow);
      card.appendChild(fieldset);
      pending.controls.push(customChoice, customInput);

      // 输入自定义内容时自动选中“自定义回答”；点击其选项也把焦点交给文本框。
      customInput.addEventListener("input", () => {
        if (customInput.value) customChoice.checked = true;
      });
      customChoice.addEventListener("change", () => {
        if (customChoice.checked) customInput.focus();
      });
      customInput.addEventListener("keydown", (e) => {
        if (e.key === "Enter" && !e.isComposing) {
          e.preventDefault();
          submit();
        }
      });

      const actions = el("div", "question-row question-choice-actions");
      const btn = el("button", "question-btn", "提交回答");
      btn.type = "button";
      actions.appendChild(btn);
      card.appendChild(actions);
      pending.btn = btn;
      pending.controls.push(btn);

      readAnswer = () => {
        const selected = choices.filter((choice) => choice.checked).map((choice) => choice.value);
        if (customChoice.checked) {
          const custom = customInput.value.trim();
          if (!custom) {
            customInput.setAttribute("aria-invalid", "true");
            customInput.focus();
            return "";
          }
          customInput.removeAttribute("aria-invalid");
          selected.push(custom);
        }
        if (!selected.length) {
          (pending.focusTarget || customInput).focus();
          return "";
        }
        return selected.join("；");
      };
    }

    const submit = (directValue) => {
      if (pending.resolved || !pending.enabled || !ownsTurn(turn)) return;
      const value = typeof directValue === "string" ? directValue : readAnswer();
      if (!value) {
        if (pending.input) pending.input.focus();
        return;
      }
      pending.resolved = true;
      if (pending.resolve) pending.resolve(value);
    };
    if (pending.btn) pending.btn.addEventListener("click", submit);
    (pending.retryButtons || []).forEach(({ btn, value }) => {
      btn.addEventListener("click", () => submit(value));
    });

    queueVisual(turn, () => {
      turn.inner.appendChild(card);
      if (pending.enabled && pending.focusTarget) pending.focusTarget.focus();
      followBottom();
    });
    registerQuestion(turn, pending);
    if (!root.replaying) announce("模型在等待你的回答");
  }

  /* 确认类工具（confirm_interactive=True，如 shell_exec / shell_kill / delete_file 等）：
     闭合当前轮，渲染专用「允许 / 拒绝」确认卡片。点击按钮即提交对应 answer
     （'允许' / '拒绝'），由后端工具的 resume_execute 判断放行或拒绝。
     与 question 卡片不同：没有自由输入框，只能二选一，用于所有需要人工
     允许/拒绝的场景（删除、命令执行、破坏性操作等），便于多种工具复用。
     question 走 renderContent（marked + DOMPurify）支持 Markdown；
     若后端携带 cmd（原始命令），额外以代码框展示，方便用户核对；
     若后端携带 danger（命中危险黑名单），额外渲染红色危险提示横幅。 */
  function onConfirm(turn, seg) {
    const root = turn.parentTurn || turn;
    if (root.questions && root.questions[seg.id]) {
      reopenQuestion(root.questions[seg.id]);
      return;
    }
    finalizePhase(turn, true); // 确认卡片独立于轮次排版，先闭合当前轮

    const card = el("div", "question-card confirm-card");
    card.dataset.qid = seg.id || "";

    // 卡片左上角：http_request 类工具透传 method（如 POST / GET），渲染为徽章；
    // 其他工具无 method 时仅显示「确认」标题。统一为普通卡片，不渲染高危横幅。
    const header = el("div", "question-header");
    const method = (seg.method || "").trim();
    if (method) header.append(el("span", "confirm-method-badge", method));
    header.append(el("span", "question-header-text", "确认"));

    // 第一块：LLM 提供的描述（question，支持 Markdown）
    const text = el("div", "question-text content");
    renderContent(text, seg.question || "");

    const pending = { id: seg.id || "", card, input: null, btn: null, resolved: false, resolve: null, buttons: [] };

    // 第二块：请求地址代码框（http_request 透传 url）
    let urlBlock = null;
    if (seg.url) {
      urlBlock = el("div", "confirm-cmd");
      const label = el("div", "confirm-cmd-label", "请求地址");
      const pre = el("pre", "confirm-cmd-box");
      pre.textContent = seg.url;
      urlBlock.append(label, pre);
    }

    // 第三块：请求体代码框（http_request 透传 body 展示文本；无 body 不渲染）
    let bodyBlock = null;
    if (seg.body) {
      bodyBlock = el("div", "confirm-cmd");
      const label = el("div", "confirm-cmd-label", "请求体");
      const pre = el("pre", "confirm-cmd-box confirm-body-box");
      pre.textContent = seg.body;
      bodyBlock.append(label, pre);
    }

    // 原始命令代码框：其他确认类工具（shell_exec / delete_file 等）透传 cmd 时展示
    let cmdBlock = null;
    if (seg.cmd) {
      cmdBlock = el("div", "confirm-cmd");
      const label = el("div", "confirm-cmd-label", seg.cmd_label || "原始命令");
      const pre = el("pre", "confirm-cmd-box");
      pre.textContent = seg.cmd;
      cmdBlock.append(label, pre);
    }

    /* 非人工授权（seg.auto）：后端已按全局权限策略给出结论并就地执行工具，
       本卡片只做审计留痕——按钮禁用、标出决策来源与理由，不再等待用户。
       mode: 'allow_all'（完全放行，红色警示）| 'auto'（审批模型裁决）。 */
    const auto = seg.auto || null;

    const row = el("div", "question-row confirm-actions");
    const mk = (label, cls) => {
      const b = el("button", "confirm-btn " + cls, label);
      b.type = "button";
      if (auto) {
        b.disabled = true;
        b.classList.toggle("is-chosen", (auto.decision === "allow") === (cls === "allow"));
      } else {
        b.addEventListener("click", () => {
          if (pending.resolved || !pending.enabled || !ownsTurn(turn)) return;
          pending.resolved = true;
          pending.buttons.forEach((x) => (x.disabled = true));
          if (pending.resolve) pending.resolve(label);
        });
      }
      pending.buttons.push(b);
      row.appendChild(b);
    };
    mk("允许", "allow");
    mk("拒绝", "deny");

    // 决策横幅：置于卡片头部之后，先说明「谁批的、为什么」，再展示命令详情
    let autoBanner = null;
    if (auto) {
      const allowed = auto.decision === "allow";
      card.classList.add("confirm-auto");
      card.classList.add(allowed ? "confirm-auto-allow" : "confirm-auto-deny");
      if (auto.mode === "allow_all") card.classList.add("confirm-auto-danger");
      autoBanner = el("div", "confirm-auto-banner");
      const badge = el(
        "span",
        "confirm-auto-badge",
        auto.mode === "allow_all"
          ? "⚠ 完全放行 · 已自动允许"
          : (allowed ? "🛡 审批模型已批准" : "🛡 审批模型已拒绝"),
      );
      autoBanner.appendChild(badge);
      const detail = auto.mode === "allow_all"
        ? (auto.reason || "当前权限模式为「完全放行」，未经人工确认")
        : `${auto.model ? auto.model + "：" : ""}${auto.reason || "（未给出理由）"}`;
      autoBanner.appendChild(el("span", "confirm-auto-reason", detail));
    }

    /* 审批模型建议拒绝（seg.review）：不直接拒绝，交由用户决定——保留允许 / 拒绝按钮，
       并展示审批模型的理由供参考。 */
    let reviewBanner = null;
    if (!auto && seg.review && seg.review.decision === "deny") {
      reviewBanner = el("div", "confirm-review-banner");
      reviewBanner.appendChild(el("span", "confirm-review-badge", "🛡 审批模型建议拒绝 · 请你决定"));
      reviewBanner.appendChild(el(
        "span",
        "confirm-auto-reason",
        `${seg.review.model ? seg.review.model + "：" : ""}${seg.review.reason || "（未给出理由）"}`,
      ));
    }

    card.append(header);
    if (autoBanner) card.append(autoBanner);
    if (reviewBanner) card.append(reviewBanner);
    card.append(text);
    if (urlBlock) card.append(urlBlock);
    if (bodyBlock) card.append(bodyBlock);
    if (cmdBlock) card.append(cmdBlock);
    card.append(row);

    queueVisual(turn, () => {
      turn.inner.appendChild(card);
      if (!auto && pending.enabled) {
        const first = card.querySelector("button:not([disabled])");
        if (first) first.focus();
        followBottom();
      } else {
        // 自动批准不会挂起，决策卡后会立即继续追加工具结果；是否跟随交给「保持底部」开关。
        followBottom();
      }
    });
    if (auto) {
      // 自动授权不挂起：本轮流会继续输出工具结果与后续内容
      announce(auto.decision === "allow" ? "已自动允许工具授权" : "授权已被审批模型拒绝");
      return;
    }
    registerQuestion(turn, pending);
    if (!root.replaying) announce("模型在等待你的确认");
  }

  /* ---- 每轮输出的耗时小字：总时长 · 首字延迟 · TPS ----
     数据来自引擎 timing 段（实时）或 assistant 消息的 timing 字段（历史回放）。
     TPS = 输出 tokens ÷ 首字之后的生成耗时；输出 tokens 含思考 tokens。 */
  function fmtDuration(ms) {
    const n = Number(ms);
    if (!Number.isFinite(n) || n < 0) return "—";
    if (n < 1000) return Math.round(n) + " ms";
    const s = n / 1000;
    return (s >= 100 ? s.toFixed(0) : s >= 10 ? s.toFixed(1) : s.toFixed(2)) + " s";
  }

  function buildTimingEl(t) {
    if (!t || !Number.isFinite(Number(t.total_ms))) return null;
    const box = el("div", "round-timing");
    const add = (label, value, title) => {
      const item = el("span");
      item.appendChild(document.createTextNode(label + " "));
      item.appendChild(el("b", null, value));
      if (title) item.title = title;
      box.appendChild(item);
    };
    add("总时长", fmtDuration(t.total_ms), "从发出请求到流结束");
    add("首字延迟", t.ttft_ms == null ? "—" : fmtDuration(t.ttft_ms), "从发出请求到收到第一个输出");
    const tps = Number(t.tps);
    add("TPS", Number.isFinite(tps) && tps > 0 ? tps.toFixed(1) + " tok/s" : "—",
      t.completion_tokens ? `输出 ${t.completion_tokens} tokens（含思考）÷ 首字后的生成耗时` : "上游未返回输出 token 数");
    if (Number(t.attempts) > 1) add("尝试", t.attempts + " 次", "含自动重试；耗时仅统计最后一次成功请求");
    box.setAttribute("role", "note");
    return box;
  }

  function onTiming(turn, seg) {
    if (turn.parentTurn) return; // 子代理不展示
    const node = buildTimingEl(seg);
    if (!node) return;
    queueVisual(turn, () => {
      turn.inner.appendChild(node);
      followBottom();
    });
  }

  function onFinish(turn, reason) {
    finalizePhase(turn, true);
    turn.finishReason = reason || "";
    // endTurn 统一在流读取结束后执行，确保待显示队列完整播放；tool_calls 后续轮次照常入队。
  }

  function endTurn(turn) {
    if (turn.ended) return;
    turn.detailView?.stop();
    clearRunRetryWaits(turn);
    turn.ended = true;
    if (!turn.parentTurn) settleSubagents(turn);
    finalizePhase(turn, false); // 收尾未闭合的轮次（如流被中断）
    // 最后一个正常结束的轮次也补上 fallback（它后面不再有新轮次触发 settle）
    if (turn.lastPhase && turn.lastPhase.normal) settleChips(turn.lastPhase, turn);
    // 什么都没有产出（例如立刻出错）时移除空消息；实时渲染需排到挂载任务之后判断。
    queueVisual(turn, () => {
      if (!turn.inner.childElementCount) turn.wrap.remove();
    });
  }

  /* ---- Markdown 渲染（marked + DOMPurify，CDN 提供；不可用时回退轻量渲染） ---- */

  // 行内：`code` **加粗** *斜体*（按首个匹配切分，避免嵌套混乱）
  function appendInlineLegacy(container, text) {
    const patterns = [
      { re: /^`([^`]+)`/, tag: "code" },
      { re: /^\*\*([^*]+)\*\*/, tag: "strong" },
      { re: /^\*([^*]+)\*/, tag: "em" },
    ];
    let rest = text;
    while (rest.length) {
      let matched = false;
      for (const p of patterns) {
        const m = p.re.exec(rest);
        if (m) {
          if (m.index > 0) container.appendChild(document.createTextNode(rest.slice(0, m.index)));
          const node = document.createElement(p.tag);
          node.textContent = m[1];
          container.appendChild(node);
          rest = rest.slice(m.index + m[0].length);
          matched = true;
          break;
        }
      }
      if (!matched) {
        const next = rest.search(/`|\*/);
        if (next < 0) {
          container.appendChild(document.createTextNode(rest));
          rest = "";
        } else {
          container.appendChild(document.createTextNode(rest.slice(0, next)));
          rest = rest.slice(next);
        }
      }
    }
  }

  // 块级：段落 / 列表 / 标题 / 围栏代码块（marked 不可用时的回退）
  function renderContentLegacy(wrap, text) {
    const lines = text.split("\n");
    let inCode = false;
    let codeBuf = [];
    let list = null;
    const flushList = () => {
      if (list) {
        wrap.appendChild(list);
        list = null;
      }
    };

    for (const raw of lines) {
      if (raw.trim().startsWith("```")) {
        flushList();
        if (inCode) {
          const pre = el("pre", "code-block");
          pre.textContent = codeBuf.join("\n");
          wrap.appendChild(pre);
          codeBuf = [];
          inCode = false;
        } else {
          inCode = true;
        }
        continue;
      }
      if (inCode) {
        codeBuf.push(raw);
        continue;
      }

      const listMatch = /^\s*(?:[-*+]|\d+[.、])\s+(.*)$/.exec(raw);
      if (listMatch) {
        if (!list) list = el("ul", "list");
        const li = el("li");
        appendInlineLegacy(li, listMatch[1]);
        list.appendChild(li);
        continue;
      }
      flushList();

      const trimmed = raw.trim();
      if (!trimmed) continue;

      const head = /^(#{1,3})\s+(.*)$/.exec(trimmed);
      if (head) {
        const hd = el("h" + head[1].length, "hd");
        appendInlineLegacy(hd, head[2]);
        wrap.appendChild(hd);
        continue;
      }
      const p = el("p");
      appendInlineLegacy(p, raw);
      wrap.appendChild(p);
    }
    flushList();
    if (inCode && codeBuf.length) {
      const pre = el("pre", "code-block");
      pre.textContent = codeBuf.join("\n");
      wrap.appendChild(pre);
    }
  }

  /* marked 对条目间带空行的列表会输出多个独立 <ul>（每个条目一个容器），
     列表外边距叠加后条目间距被放大。合并同一父级下相邻的同类型列表，
     让条目间距统一由 li 控制（与共享一个 <ul> 的嵌套条目一致） */
  function mergeAdjacentLists(root) {
    const lists = Array.from(root.querySelectorAll("ul, ol"));
    for (const list of lists) {
      const prev = list.previousElementSibling;
      if (prev && prev.tagName === list.tagName && prev.parentNode === list.parentNode) {
        while (list.firstChild) prev.appendChild(list.firstChild);
        list.remove();
      }
    }
  }

  /* .content 是 pre-wrap（流式裸文本需要实时换行），marked 的 HTML 在块级
     元素之间会带换行文本节点（</li>\n<li> 等）——pre-wrap 把它们渲染成
     幽灵行盒，顶层列表条目间距被凭空放大。这里移除“纯空白”文本节点，
     但仅限块级边界（父元素为块级、前后兄弟为块级或缺失），避免破坏行内
     元素之间的语义空格；并跳过 pre/code 内部（代码换行必须保留）。 */
  const BLOCK_TAGS = /^(?:P|DIV|UL|OL|LI|H[1-6]|BLOCKQUOTE|PRE|TABLE|THEAD|TBODY|TFOOT|TR|TD|TH|HR|SECTION|ARTICLE|FIGURE|FIGCAPTION|DL|DT|DD|FORM|FIELDSET|HEADER|FOOTER|MAIN|NAV|ASIDE)$/;
  function stripWhitespaceNodes(root) {
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    const nodes = [];
    while (walker.nextNode()) nodes.push(walker.currentNode);
    for (const node of nodes) {
      if (node.data.trim() !== "") continue;
      const parent = node.parentNode;
      if (!parent || parent.closest("pre, code, script, style, textarea")) continue;
      if (!BLOCK_TAGS.test(parent.tagName)) continue;
      const prev = node.previousElementSibling;
      const next = node.nextElementSibling;
      const prevOk = !prev || BLOCK_TAGS.test(prev.tagName);
      const nextOk = !next || BLOCK_TAGS.test(next.tagName);
      if (prevOk && nextOk) parent.removeChild(node);
    }
  }

  /* 主渲染：自托管 marked（含公式扩展）→ DOMPurify → KaTeX 写入占位；
     依赖不可用时回退轻量文本渲染。公式源码从不经过 HTML（见 js/wb/math.js）。 */
  function renderContent(wrap, text) {
    if (window.marked && window.DOMPurify) {
      try {
        const renderer = new window.marked.Renderer();
        renderer.heading = function (token) {
          const level = Math.min(6, Math.max(1, Number(token.depth) || 1));
          return `<h${level} class="hd">${this.parser.parseInline(token.tokens)}</h${level}>`;
        };
        const options = { breaks: true, renderer };
        const result = WB.math
          ? WB.math.render(window.marked, text || "", options)
          : { html: window.marked.parse(text || "", options), ctx: null };
        wrap.innerHTML = window.DOMPurify.sanitize(result.html);
        stripWhitespaceNodes(wrap);
        mergeAdjacentLists(wrap);
        if (WB.math && result.ctx) WB.math.hydrate(wrap, result.ctx, window.katex);
        return;
      } catch (e) { /* 渲染异常回退轻量版 */ }
    }
    renderContentLegacy(wrap, text);
  }

  /* GenUI only belongs to assistant bodies, never reasoning, questions or user text. */
  function renderAssistantBody(wrap, text, final, context) {
    if (!window.NyaGenUI) { renderContent(wrap, text); return; }
    window.NyaGenUI.renderBody(wrap, text, {
      final, busy: state.busy, renderMarkdown: renderContent, onLayout: followBottom,
      issueNewTurn(message) {
        if (!context || !context.allowSend) {
          note("子代理展示内容不能发起主对话；请使用下方输入框"); return;
        }
        if (!wrap.isConnected || context.convId !== state.convId || context.navigationSeq !== state.navigationSeq) {
          note("此交互块已不属于当前会话，请重新打开会话"); return;
        }
        if (state.busy) { note("请等待当前回复完成后再发送"); return; }
        if (typeof message !== "string" || !message.trim() || message.length > 8192) {
          note("交互消息必须为 1–8192 字符的非空文本"); return;
        }
        void submitUserText(message, true);
      },
    });
  }

  const composerDrafts = new Map();
  const appendRequests = new Map();
  let composerDraftToken = {};

  function markComposerDraftEdited() {
    composerDraftToken = {};
  }

  function switchComposerDraft(nextCid) {
    if (nextCid === state.convId) return;
    if (els.input.value) composerDrafts.set(state.convId, { raw: els.input.value, token: composerDraftToken });
    else composerDrafts.delete(state.convId);
    const draft = composerDrafts.get(nextCid);
    els.input.value = draft?.raw || "";
    composerDraftToken = draft?.token || {};
    composerDrafts.delete(nextCid);
    const status = els.composerChips.querySelector(".composer-status");
    if (status) status.hidden = true;
    autosize();
  }

  function restoreComposerDraft(text) {
    // /chat 被拒绝前也可以开始输入，恢复原消息时不能覆盖新草稿。
    const current = els.input.value;
    els.input.value = current && current !== text ? text + "\n\n" + current : text;
    if (els.input.value !== current) markComposerDraftEdited();
  }

  function clearSubmittedAppendDraft(request) {
    // 用户改回相同文字也算新草稿；只消费本次 POST 对应的版本。
    if (request.cid === state.convId) {
      if (composerDraftToken !== request.draftToken || els.input.value !== request.submittedRaw) return;
      els.input.value = "";
      markComposerDraftEdited();
      autosize();
    } else {
      const draft = composerDrafts.get(request.cid);
      if (draft?.token === request.draftToken && draft.raw === request.submittedRaw) composerDrafts.delete(request.cid);
    }
  }

  function canAppendMessage() {
    return state.busy && !state.readOnly && state.convId && state.run.rootRunId && !state.run.cancelling
      && !state.activeTurn?.terminal && !state.activeTurn?.subagentResume
      && ["queued", "running", "waiting_input"].includes(state.run.status);
  }

  function findAppendRequest(content) {
    for (const request of appendRequests.values()) {
      if (request.status !== "queued" && request.cid === state.convId
        && request.rootRunId === state.run.rootRunId && request.content === content) return request;
    }
  }

  function syncComposerButtons() {
    syncSkyRun();
    const content = els.input.value.trim();
    const appendMode = state.busy && !state.readOnly && !state.activeTurn?.subagentResume && !!content;
    const available = appendMode && canAppendMessage();
    const request = available && findAppendRequest(content);
    els.sendBtn.hidden = state.busy && !appendMode;
    els.stopBtn.hidden = !state.busy || appendMode;
    els.sendBtn.disabled = state.readOnly || (appendMode && (!available || !!request && request.status !== "uncertain"));
    els.sendBtn.setAttribute("aria-label", state.busy ? "追加消息" : "发送消息");
    els.composerExpandHint.textContent = state.busy && !state.activeTurn?.subagentResume
      ? "长文本模式 · Enter 追加消息，Shift+Enter 换行"
      : "长文本模式 · Enter 换行，点击发送按钮发送";
  }

  async function appendComposerMessage() {
    const raw = els.input.value;
    const content = raw.trim();
    if (!content) return;
    if (!canAppendMessage()) {
      announce(state.run.rootRunId ? "当前无法追加，草稿已保留" : "正在确认后台运行状态，草稿已保留");
      return;
    }
    let request = findAppendRequest(content);
    if (request && request.status !== "uncertain") return;
    if (!request) {
      request = { id: newTurnId(), cid: state.convId, rootRunId: state.run.rootRunId, raw, content };
      appendRequests.set(request.id, request);
    }
    request.status = "sending";
    request.draftToken = composerDraftToken;
    request.submittedRaw = raw;
    syncComposerButtons();
    const visible = () => !authBlocked() && state.convId === request.cid && state.run.rootRunId === request.rootRunId;
    try {
      // 会话切换只取消订阅；写请求与草稿仍属于发起时的会话。
      const resp = await fetch("/api/conversations/" + encodeURIComponent(request.cid) + "/run/messages", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ root_run_id: request.rootRunId, client_message_id: request.id, content }),
      });
      if (resp.status === 202) {
        if (appendRequests.get(request.id) !== request) return; // 事件可能早于 POST 响应。
        request.status = "queued";
        if (!authBlocked()) clearSubmittedAppendDraft(request);
        if (visible()) flashComposerStatus("追加消息已排队，等待应用");
      } else if (resp.status >= 400 && resp.status < 500) {
        const reason = await streamErrorMessage(resp);
        if (appendRequests.get(request.id) !== request) return;
        appendRequests.delete(request.id);
        if (visible()) flashComposerStatus("追加未被接受，草稿已保留：" + reason, true);
      } else {
        throw new Error(await streamErrorMessage(resp));
      }
    } catch (error) {
      if (appendRequests.get(request.id) !== request) return;
      // 结果未知时，用户手动重试复用幂等键；绝不自动再次 POST。
      request.status = "uncertain";
      if (visible()) flashComposerStatus("追加状态未确认，草稿已保留：" + error.message, true);
    } finally {
      if (visible()) syncComposerButtons();
    }
  }

  function showAppendedUserMessage(turn, seg) {
    const id = seg.client_message_id;
    if (!id || typeof seg.content !== "string" || (seg.root_run_id && seg.root_run_id !== state.run.rootRunId)) return;
    const seen = turn.appendEventIds ||= new Set();
    if (seen.has(id)) return;
    seen.add(id);
    const applied = seg.type === "user_message_appended";
    const request = appendRequests.get(id);
    const ownRequest = request?.cid === turn.convId && request.rootRunId === state.run.rootRunId;
    let offerCopy = false;
    if (ownRequest) {
      appendRequests.delete(id);
      if (applied) {
        clearSubmittedAppendDraft(request);
      } else if (!els.input.value) {
        els.input.value = request.raw;
        markComposerDraftEdited();
        autosize();
      } else {
        offerCopy = els.input.value !== request.raw;
      }
      syncComposerButtons();
      if (!turn.replaying) flashComposerStatus(applied ? "追加消息已应用" : offerCopy
        ? "追加消息未应用，可从提示中复制原文" : "追加消息未应用，草稿已保留", !applied);
    }
    queueVisual(turn, () => {
      if (applied) {
        const bubble = addUserMsg(seg.content, false);
        (turn.appendedBubbles ||= []).push({ bubble, content: seg.content });
        turn.inner.appendChild(bubble);
      } else {
        const original = ownRequest ? request.raw : seg.content;
        const warning = el("div", "run-retry-status", "追加消息未应用：" + original);
        warning.setAttribute("role", "status");
        if (offerCopy) {
          const copy = responseActionButton("copy", "复制未应用消息原文", () => copyUserText(original, copy));
          warning.appendChild(copy);
        }
        turn.inner.appendChild(warning);
      }
      followBottom();
    });
  }

  function clearAppendRequests(cid, keepRoot = null) {
    for (const request of appendRequests.values()) {
      if (request.cid === cid && request.rootRunId !== keepRoot) appendRequests.delete(request.id);
    }
  }

  async function send() {
    if (authBlocked() || state.readOnly) return;
    if (state.busy) return appendComposerMessage();
    if (await handleSlashOnSend(els.input.value)) return;
    await submitUserText(els.input.value, false);
  }

  async function submitUserText(rawText, fromGenUI = false) {
    if (authBlocked()) return; // 认证阻断不进入写入、轮询或恢复路径。
    if (state.busy) return;
    if (state.readOnly) {
      note("该角色已退役，这段历史只读，不能继续发送");
      return;
    }
    // 未进入任何会话（还没选场景）：引导先新建对话
    if (!state.convId || !state.role) {
      renderPicker();
      note("先选一位 Agent 开始新对话，再发送消息");
      return;
    }
    if (!state.models.some((model) => model.id === els.modelSel.value)) {
      note("当前会话的模型源不可用，请先在发送按钮旁的模型选择中换一个模型");
      return;
    }
    if (!hasHistoryRevision()) return;
    const text = String(rawText || "").trim();
    // GenUI 交互不消费草稿附件 / Skill；普通发送带上当前会话的草稿附件。
    const attachments = fromGenUI ? [] : attachTray.items();
    if (!text && !attachments.length) return;
    if (!fromGenUI && attachTray.isUploading()) {
      flashComposerStatus("附件仍在登记，请稍候再发送", true);
      return;
    }
    // Keep a memory-only copy until submission/run is settled. Never auto-resubmit it.
    pendingAuthDraft = { convId: state.convId, text, attachments, manualSkill: fromGenUI ? null : selectedManualSkill };
    const manualSkill = fromGenUI ? null : selectedManualSkill;
    if (!fromGenUI) {
      selectedManualSkill = null;
      renderSelectedManualSkill();
      attachTray.take();
      els.input.value = "";
      setComposerExpanded(false);
      autosize();
    }

    const message = { role: "user", content: text };
    if (manualSkill || attachments.length) {
      message.localMeta = { skill: manualSkill ? { name: manualSkill.name } : null, files: attachments };
    }
    state.messages.push(message);
    addUserMsg(text, true, (state.historyStart || 0) + state.messages.length - 1, userMetaView(message));
    setFollowBottom(true); // 发送后激活「保持底部」：立即到底并跟随本轮回复
    els.emptyState.classList.add("hidden");
    await runTurn(manualSkill, { attachments });
  }

  // 订阅所有权与会话选择分开：旧请求绝不能释放新会话的 busy 或写入其 DOM。
  function ownsTurn(turn) {
    const root = turn && (turn.parentTurn || turn);
    return !authBlocked() && !!root && root.convId === state.convId && root.epoch === state.epoch
      && (!root.controller || root.controller === state.controller);
  }

  function detachRun() {
    syncConvRunMarks(); // 保留已观测到的运行状态；断开订阅不代表服务端任务停止。
    if (state.activeTurn) {
      state.activeTurn.detailView?.stop();
      clearRunRetryWaits(state.activeTurn);
    }
    state.epoch += 1;
    if (state.controller) state.controller.abort(); // 只取消订阅，不取消服务端执行
    state.controller = null;
    state.activeTurn = null;
    state.waiting = false;
    state.run = { runId: null, rootRunId: null, cursor: 0, status: "idle", cancelling: false };
    syncSkyRun();
  }

  function bindTurn(turn, cid, controller = state.controller) {
    turn.convId = cid;
    turn.epoch = state.epoch;
    turn.controller = controller;
    state.activeTurn = turn;
    setChildTurn(turn);
    turn.detailView = chatDetailProjection.bind(turn);
    return turn;
  }

  /* extras：{ attachments: 本条消息附件, editRestore: 原地编辑的提交前快照（4xx 时恢复） } */
  async function runTurn(manualSkill = null, extras = {}) {
    if (authBlocked()) return; // 认证阻断不进入写入、轮询或恢复路径。
    detachRun();
    state.controller = new AbortController();
    const turn = bindTurn(makeTurn(), state.convId);
    // 绝对序号：本轮新消息在服务端历史中的起点（其前为已渲染的可信前缀 + 本轮乐观用户消息）
    turn.responseSearchStart = (state.historyStart || 0) + state.messages.length;
    turn.extras = extras || {};
    turn.historyBefore = {
      start: state.historyStart || 0,
      // 已渲染的可信前缀终点：append / edit 不含本轮乐观用户消息，regenerate 截断后即全部
      prefixEnd: turn.responseSearchStart - ((turn.extras.operation || "append") === "regenerate" ? 0 : 1),
      display: state.messages.slice(),
      revision: state.historyRevision,
    };
    state.activeConversations.add(turn.convId);
    setBusyUI(true);
    const operation = turn.extras.operation || "append";
    const attachmentIds = (turn.extras.attachments || []).map((item) => item.id).filter(Boolean);
    const last = state.messages[state.messages.length - 1];
    if (operation === "edit") {
      pendingAuthDraft = { convId: turn.convId, text: turn.extras.editRestore.text };
    }
    const payload = {
      conversation_id: turn.convId,
      operation,
      expected_history_revision: state.historyRevision,
      model: els.modelSel.value,
      effort: els.effortSel.value,
      reasoning_deadline: els.effortSel.deadline,
      thinking: effortThinking(),
      temperature: els.tempSel.value,
      top_p: els.topPSel.value,
      service_tier: els.fastSel.value,
      follow: true,
      client_turn_id: newTurnId(),
      ...(operation !== "append" ? { message_index: turn.extras.messageIndex } : {}),
      ...(operation !== "regenerate" ? {
        content: last.content,
        ...(manualSkill ? { manual_skill: manualSkill.name } : {}),
        ...(attachmentIds.length ? { attachment_ids: attachmentIds } : {}),
        timezone_offset: new Date().getTimezoneOffset(),
      } : {}),
    };
    try {
      const resp = await postChat(payload, turn.controller.signal);
      if (!ownsTurn(turn)) return;
      adoptRunResponse(resp, turn);
      if (turn.transport === "legacy") {
        // 问题卡可能在 EOF 前被点击；answer 必须等当前请求绑定流释放后续接。
        turn.legacyStream = consumeEvents(resp, turn);
        await turn.legacyStream;
        await legacyPendingLoop(turn);
      } else {
        await consumeEvents(resp, turn);
        if (!ownsTurn(turn)) return;
        await followRun(turn);
      }
    } catch (error) {
      if (!ownsTurn(turn) || error.name === "AbortError") return;
      if (error.status && error.status < 500) {
        const message = "HTTP " + error.status + "：" + error.message;
        const editedText = turn.extras && turn.extras.editRestore ? turn.extras.editRestore.text : "";
        restoreRejectedDraft(turn, manualSkill, message, error.code);
        if (error.status === 409 && (error.code === "history_conflict" || error.code === "run_busy") && editedText) {
          restoreComposerDraft(editedText);
          autosize();
        }
        if (error.status === 409 && error.code === "history_conflict") {
          // 快照已过期：以可信窗口做增量同步（不衔接时自动改取最新页）；
          // 同步失败则作废版本，禁止基于旧版本再次提交，不自动重发。
          setBusyUI(true);
          const synced = await syncMessages(turn.convId, turn.epoch);
          if (!ownsTurn(turn)) return;
          if (!synced) state.historyRevision = null;
          setBusyUI(false);
          if (synced) {
            replayHistory(state.messages);
            if (!state.messages.length) renderEmpty();
          }
          renderError("历史已发生变化", synced ? "已同步最新历史，草稿已保留，请核对后手动操作。" : "同步失败，请重新打开会话；草稿已保留。");
        } else {
          renderError("发送未被接受", message);
          if (error.status === 409 && error.code === "run_busy") {
            announce("会话正在运行；正在接入已有运行，草稿已保留");
            await attachRun(turn.convId, { notice: "会话正在运行；草稿已保留" });
          }
        }
      } else if (turn.transport === "legacy") {
        stopLegacyTurn(turn, "连接中断：" + error.message + "；不会自动重发已执行的操作");
      } else {
        // 网络/服务端故障无法判断是否已提交，只 GET 探测，绝不自动 POST。
        if (state.run.runId) await followRun(turn);
        else {
          const last = state.messages[turn.responseSearchStart - 1 - (state.historyStart || 0)];
          await attachRun(turn.convId, {
            expectedRun: true, draft: operation !== "regenerate" && last && last.role === "user" ? last.content : "",
            notice: error.status ? "提交状态待确认（HTTP " + error.status + "）：" + error.message : "",
          });
        }
      }
    }
  }

  /* 服务端明确拒绝（4xx）：本轮没有被接受，数据库未改动 → 恢复提交前的历史与草稿。
     原地编辑：恢复编辑前的完整历史，并在原气泡里重新打开编辑器（保留修改后的文字）；
     普通发送：文字、Skill 与附件都放回输入框，不丢任何东西。 */
  function restoreRejectedDraft(turn, manualSkill, reason = "", code = "") {
    if (!ownsTurn(turn)) return;
    if (pendingAuthDraft && pendingAuthDraft.convId === turn.convId) pendingAuthDraft = null;
    const extras = turn.extras || {};
    const edit = extras.editRestore && extras.editRestore.conversationId === turn.convId ? extras.editRestore : null;
    const index = turn.responseSearchStart - 1 - (state.historyStart || 0); // 绝对序号 → 窗口下标
    const last = state.messages[index];
    if (edit) {
      state.messages = edit.snapshot.slice();
    } else if (extras.operation === "regenerate") {
      state.messages = extras.snapshot.slice();
    } else if (last && last.role === "user") {
      if (last.content) restoreComposerDraft(last.content);
      state.messages = state.messages.slice(0, index);
      if (manualSkill) {
        selectedManualSkill = manualSkill;
        renderSelectedManualSkill();
      }
      attachTray.restore(turn.convId, extras.attachments || []);
    }
    endTurn(turn);
    if (turn.writer) turn.writer.flush();
    state.activeConversations.delete(turn.convId);
    state.waiting = false;
    setBusyUI(false);
    replayHistory(state.messages);
    if (!state.messages.length) renderEmpty();
    autosize();
    if (edit && code !== "history_conflict" && code !== "run_busy") {
      openInlineEdit(turn.convId, edit.index, { text: edit.text, error: "未被接受：" + (reason || "请求被拒绝") + "；历史已恢复原样" });
    } else {
      els.input.focus();
    }
  }

  // legacy EOF 表示本次请求结束，而非根回合结束；所有子卡共用根 turn 的问题表。
  async function legacyPendingLoop(turn) {
    if (authBlocked()) return; // 认证阻断不进入写入、轮询或恢复路径。
    if (!ownsTurn(turn) || turn.controller.signal.aborted || turn.terminal) return;
    const pending = Object.values(turn.questions || {}).some((q) => !q.answered);
    if (pending) {
      state.waiting = true;
      return;
    }
    turn.terminal = true;
    state.run.status = "done";
    await finalizeAfterStream(turn, turn.responseSearchStart);
  }

  function stopLegacyTurn(turn, message) {
    if (!ownsTurn(turn) || turn.terminal) return;
    turn.terminal = true;
    turn.controller.abort(); // legacy 执行绑定 HTTP；不能误发 Runtime cancel。
    Object.values(turn.questions || {}).forEach((q) => setQuestionEnabled(q, false));
    state.waiting = false;
    state.run.status = "cancelled";
    endTurn(turn);
    if (turn.writer) turn.writer.flush();
    state.activeConversations.delete(turn.convId);
    setBusyUI(false);
    showConnectionState(turn, message);
    announce(message);
    // 不重试、不重新提交工具；一次同步补齐已落库进展。
    void syncMessages(turn.convId, turn.epoch);
  }

  async function finalizeAfterStream(turn, responseSearchStart) {
    if (authBlocked()) return; // 认证阻断不进入写入、轮询或恢复路径。
    if (!ownsTurn(turn) || !turn.terminal || turn.finalizing) return;
    turn.finalizing = true;
    state.waiting = false;
    syncSkyRun();
    Object.values(turn.questions || {}).forEach((q) => setQuestionEnabled(q, false));
    endTurn(turn);
    if (turn.writer) {
      turn.writer.flush();
      await turn.writer.drain();
    }
    if (!ownsTurn(turn)) return;
    let attempt = 0;
    let outcome = false;
    // 只取增量（或版本不可用时的最新一页），绝不读取完整会话。
    while (!authBlocked() && ownsTurn(turn) && !turn.controller.signal.aborted
        && !(outcome = await syncMessages(turn.convId, turn.epoch))) {
      if (authBlocked() || !ownsTurn(turn)) return;
      showConnectionState(turn, "本轮已结束，正在同步历史…");
      await reconnectDelay(turn.controller.signal, attempt++);
    }
    if (!ownsTurn(turn)) return;
    showConnectionState(turn, "");
    const before = turn.historyBefore || { start: -1, prefixEnd: -1, display: [] };
    if (turn.subagentResume || !historyKeepsDom(outcome, before)) {
      // 实时 DOM 与服务端历史不再一一对应（手动继续子代理写回原位置 / 窗口重置 /
      // 历史被他处修改 / 本轮未写入任何历史）：以可信窗口整窗重放，操作条随重放挂载。
      const errors = Array.from(turn.inner.querySelectorAll(".run-retry-status"))
        .map((node) => node.textContent.trim()).filter(Boolean);
      replayHistory(state.messages);
      if (!state.messages.length) renderEmpty();
      if (turn.subagentResume) {
        if (turn.subagentResumeError) renderError("继续子代理失败", turn.subagentResumeError);
      } else if (outcome && outcome.unchanged) {
        const operation = (turn.extras && turn.extras.operation) || "append";
        const draft = operation === "edit" ? turn.extras.editRestore?.text
          : operation === "append" ? before.display[before.display.length - 1]?.content : "";
        if (draft) {
          restoreComposerDraft(stripRoundTime(draft));
          autosize();
        }
        renderError("本轮未写入历史", [
          "运行状态：" + (state.run.status || "未知") + "。已恢复为服务端记录。",
          errors.length ? "最后的提示：" + errors[errors.length - 1] : "",
          draft ? "原消息已放回输入框，不会自动重发。" : "",
        ].filter(Boolean).join(" "));
      }
    } else {
      // 按落库位置补挂各段操作条；正常续聊只插入控件，不搬动已有内容（包括 iframe）。
      // responseSearchStart 与操作条均为绝对序号。
      const base = state.historyStart || 0;
      for (const { bubble, content } of turn.appendedBubbles || []) {
        const local = state.messages.findIndex((message, i) => i >= responseSearchStart - base
          && message.role === "user" && (message.content === content || stripRoundTime(message.content) === content));
        if (local < 0) continue;
        const index = base + local;
        const bounds = findResponseBounds(responseSearchStart, index);
        if (bounds) mountResponseActions(turn, bounds.start, bounds.end, bubble);
        bubble.dataset.messageIndex = String(index);
        mountUserActions(bubble.firstElementChild, index, stripRoundTime(content));
        responseSearchStart = index + 1;
      }
      const bounds = findResponseBounds(responseSearchStart);
      if (bounds && turn.wrap.isConnected) mountResponseActions(turn, bounds.start, bounds.end);
    }
    state.activeConversations.delete(turn.convId);
    clearAppendRequests(turn.convId);
    state.run.runId = null;
    state.run.rootRunId = null;
    state.run.cancelling = false;
    if (pendingAuthDraft && pendingAuthDraft.convId === turn.convId) pendingAuthDraft = null;
    setBusyUI(false);
    await refreshConvs();
  }

  /* 回合幂等键：提交响应丢失后重试不会产生第二个回合（后端按 client_turn_id 去重）。
     内网 http:// 不是安全上下文，crypto.randomUUID 可能不可用，需降级。 */
  function newTurnId() {
    if (window.crypto && typeof window.crypto.randomUUID === "function") {
      return window.crypto.randomUUID();
    }
    return "t-" + Date.now().toString(36) + "-" + Math.random().toString(36).slice(2, 10);
  }

  /* 提交一个回合（POST /api/chat）：只负责提交，执行归后台 Run 所有 */
  async function postChat(payload, signal) {
    const resp = await fetch("/api/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
      signal,
    });
    if (!resp.ok) {
      let data = null;
      try { data = await resp.json(); } catch (_) { /* 保留 HTTP 状态 */ }
      const error = new Error(data?.error || ("HTTP " + resp.status));
      error.status = resp.status;
      error.code = data?.code;
      throw error;
    }
    return resp;
  }

  async function streamErrorMessage(resp) {
    let msg = "HTTP " + resp.status;
    try {
      const data = await resp.json();
      if (data && data.error) msg = data.error;
    } catch (_) { /* 非 JSON 错误体，保留状态码 */ }
    return msg;
  }

  /* 仅成功响应无 X-Run-Id 可判 legacy；没有收到响应仍是提交状态未知。 */
  function adoptRunResponse(resp, turn = state.activeTurn) {
    const runId = resp.headers.get("X-Run-Id");
    if (turn) turn.transport = runId ? "runtime" : "legacy";
    state.run.runId = runId || null;
    state.run.rootRunId = resp.headers.get("X-Root-Run-Id") || null;
    state.run.status = "running";
    setBusyUI(true);
  }

  /* NDJSON 事件流消费：新发起、挂起恢复、重连补看共用同一套解析与渲染。

     事件按会话级单调 seq 去重（重连补播时可能与已渲染部分重叠）；
     run_start / run_wait / run_end / reset / ping 为控制段，不进入正文渲染。 */
  async function consumeEvents(resp, turn, options = {}) {
    const onError = options.onError || ((title, detail) => renderError(title, detail));
    if (!resp.body) throw new Error("当前浏览器不支持流式响应");
    const reader = resp.body.getReader();
    const decoder = new TextDecoder();
    let buf = "";
    const accept = (line) => {
      if (!line.trim() || !ownsTurn(turn)) return false;
      const seg = JSON.parse(line); // 解析失败走重连，游标仍停留在最后成功事件
      if (window.NyaliAuth.handleStreamEvent(seg) || authBlocked()) return true;
      if (seg.type !== "reset" && typeof seg.seq === "number" && seg.seq <= state.run.cursor) return false;
      const end = dispatchRunEvent(turn, seg, onError);
      if (typeof seg.seq === "number" && seg.type !== "reset") state.run.cursor = seg.seq;
      return end;
    };
    try {
      while (ownsTurn(turn)) {
        const { done, value } = await reader.read();
        if (!ownsTurn(turn)) return;
        buf += done ? decoder.decode() : decoder.decode(value, { stream: true });
        let nl;
        while ((nl = buf.indexOf("\n")) >= 0) {
          const line = buf.slice(0, nl);
          buf = buf.slice(nl + 1);
          if (accept(line)) return;
        }
        if (done) {
          if (buf.trim()) accept(buf);
          return; // 非 run_end 的 EOF 由 followRun 自动续接
        }
      }
    } finally {
      try { await reader.cancel(); } catch (_) { /* 已断开的订阅 */ }
      reader.releaseLock();
    }
  }

  function dispatchRunEvent(turn, seg, onError = (title, detail) => renderError(title, detail)) {
    if (window.NyaliAuth.handleStreamEvent(seg) || authBlocked()) return true;
    turn.detailView?.event(seg);
    switch (seg.type) {
      case "round_start": onRoundStart(turn, seg); break;
      case "retry": onRetry(turn, seg); break;
      case "retry_start": clearRetryWait(turn, seg.retry_id); break;
      case "reasoning": onReasoning(turn, seg.content || "", turn.replaying); break;
      case "reasoning_summary": onReasoningSummary(turn, seg, turn.replaying); break;
      case "content": onContent(turn, seg.content || ""); break;
      case "tool": onTool(turn, seg); break;
      case "image_generation": onImageGeneration(turn, seg); break;
      case "image": onImage(turn, seg.image || seg); break;
      case "tool_result": onToolResult(turn, seg); break;
      case "subagent": onSubagent(turn, seg); break;
      case "state": onState(seg); break;
      case "question": onQuestion(questionTurn(turn, seg), seg); break;
      case "confirm": onConfirm(questionTurn(turn, seg), seg); break;
      case "question_answered": {
        const q = turn.questions && turn.questions[seg.id];
        if (q) markAnswered(q, seg.answer);
        break;
      }
      case "usage": onUsage(turn, seg); break;
      case "context_usage": onContextUsage(seg.context); break;
      case "timing": onTiming(turn, seg); break;
      case "finish": onFinish(turn, seg.content); break;
      case "error":
        // 错误也是过程事件；只能 run_end 解锁当前会话。
        turn.inner.appendChild(el("div", "run-retry-status", seg.content || "服务端错误"));
        break;
      case "user_message_appended":
      case "user_message_unapplied":
        showAppendedUserMessage(turn, seg);
        break;
      case "run_start":
        state.run.runId = seg.run_id || state.run.runId;
        state.run.rootRunId = seg.root_run_id || state.run.rootRunId;
        state.run.status = "running";
        setBusyUI(true);
        syncConvRunMarks();
        break;
      case "run_wait":
        clearRunRetryWaits(turn);
        state.run.rootRunId = seg.root_run_id || state.run.rootRunId;
        state.run.status = "waiting_input";
        syncComposerButtons();
        syncConvRunMarks();
        break;
      case "run_end":
        clearRunRetryWaits(turn);
        state.run.status = seg.status || "done";
        turn.terminal = true;
        if (turn.subagentResume) turn.subagentResumeError = seg.error;
        syncComposerButtons();
        syncConvRunMarks();
        return true;
      case "reset":
        turn.needsRecovery = true;
        return true;
      case "ping": break;
    }
    return false;
  }

  /* 问题/确认卡片收尾：禁用控件、标记已回答并回显答案 */
  function markAnswered(q, answer) {
    if (q.answered) return;
    q.answered = true;
    q.resolved = true;
    setQuestionEnabled(q, false);
    q.card.classList.add("answered");
    q.card.appendChild(el("div", "question-answer", "↳ " + (answer == null ? "已回答" : answer)));
    const root = q.turn && (q.turn.parentTurn || q.turn);
    const child = q.turn?.subagentRecord;
    if (child?.waiting) {
      child.waiting = false;
      child.toggle.disabled = false;
      if (!child.userExpanded) setChildExpanded(child, false);
      updateChildStatus(child);
    }
    if (root && ownsTurn(root) && !root.replaying) {
      state.waiting = Object.values(root.questions || {}).some((item) => item.enabled && !item.answered);
      syncSkyRun();
      if (!state.waiting) root.detailView?.resume(q);
    }
  }

  async function handleAnswer(turn, q, answer) {
    if (authBlocked()) return; // 认证阻断不进入写入、轮询或恢复路径。
    const root = turn.parentTurn || turn;
    if (!ownsTurn(root) || root.terminal || q.answered || q.submitting) return;
    const legacy = root.transport === "legacy";
    const generation = q.generation || 0;
    q.submitting = true;
    setQuestionEnabled(q, false);
    try {
      if (legacy) await root.legacyStream;
      if (!ownsTurn(root) || root.controller.signal.aborted || root.terminal) return;
      const resp = await fetch("/api/answer", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ question_id: q.id, answer, stream: legacy }),
        signal: root.controller.signal,
      });
      if (!ownsTurn(root) || root.controller.signal.aborted) return;
      if (!resp.ok) {
        const error = new Error(await streamErrorMessage(resp));
        error.status = resp.status;
        throw error;
      }
      // 后台可能已在 POST 响应返回前重新挂起同一 qid，不能用迟到的
      // HTTP 成功覆盖更新的等待状态，也不能把刚重新开放的按钮锁死。
      if ((q.generation || 0) === generation) {
        markAnswered(q, answer);
        state.run.status = "running";
        syncSkyRun();
        announce("已收到回答，继续生成");
      }
      if (legacy) {
        // answer 流包含主/子输出，必须分派给原根 turn，不能另建回合。
        root.legacyStream = consumeEvents(resp, root);
        await root.legacyStream;
        await legacyPendingLoop(root);
      }
    } catch (error) {
      if (!ownsTurn(root) || error.name === "AbortError" || root.controller.signal.aborted) return;
      if (legacy) {
        if (error.status && error.status < 500 && !q.answered) {
          activateQuestion(q); // 明确拒绝，可以人工修改后再次回答。
          renderError("回答未被接受", "HTTP " + error.status + "：" + error.message);
        } else {
          stopLegacyTurn(root, "回答续接中断，状态无法确认；不会自动重发授权：" + error.message);
        }
      } else {
        // 答案可能已经到达后端：重取 pending，而非盲目启用或自动补发。
        announce("回答提交状态待确认，正在恢复最新授权状态");
        void attachRun(root.convId, { expectedRun: true });
      }
    } finally {
      q.submitting = false;
    }
  }

  /* 停止生成：Runtime v1 下断开连接不再等于停止，必须显式取消后台 Run */
  async function cancelCurrentRun() {
    if (authBlocked()) return; // 认证阻断不进入写入、轮询或恢复路径。
    const cid = state.convId;
    const epoch = state.epoch;
    if (!cid) return;
    const turn = state.activeTurn;
    if (turn && turn.transport === "legacy") {
      stopLegacyTurn(turn, "已停止旧版请求流；未完成的授权不会自动重发");
      return;
    }
    // 提交期间 runId 尚未返回也不把断流伪装成停止。
    if (!state.run.runId) return announce("正在确认后台运行状态，请稍后停止");
    state.run.cancelling = true;
    syncComposerButtons();
    try {
      const resp = await fetch("/api/conversations/" + encodeURIComponent(cid) + "/cancel", { method: "POST" });
      if (cid !== state.convId || epoch !== state.epoch) return;
      if (!resp.ok && resp.status !== 409) throw new Error(await streamErrorMessage(resp));
      announce("正在停止本轮对话"); // 等待 run_end，不能提前解除 busy
    } catch (error) {
      if (cid !== state.convId || epoch !== state.epoch) return;
      state.run.cancelling = false;
      syncComposerButtons();
      announce("停止请求失败：" + error.message);
    }
  }

  // EOF / 网络失败都不是完成。保留 turn/cursor，只 GET 接续，退避最多 10 秒。
  function reconnectDelay(signal, attempt) {
    return new Promise((resolve) => {
      if (authBlocked() || signal.aborted) return resolve();
      const done = () => { clearTimeout(timer); signal.removeEventListener("abort", done); resolve(); };
      const timer = setTimeout(done, Math.min(10000, 500 * (2 ** Math.min(attempt, 5))));
      signal.addEventListener("abort", done, { once: true });
    });
  }

  function showConnectionState(turn, message) {
    if (!ownsTurn(turn)) return;
    if (!turn.connectionStatus) {
      turn.connectionStatus = el("div", "run-connection-status");
      turn.connectionStatus.setAttribute("role", "status");
      turn.inner.appendChild(turn.connectionStatus);
    }
    turn.connectionStatus.textContent = message;
    turn.connectionStatus.hidden = !message;
    syncSkyRun();
  }

  function rebuildRecovery(cid, snapshot) {
    const recovery = snapshot.run && snapshot.run.recovery;
    if (!recovery || !Array.isArray(recovery.messages) || !Array.isArray(recovery.events)) {
      throw new Error("服务端未提供完整 recovery 快照");
    }
    // 数据库可能已经包含本轮中间落库内容，绝不与 events 叠加。
    // window=1：messages 只是最近若干回合，history_offset 为其绝对起点（缺省视为完整前缀，起点 0）。
    // recovery 不带与消息绑定的版本：窗口不可信（base = null），结束时改取最新一页重置。
    const offset = historyInt(recovery.history_offset) ? recovery.history_offset : 0;
    const prefix = recovery.messages.map(normalizeMsg);
    setHistoryWindow(offset, null, null, null, prefix);
    replayHistory(state.messages);
    state.run.runId = snapshot.run.run_id;
    state.run.rootRunId = snapshot.run.root_run_id || recovery.root_run_id || null;
    clearAppendRequests(cid, state.run.rootRunId);
    state.run.status = snapshot.status;
    state.waiting = false;
    const turn = bindTurn(makeTurn(), cid);
    turn.transport = "runtime";
    turn.subagentResume = snapshot.run.kind === "subagent_resume";
    if (turn.subagentResume) turn.subagentResumeError = snapshot.run.error;
    turn.writer = null; // 快照立即回放，避免逐字动画延迟授权/轮次恢复
    turn.responseSearchStart = offset + prefix.length; // 绝对序号
    turn.historyBefore = { start: offset, prefixEnd: offset + prefix.length, display: prefix.slice(), revision: null };
    turn.replaying = true;
    recovery.events.forEach((event) => dispatchRunEvent(turn, event));
    state.run.status = snapshot.status;
    turn.replaying = false;
    turn.needsRecovery = false;
    state.run.cursor = Number(recovery.cursor) || 0;
    if (["done", "failed", "cancelled"].includes(snapshot.status)) turn.terminal = true;
    const pending = snapshot.run.pending;
    if (pending && !turn.terminal) {
      let q = turn.questions && turn.questions[pending.id];
      if (!q) {
        dispatchRunEvent(turn, pending);
        q = turn.questions && turn.questions[pending.id];
      }
      if (q && !q.answered) activateQuestion(q);
    }
    turn.writer = makeStreamWriter();
    Object.values(turn.subagents || {}).forEach((sa) => { sa.subTurn.writer = turn.writer; });
    if (!turn.terminal) state.activeConversations.add(cid);
    setBusyUI(true);
    return turn;
  }

  async function followRun(turn) {
    let attempt = 0;
    while (!authBlocked() && ownsTurn(turn) && !turn.controller.signal.aborted) {
      if (turn.terminal) return finalizeAfterStream(turn, turn.responseSearchStart);
      if (turn.needsRecovery) return attachRun(turn.convId, { expectedRun: true });
      showConnectionState(turn, "正在接续实时输出…");
      await reconnectDelay(turn.controller.signal, attempt++);
      if (!ownsTurn(turn) || turn.controller.signal.aborted) return;
      const before = state.run.cursor;
      try {
        const resp = await fetch("/api/conversations/" + encodeURIComponent(turn.convId)
          + "/events?since=" + state.run.cursor, { signal: turn.controller.signal });
        if (!ownsTurn(turn)) return;
        if (resp.status === 404) return attachRun(turn.convId, { expectedRun: true });
        if (!resp.ok) throw new Error(await streamErrorMessage(resp));
        if (!resp.body) throw new Error("当前浏览器不支持流式响应");
        showConnectionState(turn, "");
        await consumeEvents(resp, turn);
        if (!ownsTurn(turn)) return;
        // 重启后的空 events 可能干净 EOF；无进展时查状态，不能永远空转。
        if (!turn.terminal && !turn.needsRecovery && state.run.cursor === before) {
          return attachRun(turn.convId, { expectedRun: true });
        }
      } catch (error) {
        if (!ownsTurn(turn) || error.name === "AbortError") return;
        showConnectionState(turn, "连接中断，运行状态待确认 · 自动重连中");
      }
      if (state.run.cursor > before) attempt = 0;
    }
  }

  /* 读取会话的后台 Run 状态；replay=true 时附带恢复快照。window=1 让消息前缀只含最近若干回合
     （recovery.history_offset 为绝对起点），避免恢复时搬运整段历史。 */
  async function fetchRunStatus(cid, replay, signal) {
    const resp = await fetch("/api/conversations/" + encodeURIComponent(cid) + "/run"
      + (replay ? "?replay=1&window=1" : ""), { signal });
    if (!resp.ok && resp.status !== 404) throw new Error(await streamErrorMessage(resp));
    return resp.status === 404 ? { status: "idle" } : await resp.json();
  }

  /* 读取历史前后看到的是同一个「不存在 / 已成功结束」的 Run：期间没有任何执行，
     读到的数据库历史即最终态。失败 / 取消的 Run 仍走恢复快照，以便展示其错误事件。 */
  function sameSettledRun(before, after) {
    const settled = (s) => !!s && (s.status === "idle" || s.status === "done");
    const runId = (s) => (s.run && s.run.run_id) || null;
    return settled(before) && settled(after) && runId(before) === runId(after);
  }

  /* 首次回放已是最终态：补挂暂缓的最后回答操作条并解除忙碌（等价于空闲分支的重放结果） */
  function settleLoadedConversation(cid) {
    clearAppendRequests(cid);
    if (pendingAuthDraft && pendingAuthDraft.convId === cid) pendingAuthDraft = null;
    const deferred = state.deferredActions;
    state.deferredActions = null;
    if (deferred) mountResponseActions(deferred.turn, deferred.start, deferred.end);
    state.activeConversations.delete(cid);
    setBusyUI(false);
    if (!state.messages.length) renderEmpty();
  }

  async function attachRun(cid, options = {}) {
    if (authBlocked()) return; // 认证阻断不进入写入、轮询或恢复路径。
    if (!cid || cid !== state.convId) return;
    detachRun();
    const epoch = state.epoch;
    const controller = state.controller = new AbortController();
    setBusyUI(true);
    let attempt = 0;
    while (!authBlocked() && cid === state.convId && epoch === state.epoch && !controller.signal.aborted) {
      try {
        let snapshot = await fetchRunStatus(cid, false, controller.signal);
        if (cid !== state.convId || epoch !== state.epoch) return;
        if (snapshot.status !== "idle") {
          snapshot = await fetchRunStatus(cid, true, controller.signal);
          if (cid !== state.convId || epoch !== state.epoch) return;
        }
        // 已落库的追加直接从历史读；但未应用提示与本页草稿的确认只能从事件恢复。
        const needsAppendReplay = snapshot.run?.recovery?.events?.some((event) =>
          event.type === "user_message_unapplied"
          || (event.type === "user_message_appended" && appendRequests.has(event.client_message_id)));
        if (options.loadedRun && sameSettledRun(options.loadedRun, snapshot) && !needsAppendReplay) {
          settleLoadedConversation(cid);
          return;
        }
        if (!(snapshot.run && snapshot.run.recovery)) {
          if (["queued", "running", "waiting_input"].includes(snapshot.status)) {
            throw new Error("等待服务端恢复快照");
          }
          const synced = await syncMessages(cid, epoch);
          if (cid !== state.convId || epoch !== state.epoch) return;
          if (!synced) throw new Error("无法同步会话历史");
          clearAppendRequests(cid);
          state.activeConversations.delete(cid);
          setBusyUI(false);
          replayHistory(state.messages);
          if (!state.messages.length) renderEmpty();
          if (options.draft) {
            restoreComposerDraft(options.draft);
            autosize();
          }
          if (pendingAuthDraft && pendingAuthDraft.convId === cid) pendingAuthDraft = null;
          if (options.expectedRun || options.notice) {
            const message = [options.notice, options.expectedRun
              ? "后台运行已不存在，已恢复数据库历史；不会自动重发消息或工具操作。" : "",
              options.draft ? "原消息已保留为草稿，请核对历史后再决定是否发送。" : ""].filter(Boolean).join(" ");
            renderError("运行状态", message);
            announce(message);
          }
          return;
        }
        const turn = rebuildRecovery(cid, snapshot);
        if (options.notice) {
          turn.inner.appendChild(el("div", "run-retry-status", options.notice));
          announce(options.notice);
        }
        await followRun(turn);
        return;
      } catch (error) {
        if (authBlocked() || cid !== state.convId || epoch !== state.epoch || error.name === "AbortError" || error.name === "AuthBlockedError") return;
        announce("恢复连接失败，正在自动重试；不会重复发送消息");
        await reconnectDelay(controller.signal, attempt++);
      }
    }
  }

  /* ---------- 事件绑定 ---------- */

  let settingsTimer = null;
  /* 会话内调整顶栏模型参数：防抖写入会话设置（下次发送也会自动带上） */
  function saveConvSettings() {
    if (authBlocked()) return; // 认证阻断不进入写入、轮询或恢复路径。
    if (!state.convId || state.busy || state.readOnly) return;
    if (state.conv && state.models.some((m) => m.id === els.modelSel.value)) {
      state.conv.model = els.modelSel.value;
    }
    clearTimeout(settingsTimer);
    const cid = state.convId;
    const epoch = state.epoch;
    const settings = {
      model: els.modelSel.value, effort: els.effortSel.value, thinking: effortThinking(),
      reasoning_deadline: els.effortSel.deadline,
      temperature: els.tempSel.value, top_p: els.topPSel.value, // null = 恢复默认
      service_tier: els.fastSel.value,
    };
    settingsTimer = setTimeout(() => {
      if (authBlocked() || cid !== state.convId || epoch !== state.epoch || state.busy) return;
      fetch("/api/conversations/" + encodeURIComponent(cid), {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(settings),
      }).catch(() => {});
    }, 300);
  }

  function bindEvents() {
    if (eventsBound) return;
    eventsBound = true;
    els.composer.addEventListener("submit", (e) => {
      e.preventDefault();
      send();
    });

    els.expandInputBtn.addEventListener("click", () => {
      closeAttachMenu();
      slashMenu.close();
      setComposerExpanded(!isComposerExpanded(), true);
      autosize();
    });
    // 尺寸变化只重新判断溢出，不发送请求、不自动展开。
    if (window.ResizeObserver) new ResizeObserver(() => autosize()).observe(els.input);

    els.input.addEventListener("keydown", (e) => {
      // 空闲时的大文本模式：Enter 换行；运行中统一用 Enter 追加、Shift+Enter 换行。
      if (!state.busy && isComposerExpanded() && e.key === "Enter") {
        if (WB.slash.isComposing(e)) return;
        slashMenu.close();
        if (e.ctrlKey || e.metaKey || e.altKey) {
          e.preventDefault();
          els.input.setRangeText("\n", els.input.selectionStart, els.input.selectionEnd, "end");
          els.input.dispatchEvent(new Event("input", { bubbles: true }));
        }
        return;
      }
      // 斜杠菜单打开时：↑↓/Tab 选择、Enter 确认、Esc 只关菜单（草稿保留）；组字期间一律放行。
      if (!state.busy && slashMenu.handleKeydown(e)) {
        e.preventDefault();
        return;
      }
      // 回车（无修饰键、非输入法组字）：发送消息
      if (e.key === "Enter" && !e.shiftKey && !e.ctrlKey && !e.metaKey && !e.altKey && !WB.slash.isComposing(e)) {
        e.preventDefault();
        send();
        return;
      }
      // Ctrl+Enter：显式插入换行（Chrome 等浏览器对 textarea 的 Ctrl+Enter
      // 默认不换行，需手动在光标处插入 \n）
      if (e.key === "Enter" && e.ctrlKey && !e.shiftKey && !e.altKey && !e.metaKey && !e.isComposing) {
        e.preventDefault();
        const el = els.input;
        const start = el.selectionStart ?? el.value.length;
        const end = el.selectionEnd ?? el.value.length;
        el.value = el.value.slice(0, start) + "\n" + el.value.slice(end);
        el.selectionStart = el.selectionEnd = start + 1;
        markComposerDraftEdited();
        autosize();
        return;
      }
      // Shift+Enter / 其他修饰键组合：不拦截，交给浏览器默认行为（插入换行）
    });

    els.input.addEventListener("input", () => {
      markComposerDraftEdited();
      autosize();
      if (state.busy) return;
      const parsed = WB.slash.parse(els.input.value);
      // 菜单从关到开时刷新一次 Skill 列表（之后按前缀在本地筛选，迟到结果按序号丢弃）
      if (parsed && !parsed.hasArgs && !slashMenu.isOpen() && !slashMenu.composing) slashMenu.refresh();
      slashMenu.update();
    });

    /* 粘贴图片：图片登记为附件，文字照常粘贴（不阻止默认行为） */
    els.input.addEventListener("paste", (e) => { if (!state.busy) attachTray.handlePaste(e); });

    /* 附件菜单：上传本地文件 / 选择服务器文件 */
    els.attachBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      if (els.attachMenu.hidden) openAttachMenu();
      else closeAttachMenu(true);
    });
    els.attachUploadBtn.addEventListener("click", () => {
      closeAttachMenu();
      els.attachFileInput.value = "";
      els.attachFileInput.click();
    });
    els.attachFileInput.addEventListener("change", () => {
      const files = Array.from(els.attachFileInput.files || []);
      els.attachFileInput.value = "";
      if (files.length) void attachTray.uploadFiles(files);
    });
    els.attachServerBtn.addEventListener("click", () => {
      closeAttachMenu();
      openServerFilePicker();
    });
    els.attachMenu.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        e.preventDefault();
        closeAttachMenu(true);
      } else if (e.key === "ArrowDown" || e.key === "ArrowUp") {
        e.preventDefault();
        (document.activeElement === els.attachUploadBtn ? els.attachServerBtn : els.attachUploadBtn).focus();
      }
    });
    document.addEventListener("click", (e) => {
      if (!els.attachMenu.hidden && !els.attachMenu.contains(e.target) && !els.attachBtn.contains(e.target)) closeAttachMenu();
      if (!els.convGroupPop.hidden && !els.convGroupPop.contains(e.target) && !els.convGroupTrigger.contains(e.target)) closeGroupPop();
    });

    /* 分组下拉：一个弹层列出全部分组 */
    els.convGroupTrigger.addEventListener("click", (e) => {
      e.stopPropagation();
      if (els.convGroupPop.hidden) openGroupPop();
      else closeGroupPop(true);
    });
    els.convGroupTrigger.addEventListener("keydown", (e) => {
      if ((e.key === "ArrowDown" || e.key === "ArrowUp") && els.convGroupPop.hidden) {
        e.preventDefault();
        openGroupPop();
      }
    });
    els.convGroupPop.addEventListener("keydown", onGroupPopKey);

    /* 右栏工作台：手动刷新（计划任务只在这里、进入标签与操作响应时读取） */
    els.wbToolsRefresh.addEventListener("click", () => { void loadTools(); });
    els.wbContextRefresh.addEventListener("click", () => { void loadContext(); });
    els.wbScheduleRefresh.addEventListener("click", () => { void loadSchedule(); });
    els.wbAsyncRefresh.addEventListener("click", () => { void loadAsync(); });

    /* 历史会话搜索：防抖调用 /api/conversations/search */
    els.convSearch.addEventListener("input", onSearchInput);
    els.convSearch.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        clearSearch();
        els.convSearch.blur();
      }
    });

    /* 历史会话列表：滚动到底部时加载下一页（仅非搜索态，且还有更多时） */
    if (els.convScroller) {
      els.convScroller.addEventListener("scroll", () => {
        const sc = els.convScroller;
        const nearBottom = sc.scrollHeight - sc.scrollTop - sc.clientHeight < 60;
        if (nearBottom) loadNextPage();
      });
    }

    /* 主区滚动：滚到顶部时渐进加载更早回合 */
    els.thread.addEventListener("scroll", () => {
      if (els.thread.scrollTop > 40) return;
      loadOlderSegments(); // 内存中的回合：随滚动逐个挂载
      // 内存回合已挂完：仅当最近有用户上滚手势时才拉取一页更早历史（程序性滚动补偿不会连锁分页）
      if (!state.segmentStart && olderHistoryArmed && olderHistoryState() === "ready") {
        olderHistoryArmed = false;
        void loadOlderHistory();
      }
    }, { passive: true });

    /* 用户主动上滚 → 自动取消「保持底部」。
       只认“用户意图”事件，不看 scroll 事件的方向：程序性滚动、内容收缩导致的
       scrollTop 被钳制都会触发 scroll，但都不应取消。 */
    const releaseFollow = () => { if (state.followBottom) setFollowBottom(false); };
    const insideChildScroll = (e) => {
      const pane = e.target.closest?.(".subagent-scroll");
      return pane && pane.clientHeight && pane.scrollHeight > pane.clientHeight;
    };
    els.thread.addEventListener("wheel", (e) => {
      if (e.deltaY < 0 && !insideChildScroll(e)) {
        releaseFollow();
        olderHistoryGesture();
      }
    }, { passive: true });
    let touchY = null;
    els.thread.addEventListener("touchstart", (e) => {
      touchY = e.touches.length && !insideChildScroll(e) ? e.touches[0].clientY : null;
    }, { passive: true });
    els.thread.addEventListener("touchmove", (e) => {
      if (touchY === null || !e.touches.length) return;
      const y = e.touches[0].clientY;
      if (y - touchY > 4) { // 手指下拉 = 内容向上滚（查看更早内容）
        releaseFollow();
        olderHistoryGesture();
      }
      touchY = y;
    }, { passive: true });
    // 点击/拖动滚动条：pointerdown 的 target 是 thread 自身，且落点在内容区之外（滚动条轨道）
    els.thread.addEventListener("pointerdown", (e) => {
      if (e.target !== els.thread) return;
      const rect = els.thread.getBoundingClientRect();
      const onVBar = e.clientX - rect.left >= els.thread.clientWidth;
      if (onVBar) {
        releaseFollow();
        olderHistoryArmed = true; // 拖动滚动条到顶部时由 scroll 事件拉取一页
      }
    });
    els.thread.addEventListener("keydown", (e) => {
      if (["ArrowUp", "PageUp", "Home"].includes(e.key) && !insideChildScroll(e)) {
        releaseFollow();
        if (!e.target.closest || !e.target.closest("input, textarea, select, [contenteditable]")) olderHistoryGesture();
      }
    });

    /* 保持底部开关：已激活 → 取消（恢复停留原地）；未激活 → 滚到底并激活 */
    els.jumpBottom.addEventListener("click", () => {
      setFollowBottom(!state.followBottom);
    });

    /* 底部工具栏：模型源设置 / 多选 / 取消多选 / 移入分组 / 删除所选 */
    els.settingsBtn.addEventListener("click", openSourceDialog);
    els.renameConversationBtn.addEventListener("click", renameCurrentConversation);
    els.multiBtn.addEventListener("click", () => setMultiMode(true));
    els.cancelMultiBtn.addEventListener("click", () => setMultiMode(false));
    els.deleteMultiBtn.addEventListener("click", deleteSelected);
    if (els.moveGroupBtn) els.moveGroupBtn.addEventListener("click", moveSelectedToGroup);

    /* ---------- 左栏收起（暂时下线） ----------
       收起后页面失衡，先把入口整体藏起来：CSS 里 .rail-handle display:none，
       这里再用总开关关掉 Ctrl/Cmd+B，避免误触收起后没有可见入口展开。
       逻辑保留，恢复时把开关改回 true 并还原把手样式即可。
       移动端左栏是顶部横条，收起无意义，开关开启时也一并忽略。 */
    const RAIL_COLLAPSE_ENABLED = false;
    function railCollapsible() {
      return RAIL_COLLAPSE_ENABLED && !window.matchMedia("(max-width: 760px)").matches;
    }
    function railCollapsed() {
      const shell = document.querySelector(".shell");
      return !!(shell && shell.classList.contains("rail-collapsed"));
    }
    function setRailCollapsed(on) {
      const shell = document.querySelector(".shell");
      if (!shell || !els.railHandle) return;
      const next = railCollapsible() ? !!on : false;
      shell.classList.toggle("rail-collapsed", next);
      const label = (next ? "展开会话列表" : "收起会话列表") + "（Ctrl+B）";
      els.railHandle.setAttribute("aria-expanded", String(!next));
      els.railHandle.setAttribute("aria-label", next ? "展开会话列表" : "收起会话列表");
      els.railHandle.title = label;
    }
    if (els.railHandle) {
      els.railHandle.addEventListener("click", () => setRailCollapsed(!railCollapsed()));
    }
    document.addEventListener("keydown", (event) => {
      if (!(event.ctrlKey || event.metaKey) || event.altKey || event.shiftKey) return;
      if (event.key !== "b" && event.key !== "B") return;
      if (!railCollapsible()) return;
      if (!document.getElementById("auth-root").hidden) return; // 登录页遮罩下不接快捷键
      event.preventDefault();
      setRailCollapsed(!railCollapsed());
    });

    /* 分组条：新建分组 / 返回全部 / 重命名 / 删除当前分组 */
    if (els.addGroupBtn) els.addGroupBtn.addEventListener("click", createGroup);
    if (els.groupBackBtn) els.groupBackBtn.addEventListener("click", () => switchGroup("all"));
    if (els.renameGroupBtn) els.renameGroupBtn.addEventListener("click", renameGroup);
    if (els.deleteGroupBtn) els.deleteGroupBtn.addEventListener("click", deleteGroup);

    els.stopBtn.addEventListener("click", () => {
      // Runtime v1：后台执行与连接解绑，停止必须显式取消 Run；
      // 旧后端仍退回断流即停止的原语义（见 cancelCurrentRun）。
      cancelCurrentRun();
    });

    /* 新建对话：清空当前会话状态，回到场景选择（只有此时可选 ScenarioPrompt） */
    els.newChatBtn.addEventListener("click", () => {
      leaveConversationState();
      setBusyUI(false);
      clearSearch(); // 回到场景选择时同时退出搜索态，列表恢复分组显示
      setMultiMode(false); // 若处于多选态，一并退出
      resetUsage(); // 未选择场景：上下文统计归零
      renderAgentRail(); // 右栏回到「未选择 Agent」占位
      renderConvList(); // 取消列表选中态
      renderPicker();
      updateHint();
      refreshProgress(null); // 新对话：隐藏状态卡
      announce("新建对话：请选择一位 Agent");
    });

    ["change", "input"].forEach((ev) => {
      els.modelSel.addEventListener(ev, updateHint);
      els.effortSel.addEventListener(ev, updateHint);
      els.modelSel.addEventListener(ev, saveConvSettings);
      els.effortSel.addEventListener(ev, saveConvSettings);
      els.tempSel.addEventListener(ev, saveConvSettings);
      els.topPSel.addEventListener(ev, saveConvSettings);
      els.fastSel.addEventListener(ev, saveConvSettings);
      // 切换模型：上下文上限跟随后端模型数据（state.ctxLimit）
      els.modelSel.addEventListener(ev, () => applyCtxLimit(els.modelSel.value));
    });
    // 切换模型：历史开销按实际使用时的模型单价累计（后端计费），
    // 切模型不影响历史金额，无需前端重算；新模型设置由 saveConvSettings 持久化
    // 开销金额动画播完清理 .bump，避免残留类名
    els.ctxCost.addEventListener("animationend", () => els.ctxCost.classList.remove("bump"));
  }

  /* ---------- 启动 ---------- */

  async function init() {
    await window.NyaliAuth.ready(); // No business requests or event-driven writes before authentication.
    if (authBlocked()) return;
    if (appInitializing) { initAgain = true; return; }
    appInitializing = true;
    const restoreConversation = state.convId;
    bindEvents();
    updateHint();
    railTabs.select(rail.tab);
    try {
      // 高亮和个性化先于历史回放，失败不阻塞启动。
      await Promise.all([loadHighlight().catch(() => {}), window.NyaliPersonalization?.load()]);
      if (authBlocked()) return;
      const [rolesResp, convResp, cwdResp, groupResp] = await Promise.all([
        fetch("/api/roles"),
        fetch("/api/conversations"),
        fetch("/api/cwd-options"),
        fetch("/api/groups"),
      ]);
      if (!rolesResp.ok || !convResp.ok || !cwdResp.ok) throw new Error("HTTP " + rolesResp.status);
      const rolesData = await rolesResp.json();
      const convData = await convResp.json();
      const cwdData = await cwdResp.json();
      state.roles = rolesData.roles || {};
      state.roleKeys = Object.keys(state.roles);
      state.cwdOptions = cwdData || { current: "", desktop: "", desktop_exists: false, recent: [] };
      state.conversations = convData.conversations || [];
      state.convPage = 1;
      state.convHasMore = !!convData.has_more;
      /* 分组条：旧后端（无 /api/groups）时静默降级为「只有全部视图」 */
      if (groupResp && groupResp.ok) {
        const groupData = await groupResp.json();
        state.groups = groupData.groups || [];
        state.ungroupedCount = groupData.ungrouped_count || 0;
      }
      if (!state.roleKeys.length) throw new Error("场景列表为空");
      await loadModels(); // 拉取模型列表并渲染下拉（含上下文上限），供会话打开时回显
      renderGroupChips();
      renderConvList();
      resetUsage();
      renderAgentRail();
      if (state.conversations.length) {
        // Reauthentication restores reads/subscriptions only, never the previous POST.
        const target = state.conversations.find(c => c.id === restoreConversation) || state.conversations[0];
        await openConversation(target.id);
      } else {
        resetCurrentConversation(); // Reauthentication may find that all old conversations were deleted.
      }
      if (!authBlocked()) startLocalTimers();
    } catch (e) {
      if (authBlocked() || e.name === "AuthBlockedError" || e.name === "AbortError") return;
      els.emptyState.classList.remove("hidden");
      els.emptyState.textContent = "";
      els.emptyState.appendChild(el("h1", "empty-title", "连不上后端的会客厅"));
      els.emptyState.appendChild(
        el("p", "empty-sub", "请确认 server 服务正在运行（python -m server）。")
      );
      renderError("无法读取会话列表", e.message, init);
    } finally {
      appInitializing = false;
      if (initAgain && !authBlocked()) { initAgain = false; void init(); }
    }
  }

  /* 计划任务只本地倒计时；后台运行列表至少间隔 60 秒校正，当前会话由实时流更新。 */
  let runMarksTimer = null;
  function stopLocalTimers() {
    clearInterval(scheduleCountdownTimer);
    clearInterval(runMarksTimer);
    scheduleCountdownTimer = null;
    runMarksTimer = null;
  }
  function startLocalTimers() {
    stopLocalTimers();
    if (authBlocked()) return;
    scheduleCountdownTimer = window.setInterval(() => {
      if (!authBlocked()) refreshScheduleCountdowns();
    }, 1000);
    void refreshRunMarks();
    runMarksTimer = window.setInterval(() => { void refreshRunMarks(); }, RUN_MARKS_INTERVAL_MS);
  }
  document.addEventListener("visibilitychange", () => {
    if (runMarksTimer !== null && document.visibilityState === "visible") void refreshRunMarks();
  });
  window.NyaliAuth.onPreserveDraft(() => {
    // Memory only: keep user input and an uncertain submitted message, never auto-send.
    const inlineText = inlineEdit && els.thread.querySelector('.user-edit-input')?.value;
    if (inlineText) restoreComposerDraft(inlineText);
    if (pendingAuthDraft && pendingAuthDraft.convId === state.convId) {
      if (pendingAuthDraft.text) restoreComposerDraft(pendingAuthDraft.text);
      if (pendingAuthDraft.manualSkill) { selectedManualSkill = pendingAuthDraft.manualSkill; renderSelectedManualSkill(); }
      if (pendingAuthDraft.attachments) attachTray.restore(state.convId, pendingAuthDraft.attachments);
      autosize();
    }
  });
  window.addEventListener("nyaliauth:blocked", () => {
    authGeneration += 1;
    window.NyaliPersonalization?.reset();
    stopLocalTimers();
    cancelInlineEdit("navigation");
    clearTimeout(settingsTimer); clearTimeout(searchTimer);
    state.navigationSeq += 1;
    if (state.activeTurn) Object.values(state.activeTurn.questions || {}).forEach(q => setQuestionEnabled(q, false));
    detachRun(); // Abort the client subscription only. Never POST cancel/answer/chat.
    announce("认证已失效，实时订阅已停止。草稿已保留；重新登录后请核对历史，不会自动重发。");
  });
  window.addEventListener("nyaliauth:restored", () => { void init(); });
  window.addEventListener("nyaliauth:open-security", () => {
    if (authBlocked()) return;
    activeSettingsTab = "security"; openSourceDialog();
  });
  void init();
})();
