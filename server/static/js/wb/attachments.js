/* ============================================================
   NyaWorkbench.attachments —— 输入框附件（本地上传 / 粘贴图片 / 服务器文件）
   - 附件按会话登记（POST /api/conversations/<cid>/attachments），只把服务端
     返回的 ID 随消息发送；ID 只在本会话有效；
   - 草稿附件按会话分别保存在内存：切换会话再回来仍在，不会被静默丢弃；
   - 上传前先按契约上限校验（单文件 20 MiB、单批 50 MiB、每条消息最多 10 个），
     失败明确报错；粘贴时只拦截图片文件，文字照常粘贴。
   ============================================================ */
(function (global) {
  "use strict";

  const ns = (global.NyaWorkbench = global.NyaWorkbench || {});
  const MIB = 1024 * 1024;
  const LIMITS = Object.freeze({ maxFiles: 10, maxFile: 20 * MIB, maxBatch: 50 * MIB, inlineText: 32 * 1024 });

  function sizeLabel(bytes) {
    const n = Number(bytes) || 0;
    if (n < 1024) return n + " B";
    if (n < MIB) return (n / 1024).toFixed(n < 10240 ? 1 : 0) + " KB";
    return (n / MIB).toFixed(1) + " MB";
  }

  /* 上传前校验：files 为 File 数组或 FileList；existing 为当前消息已有附件数。 */
  function validateUploads(files, existing) {
    const list = Array.from(files || []);
    const have = Math.max(0, Number(existing) || 0);
    if (!list.length) return { ok: false, error: "没有可上传的文件" };
    if (have + list.length > LIMITS.maxFiles) {
      return { ok: false, error: "一条消息最多 " + LIMITS.maxFiles + " 个附件（已有 " + have + " 个，本次 " + list.length + " 个）" };
    }
    let total = 0;
    for (const file of list) {
      const size = Number(file && file.size) || 0;
      if (size > LIMITS.maxFile) return { ok: false, error: "「" + ((file && file.name) || "未命名文件") + "」超过 20 MiB" };
      total += size;
    }
    if (total > LIMITS.maxBatch) return { ok: false, error: "本次上传合计 " + sizeLabel(total) + "，超过 50 MiB" };
    return { ok: true, total };
  }

  function validatePaths(paths, existing) {
    const list = Array.from(paths || []).filter((p) => typeof p === "string" && p);
    const have = Math.max(0, Number(existing) || 0);
    if (!list.length) return { ok: false, error: "没有选择文件" };
    if (have + list.length > LIMITS.maxFiles) {
      return { ok: false, error: "一条消息最多 " + LIMITS.maxFiles + " 个附件（已有 " + have + " 个，本次 " + list.length + " 个）" };
    }
    return { ok: true };
  }

  /* 剪贴板里的图片文件（文字不拦截）。 */
  function clipboardImages(event) {
    const data = event && event.clipboardData;
    if (!data) return [];
    const files = [];
    Array.from(data.items || []).forEach((item) => {
      if (item && item.kind === "file" && /^image\//.test(item.type || "")) {
        const file = item.getAsFile && item.getAsFile();
        if (file) files.push(file);
      }
    });
    if (!files.length) {
      Array.from(data.files || []).forEach((file) => { if (/^image\//.test(file.type || "")) files.push(file); });
    }
    return files;
  }

  function attachmentKind(item) {
    if (item.is_image) return "图片";
    if (item.inline) return "文本内联";
    return "路径引用";
  }

  /* opts: { el, container, fetch, announce, canAttach(): {ok, reason}, onChange(), onPreview(item) }
     当前会话由 setConversation(cid) 切换。 */
  function createTray(opts) {
    const { el, container } = opts;
    const drafts = new Map();   // cid → items[]
    const uploads = new Map();  // cid → 进行中的请求数
    let cid = null;
    let error = "";

    const list = () => (cid && drafts.get(cid)) || [];
    const uploading = (id) => (uploads.get(id) || 0) > 0;

    function changed() {
      render();
      if (typeof opts.onChange === "function") opts.onChange();
    }

    function setError(message) {
      error = message || "";
      render();
      if (message && typeof opts.announce === "function") opts.announce(message);
    }

    function render() {
      container.textContent = "";
      const items = list();
      items.forEach((item) => {
        const chip = el("div", "attach-chip" + (item.is_image ? " is-image" : ""));
        chip.setAttribute("role", "group");
        chip.setAttribute("aria-label", "附件 " + item.name);
        const main = el("button", "attach-chip-main");
        main.type = "button";
        main.title = (item.path || item.name) + " · " + sizeLabel(item.size) + " · " + attachmentKind(item);
        if (item.is_image && item.preview_url) {
          const thumb = el("img", "attach-chip-thumb");
          thumb.alt = "";
          thumb.loading = "lazy";
          thumb.decoding = "async";
          thumb.src = item.preview_url;
          thumb.addEventListener("error", () => thumb.remove(), { once: true });
          main.appendChild(thumb);
        } else {
          const glyph = el("span", "attach-chip-glyph", item.inline ? "≡" : "⧉");
          glyph.setAttribute("aria-hidden", "true");
          main.appendChild(glyph);
        }
        main.appendChild(el("span", "attach-chip-name", item.name));
        main.appendChild(el("span", "attach-chip-meta", sizeLabel(item.size)));
        main.setAttribute("aria-label", "预览附件 " + item.name);
        main.addEventListener("click", () => { if (typeof opts.onPreview === "function") opts.onPreview(item); });
        const remove = el("button", "attach-chip-remove", "×");
        remove.type = "button";
        remove.setAttribute("aria-label", "移除附件 " + item.name);
        remove.addEventListener("click", () => removeItem(item.id));
        chip.append(main, remove);
        container.appendChild(chip);
      });
      if (cid && uploading(cid)) {
        const pending = el("div", "attach-chip is-pending");
        pending.setAttribute("role", "status");
        pending.appendChild(el("span", "attach-chip-spinner"));
        pending.appendChild(el("span", "attach-chip-name", "正在登记附件…"));
        container.appendChild(pending);
      }
      if (error) {
        const alert = el("div", "attach-error");
        alert.setAttribute("role", "alert");
        alert.appendChild(el("span", null, error));
        const dismiss = el("button", "attach-error-close", "×");
        dismiss.type = "button";
        dismiss.setAttribute("aria-label", "关闭附件错误提示");
        dismiss.addEventListener("click", () => setError(""));
        alert.appendChild(dismiss);
        container.appendChild(alert);
      }
      container.hidden = !container.childElementCount;
    }

    async function post(target, body, headers) {
      const resp = await opts.fetch("/api/conversations/" + encodeURIComponent(target) + "/attachments", {
        method: "POST", body, headers,
      });
      let data = null;
      try { data = await resp.json(); } catch (_) { /* 非 JSON 错误体 */ }
      if (!resp.ok) throw new Error((data && data.error) || ("附件登记失败（HTTP " + resp.status + "）"));
      return Array.isArray(data && data.attachments) ? data.attachments : [];
    }

    /* 请求期间切换会话：结果仍记到发起时的会话草稿，不会挂到别的会话上。 */
    async function register(build) {
      const target = cid;
      const gate = opts.canAttach ? opts.canAttach() : { ok: true };
      if (!target || !gate.ok) {
        const reason = (gate && gate.reason) || "请先进入一个会话再添加附件";
        setError(reason);
        throw new Error(reason);
      }
      uploads.set(target, (uploads.get(target) || 0) + 1);
      error = "";
      changed();
      try {
        const added = await post(target, ...build());
        const items = drafts.get(target) || [];
        const known = new Set(items.map((item) => item.id));
        added.forEach((item) => { if (item && item.id && !known.has(item.id)) items.push(item); });
        drafts.set(target, items);
        if (typeof opts.announce === "function") opts.announce("已添加 " + added.length + " 个附件");
        return added;
      } catch (err) {
        if (target === cid) error = err.message || "附件登记失败";
        throw err;
      } finally {
        uploads.set(target, Math.max(0, (uploads.get(target) || 1) - 1));
        if (target === cid) changed();
      }
    }

    function uploadFiles(files) {
      const check = validateUploads(files, list().length);
      if (!check.ok) { setError(check.error); return Promise.resolve([]); }
      return register(() => {
        const form = new global.FormData();
        Array.from(files).forEach((file) => form.append("files", file, file.name || "image.png"));
        return [form, undefined];
      }).catch(() => []);
    }

    /* 供服务器文件选择器调用：失败时抛出，让选择器就地显示原因。 */
    function registerPaths(paths) {
      const check = validatePaths(paths, list().length);
      if (!check.ok) return Promise.reject(new Error(check.error));
      return register(() => [JSON.stringify({ paths: Array.from(paths) }), { "Content-Type": "application/json" }]);
    }

    function removeItem(id) {
      if (!cid) return;
      drafts.set(cid, list().filter((item) => item.id !== id));
      changed();
    }

    function handlePaste(event) {
      const images = clipboardImages(event);
      if (!images.length) return false;
      // 不阻止默认粘贴：同时带文字时文字照常进入输入框，图片另行上传。
      void uploadFiles(images);
      return true;
    }

    return {
      LIMITS,
      setConversation(next) { cid = next || null; error = ""; render(); },
      items: () => list().slice(),
      ids: () => list().map((item) => item.id),
      isUploading: () => !!cid && uploading(cid),
      count: () => list().length,
      /* 发送时取出（发送被拒时用 restore 放回）。 */
      take() {
        const items = list().slice();
        if (cid) drafts.set(cid, []);
        changed();
        return items;
      },
      restore(target, items) {
        if (!target || !Array.isArray(items) || !items.length) return;
        const current = drafts.get(target) || [];
        const known = new Set(current.map((item) => item.id));
        drafts.set(target, items.filter((item) => !known.has(item.id)).concat(current).slice(0, LIMITS.maxFiles));
        if (target === cid) changed();
      },
      uploadFiles,
      registerPaths,
      removeItem,
      handlePaste,
      setError,
      render,
      reset() { drafts.clear(); uploads.clear(); error = ""; render(); },
    };
  }

  /* 附件预览：图片显示大图（经授权预览接口），其他文件显示登记信息。 */
  function openPreview(opts) {
    const { el, item } = opts;
    const doc = global.document;
    const previous = doc.activeElement;
    const overlay = el("div", "sheet-overlay attach-preview-overlay");
    const panel = el("section", "sheet-panel attach-preview");
    panel.setAttribute("role", "dialog");
    panel.setAttribute("aria-modal", "true");
    panel.setAttribute("aria-label", "附件预览：" + item.name);
    panel.appendChild(el("h3", "sheet-title", item.name));
    if (item.is_image && item.preview_url) {
      const img = el("img", "attach-preview-image");
      img.alt = item.name;
      img.src = item.preview_url;
      panel.appendChild(img);
    }
    const dl = el("dl", "attach-preview-meta");
    const row = (k, v) => { dl.appendChild(el("dt", null, k)); dl.appendChild(el("dd", null, v)); };
    row("路径", item.path || "—");
    row("大小", sizeLabel(item.size));
    row("类型", item.mime || "—");
    row("发送方式", item.is_image ? "作为图片输入（需视觉模型）"
      : item.inline ? "UTF-8 文本 ≤ 32 KiB，正文内联发送" : "只发送文件路径，模型按需读取");
    panel.appendChild(dl);
    const close = el("button", "sheet-cancel", "关闭");
    close.type = "button";
    panel.appendChild(close);
    overlay.appendChild(panel);

    function done() {
      doc.removeEventListener("keydown", onKey);
      overlay.remove();
      if (previous && previous.isConnected) previous.focus();
    }
    function onKey(event) { if (event.key === "Escape") { event.preventDefault(); done(); } }
    close.addEventListener("click", done);
    overlay.addEventListener("click", (event) => { if (event.target === overlay) done(); });
    doc.addEventListener("keydown", onKey);
    doc.body.appendChild(overlay);
    void overlay.offsetWidth;
    overlay.classList.add("visible");
    close.focus();
    return { close: done };
  }

  ns.attachments = Object.freeze({
    LIMITS, sizeLabel, validateUploads, validatePaths, clipboardImages, attachmentKind, createTray, openPreview,
  });
})(typeof window !== "undefined" ? window : globalThis);
