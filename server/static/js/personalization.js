/* 实例级个性化：仅在认证后由 app.js 显式加载。 */
(() => {
  "use strict";
  const form = document.getElementById("personalizationForm");
  const labelsField = form?.querySelector('textarea[name="thinking_labels"]');
  const nameField = form?.querySelector('input[name="brand_name"]');
  const subtitleField = form?.querySelector('input[name="brand_subtitle"]');
  const dataDirField = form?.querySelector('input[name="data_dir"]');
  const brandName = document.querySelector('.brand-name-text');
  const brandSubtitle = document.querySelector('.brand-sub');
  const previewStatus = document.querySelector('.personalization-preview-status');
  const allowed = {
    theme: ["classic", "dark", "neo", "prism", "system"], font_size: ["small", "medium", "large"],
    line_width: ["narrow", "medium", "wide"], density: ["compact", "medium", "spacious"],
    detail: ["concise", "standard", "detailed"]
  };
  const status = document.getElementById("personalizationStatus");
  const saveButton = document.getElementById("personalizationSave");
  const cancelButton = document.getElementById("personalizationCancel");
  const defaultsButton = document.getElementById("personalizationDefaults");
  const retryButton = document.getElementById("personalizationRetry");
  if (!form || !status || !saveButton || !cancelButton || !defaultsButton || !retryButton || !labelsField || !nameField || !subtitleField || !dataDirField || !brandName || !brandSubtitle || !previewStatus) return;
  const themeColor = document.querySelector('meta[name="theme-color"]');
  const defaultThemeColor = themeColor?.content;
  const media = window.matchMedia("(prefers-color-scheme: dark)");
  const splitLabels = text => text.split("\n").map(line => line.trim()).filter(Boolean);
  const validLabels = labels => Array.isArray(labels) && labels.length > 0 && labels.length <= 64 && labels.every(label => typeof label === "string" && label.trim() === label && label && !/[\r\n]/.test(label) && [...label].length <= 160);
  // 与后端 Python str.strip() 使用相同的 Unicode 空白字符。
  const trimBrand = text => text.replace(/^[\u0009-\u000d\u001c-\u0020\u0085\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+|[\u0009-\u000d\u001c-\u0020\u0085\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+$/g, "");
  const validBrand = (value, name) => {
    if (typeof value !== "string" || /[\r\n\v\f\x1c-\x1e\x85\u2028\u2029\ud800-\udfff]/u.test(value)) return false;
    const length = [...(name ? trimBrand(value) : value)].length;
    return name ? length >= 1 && length <= 32 : length <= 80;
  };
  // 与后端 data_dir.is_valid_data_dir 一致：以 "." 开头的单层目录名。
  const validDataDir = value => typeof value === "string" && /^\.[A-Za-z0-9_][A-Za-z0-9_.-]{0,62}$/.test(value) && !value.endsWith(".") && ![".git", ".hg", ".svn"].includes(value.toLowerCase());
  function normalize(value) {
    if (!value || Object.keys(allowed).some(key => !allowed[key].includes(value[key])) || !validLabels(value.thinking_labels) || !validBrand(value.brand_name, true) || !validBrand(value.brand_subtitle, false) || !validDataDir(value.data_dir)) {
      throw new Error("个性化设置响应无效");
    }
    return { ...Object.fromEntries(Object.keys(allowed).map(key => [key, value[key]])), thinking_labels: value.thinking_labels.join("\n"), brand_name: trimBrand(value.brand_name), brand_subtitle: value.brand_subtitle, data_dir: value.data_dir };
  }
  const defaults = Object.freeze(normalize(JSON.parse(form.dataset.defaults)));
  let saved = { ...defaults }, draft = { ...defaults }, loaded = false, busy = false, generation = 0;
  let loadPromise = null, loadFailed = false;
  const keys = Object.keys(defaults);
  const groups = Array.from(form.querySelectorAll("fieldset[data-preference]"));
  let typography;
  const dirty = () => keys.some(key => draft[key] !== saved[key]) || !!typography?.dirty();
  const scroll = form.querySelector('.personalization-content');
  const tabs = document.createElement('div');
  tabs.className = 'ny-pref-tabs';
  tabs.setAttribute('role', 'tablist');
  tabs.setAttribute('aria-label', '个性化分类');
  const pages = [], buttons = [];
  function selectPage(index, focus = false) {
    buttons.forEach((button, i) => {
      button.tabIndex = i === index ? 0 : -1;
      button.setAttribute('aria-selected', String(i === index));
      pages[i].hidden = i !== index;
    });
    scroll.scrollTop = 0;
    if (focus) buttons[index].focus();
  }
  function make(parent, tag, cls, text = '') {
    const node = document.createElement(tag);
    node.className = cls; node.textContent = text; parent.append(node);
    return node;
  }
  const group = key => groups.find(el => el.dataset.preference === key);
  const fontBox = document.createElement('div');
  fontBox.className = 'ny-fonts';
  let titleDemo, subtitleDemo, dirDemo, labelDemo;
  const preview = form.querySelector('#personalizationPreview');
  const reading = preview.querySelector('[aria-labelledby="personalizationReadingTitle"]');
  const processCard = preview.querySelector('[aria-labelledby="personalizationProcessTitle"]');
  [
    ['appearance', '外观与顶栏', ['brand_name', 'brand_subtitle']],
    ['type', '字体与排版', ['font_size', 'line_width']],
    ['chat', '对话展示', ['detail', 'density', 'thinking_labels']],
    ['data', '数据目录', ['data_dir']]
  ].forEach(([id, label, fields], index) => {
    const button = make(tabs, 'button', '', label);
    button.type = 'button'; button.id = 'ny-tab-' + id;
    button.setAttribute('role', 'tab');
    const page = document.createElement('section');
    page.className = 'ny-pref-page'; page.dataset.page = id; page.id = 'ny-page-' + id;
    page.setAttribute('role', 'tabpanel'); page.setAttribute('aria-labelledby', button.id);
    button.setAttribute('aria-controls', page.id);
    buttons.push(button); pages.push(page);
    button.addEventListener('click', () => selectPage(index));
    button.addEventListener('keydown', e => {
      const target = {ArrowRight: index + 1, ArrowLeft: index - 1, Home: 0, End: buttons.length - 1}[e.key];
      if (typeof target !== 'number') return;
      e.preventDefault(); selectPage((target + buttons.length) % buttons.length, true);
    });
    if (id === 'appearance') page.append(group('theme'));
    const controls = make(page, 'div', 'personalization-options-list ny-pref-controls');
    const sample = make(page, 'section', 'personalization-preview ny-pref-sample');
    const heading = make(sample, 'div', 'personalization-preview-heading');
    make(heading, 'h5', '', id === 'data' ? '保存后的写入位置' : '实时预览');
    make(heading, 'span', '', id === 'data' ? '不会移动已有文件' : '仅示例 · 不会发送');
    const card = () => make(sample, 'article', 'personalization-preview-card');
    if (id === 'appearance') {
      const box = card();
      titleDemo = make(box, 'div', 'ny-brand-title');
      subtitleDemo = make(box, 'div', 'ny-brand-sub');
    } else if (id === 'type') {
      make(controls, 'small', 'personalization-field-note', '字体与行高仅保存在此浏览器。字号和阅读宽度由实例共享。');
      controls.append(fontBox);
      sample.id = 'personalizationPreview'; sample.append(reading);
      make(reading, 'pre', 'ny-code-demo', 'def greet(name):\n    return f"你好，{name}！"');
    } else if (id === 'chat') {
      sample.append(processCard);
      const box = card(); make(box, 'h6', '', '等待时的流光文案');
      labelDemo = make(box, 'div', 'ny-label-demo');
    } else {
      const box = card();
      dirDemo = make(box, 'code', 'ny-dir-demo');
      make(box, 'p', '', '新图片、附件、截图和超长结果使用会话工作目录；Skill 使用用户主目录。');
      make(box, 'p', 'personalization-field-note', '这不会更改会话数据库、角色卡或个性化配置的存放位置。');
    }
    controls.append(...fields.map(group));
  });
  scroll.before(tabs); scroll.classList.add('ny-pref-scroll'); scroll.replaceChildren(...pages);
  form.querySelector('.personalization-footer p').textContent = '字体和行高仅本机保存，其他设置由实例共享。';
  selectPage(0);
  form.addEventListener('invalid', event => {
    const first = form.querySelector(':invalid:not(fieldset)');
    const index = pages.indexOf(event.target.closest('.ny-pref-page'));
    if (index >= 0 && (!first || event.target === first)) selectPage(index);
  }, true);
  function initFonts() {
    if (typography || !window.installLocalTypography) return;
    typography = window.installLocalTypography(fontBox, () => {
      render();
      if (loaded && !busy) message(dirty() ? '有未保存的更改。' : '');
    });
    render();
  }
  const resolvedTheme = () => draft.theme === "system" ? (media.matches ? "dark" : "classic") : draft.theme;
  function apply() {
    const root = document.documentElement;
    root.dataset.theme = resolvedTheme();
    if (themeColor) themeColor.content = root.dataset.theme === "prism" ? "#ffffff" : defaultThemeColor;
    root.dataset.fontSize = draft.font_size;
    root.dataset.lineWidth = draft.line_width;
    root.dataset.density = draft.density;
    root.dataset.chatDetail = draft.detail;
    brandName.textContent = trimBrand(draft.brand_name);
    brandSubtitle.textContent = draft.brand_subtitle;
    brandSubtitle.hidden = draft.brand_subtitle === "";
    window.dispatchEvent(new CustomEvent("nyali:personalization", { detail: { theme: resolvedTheme(), detail: draft.detail } }));
  }
  function render() {
    groups.forEach(group => {
      const key = group.dataset.preference;
      group.querySelectorAll('input[type="radio"]').forEach(input => { input.checked = input.value === draft[key]; });
      group.querySelectorAll('select[name], input[type="text"][name]').forEach(input => { if (input.value !== draft[key]) input.value = draft[key]; });
      group.disabled = !loaded || busy;
    });
    if (labelsField.value !== draft.thinking_labels) labelsField.value = draft.thinking_labels;
    const labels = splitLabels(draft.thinking_labels);
    const valid = validLabels(labels);
    labelsField.setCustomValidity(valid ? "" : "请填写 1 至 64 条文案，每条不超过 160 字。");
    nameField.setCustomValidity(validBrand(draft.brand_name, true) ? "" : "标题去除首尾空白后须为 1 至 32 个字符，且不能换行。");
    subtitleField.setCustomValidity(validBrand(draft.brand_subtitle, false) ? "" : "小字最多 80 个字符，且不能换行。");
    dataDirField.setCustomValidity(validDataDir(draft.data_dir) ? "" : "须以 . 开头，共 2 至 64 个字符，只能包含字母、数字、_ . -，不能以 . 结尾，也不能是 .git/.hg/.svn。");
    previewStatus.textContent = labels[0] || defaults.thinking_labels.split("\n")[0];
    labelDemo.textContent = previewStatus.textContent;
    titleDemo.textContent = trimBrand(draft.brand_name) || '请输入标题';
    subtitleDemo.textContent = draft.brand_subtitle;
    subtitleDemo.hidden = !draft.brand_subtitle;
    dirDemo.textContent = validDataDir(draft.data_dir) ? `工作目录/${draft.data_dir}/\n用户主目录/${draft.data_dir}/` : '请检查目录名';
    typography?.disable(!loaded || busy);
    const locked = !loaded || busy || !!typography?.busy();
    saveButton.disabled = cancelButton.disabled = locked || !dirty();
    defaultsButton.disabled = locked;
    retryButton.hidden = !loadFailed;
    retryButton.disabled = busy;
  }
  function message(text, error = false) {
    status.textContent = text;
    status.classList.toggle("is-error", error);
  }
  async function request(options) {
    const response = await window.NyaliAuth.fetch("/api/settings/personalization", options);
    let data = null;
    try { data = await response.json(); } catch (_) { /* 响应格式错误在下方处理 */ }
    if (response.status === 404) throw new Error("当前服务未提供个性化设置接口，请确认前后端版本一致");
    if (!response.ok) throw new Error((data && (data.error || data.message)) || `HTTP ${response.status}`);
    return normalize(data);
  }
  function load() {
    // 已加载时绝不覆盖草稿；并发读取共享同一个请求。
    if (loaded || (busy && !loadPromise)) return Promise.resolve();
    if (loadPromise) return loadPromise;
    const current = ++generation;
    busy = true; loadFailed = false; render(); message("正在读取设置…");
    const pending = (async () => {
      try {
        const value = await request();
        if (current !== generation) return;
        saved = value; draft = { ...saved }; loaded = true; apply(); message("");
      } catch (error) {
        if (current !== generation) return;
        loadFailed = true;
        message(`读取失败：${error?.message || String(error)}，请重试。`, true);
      } finally {
        if (current === generation) { busy = false; loadPromise = null; render(); }
      }
    })();
    loadPromise = pending;
    return pending;
  }
  function reset() {
    typography?.cancel(); selectPage(0);
    ++generation; saved = { ...defaults }; draft = { ...defaults }; loaded = false; busy = false;
    loadPromise = null; loadFailed = false;
    apply(); render(); message("等待读取设置…");
  }
  function cancel() {
    if (busy || typography?.busy()) return false;
    typography?.cancel();
    draft = { ...saved }; apply(); render(); message(""); return true;
  }
  form.addEventListener("input", event => {
    const field = event.target;
    if (!loaded || busy || ![labelsField, nameField, subtitleField, dataDirField].includes(field)) return;
    draft[field.name] = field.value;
    if (field !== labelsField) apply();
    render(); message(dirty() ? "有未保存的更改。" : "");
  });
  form.addEventListener("change", event => {
    const field = event.target;
    const isPreferenceControl = (field.type === "radio" && field.checked) || field.tagName === "SELECT";
    if (!loaded || busy || !isPreferenceControl || !allowed[field.name]?.includes(field.value)) return;
    draft[field.name] = field.value; apply(); render(); message(dirty() ? "有未保存的更改。" : "");
  });
  defaultsButton.addEventListener("click", () => {
    typography?.defaults();
    draft = { ...defaults }; apply(); render(); message(dirty() ? "已预览默认设置，保存后生效。" : "当前已是默认设置。");
  });
  cancelButton.addEventListener("click", cancel);
  retryButton.addEventListener("click", () => { if (!busy && !loaded) load(); });
  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (!loaded || busy || typography?.busy() || !dirty()) return;
    const patch = Object.fromEntries(keys.filter(key => draft[key] !== saved[key]).map(key => [key, draft[key]]));
    if (Object.hasOwn(patch, 'thinking_labels')) patch.thinking_labels = splitLabels(patch.thinking_labels);
    const current = generation;
    busy = true; render(); message("正在保存…");
    let sharedSaved = false;
    try {
      if (Object.keys(patch).length) {
        const value = await request({ method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(patch) });
        if (current !== generation) return;
        saved = value; draft = { ...value }; sharedSaved = true; apply();
      }
      if (typography?.dirty()) await typography.save();
      if (current === generation) message('设置已保存。');
    } catch (error) {
      if (current !== generation) return;
      if (sharedSaved || !Object.keys(patch).length) selectPage(1);
      message(`${sharedSaved ? '共享设置已保存；' : ''}保存失败：${error.message}，未保存部分可重试。`, true);
    } finally {
      if (current === generation) { busy = false; render(); }
    }
  });
  const onSystemChange = () => { if (draft.theme === "system") apply(); };
  if (media.addEventListener) media.addEventListener("change", onSystemChange);
  else if (media.addListener) media.addListener(onSystemChange);
  window.NyaliPersonalization = Object.freeze({
    load, reset, cancel, isDirty: dirty,
    focus: () => {
      (loaded && !busy ? buttons.find(btn => btn.tabIndex === 0) : document.getElementById('settingsTabPersonalization'))?.focus();
    },
    theme: resolvedTheme, detail: () => draft.detail,
    thinkingLabels: () => {
      const labels = splitLabels(draft.thinking_labels);
      return validLabels(labels) ? labels : splitLabels(defaults.thinking_labels);
    },
    isBusy: () => busy || !!typography?.busy()
  });
  apply(); render();
  if (window.installLocalTypography) initFonts();
  else {
    // Older cached HTML may not include the new script yet.
    const loader = document.createElement('script');
    loader.src = new URL('fonts.js?v=1', document.currentScript.src).href;
    loader.onload = initFonts;
    loader.onerror = () => make(fontBox, 'p', 'ny-font-status', '本机字体模块未加载，请刷新后重试。');
    document.head.append(loader);
  }
})();
