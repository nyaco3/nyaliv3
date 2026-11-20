/* ============================================================
   NyaWorkbench.slash —— 输入框「/」命令与 Skill 选择
   - 只在草稿以 “/” 开头、首个词元不含第二个 “/” 时识别（/etc/hosts 是普通文本）；
   - 前缀筛选：内置命令（/model /effort /fast /fold）在前，已安装 Skill 在后；
   - “/skill 余下文字”：Skill 作为本次 manual_skill，余下文字原样保留为消息；
   - IME 安全：组字期间（isComposing / keyCode 229）不处理 Enter / 方向键；
   - Esc 只关闭菜单，绝不清空草稿；异步读取 Skill 用请求序号丢弃过期结果。
   内置命令只改界面设置，不发送消息、不调用任何工具。
   ============================================================ */
(function (global) {
  "use strict";

  const ns = (global.NyaWorkbench = global.NyaWorkbench || {});

  const BUILTINS = Object.freeze([
    Object.freeze({ name: "model", usage: "/model [名称]", description: "打开模型选择；带名称时切换到唯一匹配的模型" }),
    Object.freeze({ name: "effort", usage: "/effort [档位]", description: "调整思考强度，如 /effort high；不带档位时打开强度面板" }),
    Object.freeze({ name: "fast", usage: "/fast [on|off]", description: "GPT Fast 优先处理；不带参数时切换开关" }),
    Object.freeze({ name: "fold", usage: "/fold", description: "打开上下文折叠面板" }),
  ]);

  /* 草稿 → { token, query, hasArgs, rest }；不是命令形态时返回 null。 */
  function parse(value) {
    const text = String(value == null ? "" : value);
    const m = /^\/([^\s/]*)(?:(\s+)([\s\S]*))?$/.exec(text);
    if (!m) return null;
    return {
      token: m[1],
      query: m[1].toLowerCase(),
      hasArgs: m[2] !== undefined,
      rest: m[3] === undefined ? "" : m[3],
    };
  }

  function skillName(skill) {
    return String((skill && skill.name) || "");
  }

  /* 前缀筛选（不区分大小写）：命令在前，Skill 在后，均保持原有顺序。 */
  function suggestions(query, skills) {
    const q = String(query || "").toLowerCase();
    const items = [];
    BUILTINS.forEach((cmd) => {
      if (cmd.name.startsWith(q)) {
        items.push({ kind: "command", name: cmd.name, usage: cmd.usage, description: cmd.description });
      }
    });
    (Array.isArray(skills) ? skills : []).forEach((skill) => {
      const name = skillName(skill);
      if (name && name.toLowerCase().startsWith(q)) {
        items.push({ kind: "skill", name, description: (skill && skill.description) || "", skill });
      }
    });
    return items;
  }

  /* 完整命令解析（Enter 发送时）：内置命令优先，其次精确匹配的 Skill；未知返回 null（按普通文本发送）。 */
  function resolve(value, skills) {
    const p = parse(value);
    if (!p || !p.token) return null;
    const lower = p.token.toLowerCase();
    const cmd = BUILTINS.find((item) => item.name === lower);
    if (cmd) return { kind: "command", name: cmd.name, args: p.rest.trim() };
    const list = Array.isArray(skills) ? skills : [];
    const skill = list.find((item) => skillName(item) === p.token)
      || list.find((item) => skillName(item).toLowerCase() === lower);
    if (skill) return { kind: "skill", name: skillName(skill), skill, rest: p.rest };
    return null;
  }

  /* /fast 参数：'' → toggle；on/off（及中文别名）→ 显式值；其他 → error。 */
  function fastArgument(args) {
    const v = String(args || "").trim().toLowerCase();
    if (!v) return { mode: "toggle" };
    if (["on", "true", "1", "开", "开启"].includes(v)) return { mode: "set", value: true };
    if (["off", "false", "0", "关", "关闭"].includes(v)) return { mode: "set", value: false };
    return { mode: "error", message: "用法：/fast [on|off]" };
  }

  /* /effort 参数 → 档位 key；steps 为 [{key, name}]，aliases 为旧键别名。 */
  function effortArgument(args, steps, aliases) {
    const v = String(args || "").trim().toLowerCase();
    if (!v) return { mode: "open" };
    const alias = aliases && aliases[v];
    const list = Array.isArray(steps) ? steps : [];
    const hit = list.find((s) => s.key === (alias || v)) || list.find((s) => String(s.name || "").toLowerCase() === v);
    if (hit) return { mode: "set", key: hit.key };
    return { mode: "error", message: "未知档位：" + args + "。可用：" + list.map((s) => s.key).join(" / ") };
  }

  /* /model 参数 → 模型；精确（id / 显示名）优先，其次唯一包含匹配。 */
  function modelArgument(args, models) {
    const v = String(args || "").trim().toLowerCase();
    if (!v) return { mode: "open" };
    const list = Array.isArray(models) ? models : [];
    const exact = list.filter((m) => String(m.id).toLowerCase() === v
      || String(m.display_name || "").toLowerCase() === v);
    if (exact.length === 1) return { mode: "set", model: exact[0] };
    const partial = list.filter((m) => String(m.id).toLowerCase().includes(v)
      || String(m.display_name || "").toLowerCase().includes(v));
    if (partial.length === 1) return { mode: "set", model: partial[0] };
    return { mode: "open", message: partial.length ? "有 " + partial.length + " 个模型匹配，请在列表中选择" : "没有匹配的模型：" + args };
  }

  function isComposing(event) {
    return !!(event && (event.isComposing || event.keyCode === 229));
  }

  /* ---- 菜单控制器（DOM） ----
     opts: { input, menu, el, loadSkills(): Promise<skills>, onChoose(item, parsed), isDisabled() } */
  function createController(opts) {
    const { input, menu, el } = opts;
    let items = [];
    let activeIndex = 0;
    let skills = null;          // null = 尚未读取
    let loading = null;         // 进行中的读取 Promise
    let requestSeq = 0;
    let loadError = "";
    let composing = false;

    function isOpen() { return !menu.hidden; }

    function close() {
      menu.hidden = true;
      menu.textContent = "";
      items = [];
      activeIndex = 0;
      input.removeAttribute("aria-activedescendant");
    }

    function head() {
      const node = el("div", "skill-slash-head");
      node.setAttribute("aria-hidden", "true");
      node.append(
        el("span", "skill-slash-title", "命令与 Skill"),
        el("span", "skill-slash-hint", "↑↓ 选择 · Enter 确认 · Esc 关闭"),
      );
      return node;
    }

    function render() {
      menu.textContent = "";
      menu.appendChild(head());
      if (loading && !skills) {
        menu.appendChild(el("div", "skill-slash-empty is-loading", "正在读取 Skills…"));
      } else if (loadError && !skills) {
        menu.appendChild(el("div", "skill-slash-empty is-error", "读取 Skill 失败：" + loadError));
      }
      if (!items.length && !(loading && !skills)) {
        menu.appendChild(el("div", "skill-slash-empty", "没有匹配的命令或 Skill；Enter 将按普通文本发送"));
      }
      items.forEach((item, index) => {
        const option = el("button", "skill-slash-option" + (item.kind === "command" ? " is-command" : "")
          + (index === activeIndex ? " is-active" : ""));
        option.type = "button";
        option.id = "slashOption" + index;
        option.setAttribute("role", "option");
        option.setAttribute("aria-selected", String(index === activeIndex));
        option.title = item.kind === "command" ? item.usage : item.name;
        option.append(
          el("strong", null, item.kind === "command" ? item.usage : "/" + item.name),
          el("span", null, item.description || (item.kind === "skill" ? "暂无描述" : "")),
        );
        option.addEventListener("mousedown", (event) => event.preventDefault());
        option.addEventListener("click", () => choose(index));
        menu.appendChild(option);
      });
      menu.hidden = false;
      if (items.length) {
        input.setAttribute("aria-activedescendant", "slashOption" + activeIndex);
        const current = menu.querySelector(".is-active");
        if (current && current.scrollIntoView) current.scrollIntoView({ block: "nearest" });
      } else {
        input.removeAttribute("aria-activedescendant");
      }
    }

    function ensureSkills(force) {
      if (loading) return loading;
      if (skills && !force) return Promise.resolve(skills);
      const seq = ++requestSeq;
      loadError = "";
      loading = Promise.resolve()
        .then(() => opts.loadSkills())
        .then((list) => {
          if (seq === requestSeq) skills = Array.isArray(list) ? list : [];
          return skills || [];
        })
        .catch((error) => {
          if (seq === requestSeq) loadError = (error && error.message) || "未知错误";
          return skills; // 从未成功读取时为 null：调用方据此拒绝把 “/名称” 当普通文本发送
        })
        .finally(() => {
          if (seq === requestSeq) loading = null;
          // 读取完成时用「当前」草稿重新筛选；期间草稿变化也不会套用过期结果。
          if (seq === requestSeq) update();
        });
      return loading;
    }

    function update() {
      if (composing) return;
      const parsed = parse(input.value);
      if (!parsed || parsed.hasArgs || input.disabled || (opts.isDisabled && opts.isDisabled())) {
        if (isOpen()) close();
        return;
      }
      // 读取失败后不在 update 里自动重试（否则失败→重渲染→再请求会形成循环），
      // 下次重新打开菜单（refresh）才会再读。
      if (!skills && !loading && !loadError) void ensureSkills(false);
      const previous = items[activeIndex];
      items = suggestions(parsed.query, skills || []);
      const keep = previous ? items.findIndex((it) => it.kind === previous.kind && it.name === previous.name) : -1;
      activeIndex = keep >= 0 ? keep : 0;
      render();
    }

    /* 打开菜单时刷新 Skill 列表（已缓存则先用缓存渲染）。 */
    function refresh() {
      void ensureSkills(true);
    }

    function choose(index) {
      const item = items[index];
      const parsed = parse(input.value);
      if (!item || !parsed) return false;
      close();
      opts.onChoose(item, parsed);
      return true;
    }

    /* 返回 true 表示事件已处理（调用方应 preventDefault 并停止后续逻辑）。 */
    function handleKeydown(event) {
      if (!isOpen() || isComposing(event) || composing) return false;
      if (event.key === "ArrowDown" || (event.key === "Tab" && !event.shiftKey)) {
        if (items.length) { activeIndex = (activeIndex + 1) % items.length; render(); }
        return true;
      }
      if (event.key === "ArrowUp" || (event.key === "Tab" && event.shiftKey)) {
        if (items.length) { activeIndex = (activeIndex - 1 + items.length) % items.length; render(); }
        return true;
      }
      if (event.key === "Enter" && !event.shiftKey && !event.ctrlKey && !event.metaKey && !event.altKey) {
        if (!items.length) { close(); return false; } // 无匹配：交给普通发送
        return choose(activeIndex);
      }
      if (event.key === "Escape") {
        close(); // 只关闭菜单，草稿原样保留
        return true;
      }
      return false;
    }

    input.addEventListener("compositionstart", () => { composing = true; });
    input.addEventListener("compositionend", () => { composing = false; update(); });
    input.addEventListener("blur", () => { if (isOpen()) close(); });

    return {
      update, refresh, close, isOpen, handleKeydown, ensureSkills,
      get skills() { return skills; },
      get loadError() { return loadError; },
      get composing() { return composing; },
      setSkills(list) { skills = Array.isArray(list) ? list : []; },
    };
  }

  ns.slash = Object.freeze({
    BUILTINS, parse, suggestions, resolve, fastArgument, effortArgument, modelArgument,
    isComposing, createController,
  });
})(typeof window !== "undefined" ? window : globalThis);
