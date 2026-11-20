/* ============================================================
   NyaWorkbench.files —— 网页文件浏览器（工作目录选择 / 服务器文件附件共用）
   - mode "dirs"：GET /api/directories（只列文件夹），选择当前文件夹；
   - mode "files"：GET /api/files（文件夹 + 文件），可多选文件（跨目录保留）。
   只读枚举，不创建 / 修改 / 删除任何路径；地址栏只接受服务端认可的绝对路径。
   DOM 沿用 .cwd-browser-* 的既有样式。
   ============================================================ */
(function (global) {
  "use strict";

  const ns = (global.NyaWorkbench = global.NyaWorkbench || {});
  let serial = 0;

  function pathLabel(path) {
    const normalized = String(path || "").replace(/[\\/]+$/, "");
    if (!normalized || /^[A-Za-z]:$/.test(normalized)) return path || "此电脑";
    return normalized.slice(Math.max(normalized.lastIndexOf("\\"), normalized.lastIndexOf("/")) + 1) || path;
  }

  function sizeLabel(bytes) {
    const n = Number(bytes) || 0;
    if (n < 1024) return n + " B";
    if (n < 1024 * 1024) return (n / 1024).toFixed(n < 10240 ? 1 : 0) + " KB";
    return (n / (1024 * 1024)).toFixed(1) + " MB";
  }

  /* 统一两种接口的条目：dirs 返回 directories，files 返回 entries。 */
  function normalizeListing(data, mode) {
    const raw = mode === "files" ? data.entries : data.directories;
    const entries = (Array.isArray(raw) ? raw : []).map((item) => ({
      name: String(item.name || item.path || ""),
      path: String(item.path || ""),
      isDir: mode === "files" ? !!item.is_dir : true,
      size: Number(item.size) || 0,
    })).filter((item) => item.path);
    return {
      path: String(data.path || ""),
      parent: String(data.parent || ""),
      roots: Array.isArray(data.roots) ? data.roots : [],
      entries,
    };
  }

  /* opts: { el, fetchJson(url): Promise<data>, mode, places: [{label, path, glyph, disabled}],
             maxSelect, onState({path, parent, selected:[paths]}) } */
  function createBrowser(opts) {
    const { el } = opts;
    const mode = opts.mode === "files" ? "files" : "dirs";
    const maxSelect = Math.max(1, Number(opts.maxSelect) || 10);
    const titleId = "fileBrowserTitle" + (++serial);
    const selected = new Map(); // path → {name, size}
    let request = 0;
    let current = { path: "", parent: "" };

    const root = el("div", "cwd-browser" + (mode === "files" ? " is-files" : ""));
    const places = el("aside", "cwd-browser-places");
    places.appendChild(el("span", "cwd-picker-kicker", "PLACES"));
    places.appendChild(el("h3", "cwd-browser-places-title", "快速位置"));
    const placeList = el("div", "cwd-browser-place-list");
    places.appendChild(placeList);
    const rootsTitle = el("h4", "cwd-browser-roots-title", "磁盘");
    places.appendChild(rootsTitle);
    const rootsList = el("div", "cwd-browser-root-list");
    places.appendChild(rootsList);

    function placeButton(label, path, glyph, disabled) {
      const button = el("button", "cwd-browser-place");
      button.type = "button";
      button.disabled = !!disabled;
      button.appendChild(el("span", "cwd-browser-place-glyph", glyph || "▱"));
      button.appendChild(el("span", "", label));
      if (!disabled) button.addEventListener("click", () => load(path));
      return button;
    }
    placeList.appendChild(placeButton("此电脑", "", "◇", false));
    (opts.places || []).forEach((p) => placeList.appendChild(placeButton(p.label, p.path, p.glyph, p.disabled || !p.path)));

    const main = el("section", "cwd-browser-main");
    const head = el("header", "cwd-browser-head");
    const heading = el("div", "cwd-browser-heading");
    heading.appendChild(el("span", "cwd-picker-kicker", mode === "files" ? "FILE BROWSER" : "FOLDER BROWSER"));
    const title = el("h3", "cwd-browser-title", mode === "files" ? "选择文件" : "选择文件夹");
    title.id = titleId;
    heading.appendChild(title);
    head.appendChild(heading);
    const meta = el("span", "cwd-browser-meta", mode === "files" ? "文件与文件夹" : "只显示文件夹");
    head.appendChild(meta);
    main.appendChild(head);

    const address = el("form", "cwd-browser-address");
    const upBtn = el("button", "cwd-browser-up", "↑");
    upBtn.type = "button";
    upBtn.setAttribute("aria-label", "返回上一级目录");
    upBtn.disabled = true;
    upBtn.addEventListener("click", () => { if (current.parent) load(current.parent); });
    const addressInput = el("input", "cwd-browser-address-input");
    addressInput.type = "text";
    addressInput.autocomplete = "off";
    addressInput.spellcheck = false;
    addressInput.setAttribute("aria-label", mode === "files" ? "文件夹绝对路径" : "文件夹绝对路径");
    const goBtn = el("button", "cwd-browser-go", "前往");
    goBtn.type = "submit";
    address.append(upBtn, addressInput, goBtn);
    address.addEventListener("submit", (event) => {
      event.preventDefault();
      load(addressInput.value.trim());
    });
    main.appendChild(address);

    const status = el("div", "cwd-browser-status", "读取目录中……");
    status.setAttribute("role", "status");
    status.setAttribute("aria-live", "polite");
    const list = el("div", "cwd-browser-folders");
    list.setAttribute("aria-label", mode === "files" ? "当前目录中的文件与文件夹" : "当前目录中的文件夹");
    main.append(status, list);
    root.append(places, main);

    function emit() {
      if (typeof opts.onState === "function") {
        opts.onState({ path: current.path, parent: current.parent, selected: Array.from(selected.keys()) });
      }
      if (mode === "files") {
        meta.textContent = selected.size ? "已选 " + selected.size + " / " + maxSelect + " 个文件" : "可多选，最多 " + maxSelect + " 个";
      }
    }

    function toggleFile(entry, button) {
      if (selected.has(entry.path)) selected.delete(entry.path);
      else {
        if (selected.size >= maxSelect) {
          status.hidden = false;
          status.classList.add("is-error");
          status.textContent = "一次最多选择 " + maxSelect + " 个文件";
          return;
        }
        selected.set(entry.path, { name: entry.name, size: entry.size });
      }
      button.setAttribute("aria-pressed", String(selected.has(entry.path)));
      button.classList.toggle("is-selected", selected.has(entry.path));
      status.classList.remove("is-error");
      status.hidden = true;
      emit();
    }

    function renderEntries(entries) {
      list.textContent = "";
      if (!entries.length) {
        const empty = el("div", "cwd-browser-empty");
        empty.appendChild(el("strong", "", current.path ? (mode === "files" ? "这个文件夹是空的" : "这个文件夹里没有子目录") : "没有可用的磁盘"));
        empty.appendChild(el("p", "", current.path ? (mode === "files" ? "换一个文件夹看看。" : "可以直接选择当前文件夹。") : "请在路径栏输入一个绝对目录。"));
        list.appendChild(empty);
        return;
      }
      entries.forEach((entry) => {
        const button = el("button", "cwd-browser-folder" + (entry.isDir ? "" : " is-file"));
        button.type = "button";
        button.title = entry.path;
        const glyph = el("span", entry.isDir ? "cwd-browser-folder-glyph" : "cwd-browser-file-glyph");
        glyph.setAttribute("aria-hidden", "true");
        const info = el("span", "cwd-browser-folder-info");
        info.appendChild(el("span", "cwd-browser-folder-name", entry.name));
        info.appendChild(el("span", "cwd-browser-folder-path", entry.isDir ? entry.path : sizeLabel(entry.size)));
        button.append(glyph, info);
        if (entry.isDir) {
          button.appendChild(el("span", "cwd-browser-folder-arrow", "→"));
          button.addEventListener("click", () => load(entry.path));
        } else {
          button.setAttribute("aria-pressed", String(selected.has(entry.path)));
          button.classList.toggle("is-selected", selected.has(entry.path));
          button.appendChild(el("span", "cwd-browser-file-check", "✓"));
          button.addEventListener("click", () => toggleFile(entry, button));
        }
        list.appendChild(button);
      });
    }

    async function load(path) {
      const seq = ++request;
      list.textContent = "";
      status.hidden = false;
      status.classList.remove("is-error");
      status.textContent = "读取目录中……";
      try {
        const base = mode === "files" ? "/api/files" : "/api/directories";
        const data = await opts.fetchJson(base + (path ? "?path=" + encodeURIComponent(path) : ""));
        if (seq !== request) return;
        const listing = normalizeListing(data || {}, mode);
        current = { path: listing.path, parent: listing.parent };
        addressInput.value = current.path;
        addressInput.placeholder = current.path ? "输入绝对目录路径" : "输入绝对路径，或选择一个磁盘";
        title.textContent = current.path ? pathLabel(current.path) : "此电脑";
        if (mode === "dirs") meta.textContent = listing.entries.length + " 个文件夹";
        upBtn.disabled = !current.parent;
        rootsList.textContent = "";
        listing.roots.forEach((r) => rootsList.appendChild(placeButton(r.name, r.path, "▱", false)));
        rootsTitle.hidden = rootsList.childElementCount === 0;
        renderEntries(listing.entries);
        status.hidden = true;
        emit();
      } catch (error) {
        if (seq !== request) return;
        status.hidden = false;
        status.classList.add("is-error");
        status.textContent = (error && error.message) || "无法读取此目录";
        if (mode === "dirs") meta.textContent = "读取失败";
        emit();
      }
    }

    return {
      root,
      titleId,
      load,
      cancel() { request += 1; },
      focus() { addressInput.focus(); },
      get path() { return current.path; },
      selected() { return Array.from(selected.keys()); },
      selection() { return Array.from(selected, ([path, info]) => ({ path, name: info.name, size: info.size })); },
    };
  }

  /* 服务器文件选择弹窗：opts { el, fetchJson, places, maxSelect, startPath, onConfirm(paths): Promise|void } */
  function openFilePicker(opts) {
    const { el } = opts;
    const doc = global.document;
    const previousFocus = doc.activeElement;
    const reduced = !!(global.matchMedia && global.matchMedia("(prefers-reduced-motion: reduce)").matches);
    const overlay = el("div", "cwd-picker-overlay file-picker-overlay");
    const panel = el("section", "cwd-picker is-browser file-picker");
    panel.setAttribute("role", "dialog");
    panel.setAttribute("aria-modal", "true");
    let closing = false;
    let submitting = false;

    const closeBtn = el("button", "cwd-picker-close", "✕");
    closeBtn.type = "button";
    closeBtn.setAttribute("aria-label", "关闭文件选择器");
    panel.appendChild(closeBtn);

    const foot = el("footer", "cwd-picker-foot");
    const note = el("span", "file-picker-note", "选中的文件按原路径引用，不会重新上传");
    const cancelBtn = el("button", "cwd-picker-btn", "取消");
    cancelBtn.type = "button";
    const okBtn = el("button", "cwd-picker-btn cwd-picker-btn-primary", "添加文件");
    okBtn.type = "button";
    okBtn.disabled = true;

    const browser = createBrowser({
      el, fetchJson: opts.fetchJson, mode: "files", places: opts.places, maxSelect: opts.maxSelect,
      onState(info) {
        okBtn.disabled = submitting || !info.selected.length;
        okBtn.textContent = info.selected.length ? "添加 " + info.selected.length + " 个文件" : "添加文件";
      },
    });
    panel.setAttribute("aria-labelledby", browser.titleId);
    panel.appendChild(browser.root);
    foot.append(note, cancelBtn, okBtn);
    panel.appendChild(foot);

    function finishClose() {
      if (overlay.parentNode) overlay.parentNode.removeChild(overlay);
      if (previousFocus && previousFocus.isConnected) previousFocus.focus();
    }

    function close() {
      if (closing) return;
      closing = true;
      browser.cancel();
      doc.removeEventListener("keydown", onKey);
      overlay.classList.remove("visible");
      if (reduced) finishClose();
      else setTimeout(finishClose, 220);
    }

    function focusable() {
      return Array.from(panel.querySelectorAll("button:not([disabled]), input:not([disabled])"))
        .filter((node) => !node.hidden && node.getClientRects().length > 0);
    }

    function onKey(event) {
      if (event.key === "Escape") {
        event.preventDefault();
        if (!submitting) close();
        return;
      }
      if (event.key !== "Tab") return;
      const items = focusable();
      if (!items.length) return;
      const first = items[0];
      const last = items[items.length - 1];
      if (event.shiftKey && doc.activeElement === first) { event.preventDefault(); last.focus(); }
      else if (!event.shiftKey && doc.activeElement === last) { event.preventDefault(); first.focus(); }
    }

    closeBtn.addEventListener("click", () => { if (!submitting) close(); });
    cancelBtn.addEventListener("click", () => { if (!submitting) close(); });
    okBtn.addEventListener("click", async () => {
      const paths = browser.selected();
      if (!paths.length || submitting) return;
      submitting = true;
      okBtn.disabled = true;
      cancelBtn.disabled = true;
      note.classList.remove("is-error");
      note.textContent = "正在登记附件…";
      try {
        await opts.onConfirm(paths);
        submitting = false;
        close();
      } catch (error) {
        submitting = false;
        cancelBtn.disabled = false;
        okBtn.disabled = false;
        note.classList.add("is-error");
        note.textContent = (error && error.message) || "添加附件失败";
      }
    });

    overlay.appendChild(panel);
    overlay.addEventListener("click", (event) => { if (event.target === overlay && !submitting) close(); });
    doc.addEventListener("keydown", onKey);
    doc.body.appendChild(overlay);
    void overlay.offsetWidth;
    overlay.classList.add("visible");
    browser.load(opts.startPath || "");
    global.requestAnimationFrame(() => browser.focus());
    return { close, browser };
  }

  ns.files = Object.freeze({ pathLabel, sizeLabel, normalizeListing, createBrowser, openFilePicker });
})(typeof window !== "undefined" ? window : globalThis);
