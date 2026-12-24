/* 浏览器本地排版；所有控件均不参与宿主表单序列化。 */
(() => {
  'use strict';
  const roles = { display: '标题', body: '正文', mono: '等宽' };
  const families = ['system-ui', 'sans-serif', 'serif', 'monospace', 'ui-monospace',
    'Microsoft YaHei', 'PingFang SC', 'Noto Sans SC', 'SimSun', 'Songti SC', 'KaiTi',
    'Segoe UI', 'Arial', 'Cascadia Code', 'Consolas', 'Menlo', 'JetBrains Mono'];
  const heights = ['', '1.3', '1.4', '1.5', '1.6', '1.7', '1.8', '1.9', '2', '2.2'];
  const initial = { display: '', body: '', mono: '', height: '' };
  const MB = 1024 * 1024;
  const signatures = { woff2: 'wOF2', woff: 'wOFF', ttf: '\x00\x01\x00\x00', otf: 'OTTO' };
  const canLoad = !!(window.FontFace && document.fonts);
  const validName = s => !!s.trim() && s.length <= 100 && !/[\x00-\x1f\x7f]/.test(s);
  const quote = s => '"' + s.replace(/["\\]/g, '\\$&') + '"';
  let serial = 0;

  function openDatabase() {
    return new Promise((resolve, reject) => {
      const request = indexedDB.open('nyali-local-typography', 1);
      let blocked = false;
      request.onupgradeneeded = () => {
        request.result.createObjectStore('settings');
        request.result.createObjectStore('files');
      };
      request.onblocked = () => { blocked = true; reject(new Error('请关闭其他设置页并刷新。')); };
      request.onerror = () => reject(request.error);
      request.onsuccess = () => {
        const db = request.result;
        if (blocked) return db.close();
        db.onversionchange = () => db.close();
        resolve(db);
      };
    });
  }

  // 同一事务检查版本并提交增删，避免旧标签页覆盖其他页面刚保存的选择。
  function transaction(db, update) {
    return new Promise((resolve, reject) => {
      const tx = db.transaction(['settings', 'files'], update ? 'readwrite' : 'readonly');
      const settings = tx.objectStore('settings'), files = tx.objectStore('files');
      const current = settings.get('current');
      const records = update ? null : files.getAll();
      let failure;
      tx.onabort = () => reject(failure || tx.error || new Error('本机存储事务中止'));
      tx.oncomplete = () => resolve([current.result, records?.result]);
      if (update) current.onsuccess = () => {
        try { update(current.result?.version ?? 0, settings, files); }
        catch (error) { failure = error; tx.abort(); }
      };
    });
  }

  function inspect(name, bytes) {
    const ext = name.split('.').pop().toLowerCase();
    const sig = String.fromCharCode(...new Uint8Array(bytes, 0, Math.min(4, bytes.byteLength)));
    if (bytes.byteLength < 12 || bytes.byteLength > 20 * MB ||
        !(sig === signatures[ext] || (ext === 'ttf' && sig === 'true'))) {
      throw new Error('字体大小或文件签名不正确，请选择匹配的 WOFF2、WOFF、TTF 或 OTF 文件。');
    }
    if (ext.startsWith('woff') && new DataView(bytes).getUint32(8) > 64 * MB) {
      throw new Error('字体解压后超过 64 MiB。');
    }
  }

  async function decode(record) {
    inspect(record.name, record.bytes);
    try {
      const face = new FontFace('NyaliLocal' + record.id, record.bytes);
      await face.load();
      document.fonts.add(face);
      return { ...record, face };
    } catch { throw new Error('浏览器无法解析此字体，请检查文件或更换格式。'); }
  }

  window.installLocalTypography = (container, changed) => {
    const prefix = 'ny-font-' + (++serial) + '-';
    const controls = [], rows = {};
    let db, version = 0, saved = { ...initial }, draft = { ...initial };
    let stored = new Map(), library = new Map(), working = true, disabled = false;
    const dirty = () => Object.keys(initial).some(k => saved[k] !== draft[k]) ||
      stored.size !== library.size || [...library.keys()].some(id => !stored.has(id));
    const used = (state, id) => Object.keys(roles).some(k => state[k] === id);
    const locked = () => working || disabled || !db;
    const notice = (text, error = false) => {
      status.textContent = text;
      status.classList.toggle('is-error', error);
    };
    function element(parent, tag, cls, text) {
      const node = document.createElement(tag);
      if (cls) node.className = cls;
      if (text) node.textContent = text;
      parent.append(node);
      return node;
    }
    function field(parent, key, label, tag = 'select') {
      const caption = element(parent, 'label', '', label);
      const node = element(parent, tag);
      caption.htmlFor = node.id = prefix + key;
      node.dataset.font = key;
      controls.push(node);
      return node;
    }
    function button(key, text) {
      const node = element(panel, 'button', '', text);
      node.type = 'button'; node.dataset.font = key;
      controls.push(node);
      return node;
    }
    function apply() {
      const style = document.documentElement.style;
      for (const key of Object.keys(roles)) {
        const value = draft[key], prop = '--font-' + key;
        const fallback = key === 'mono' ? 'ui-monospace, Consolas, monospace' : 'system-ui, sans-serif';
        let family = '';
        if (library.get(value)?.face) family = 'NyaliLocal' + value;
        else if (value.startsWith('custom:') && validName(value.slice(7))) family = quote(value.slice(7).trim());
        else if (families.includes(value)) family = families.indexOf(value) < 5 ? value : quote(value);
        if (family) style.setProperty(prop, family + ', ' + fallback);
        else style.removeProperty(prop);
      }
      if (draft.height) style.setProperty('--ny-line-height', draft.height);
      else style.removeProperty('--ny-line-height');
    }
    function edit(key, value) {
      if (locked() || draft[key] === value) return;
      draft[key] = value;
      sync(); apply();
      notice(value.startsWith('custom:') ? '请输入已安装字体的家族名称；缺字或未安装时使用系统字体。' : '');
      changed();
    }
    container.replaceChildren();
    for (const [key, title] of Object.entries(roles)) {
      const row = element(container, 'div', 'ny-font-row');
      const select = field(row, key, title + '字体');
      select.add(new Option('跟随主题', ''));
      for (const family of families) select.add(new Option(family, family));
      select.add(new Option('手动输入已安装字体…', 'custom'));
      const group = element(select, 'optgroup'); group.label = '本机导入';
      const input = element(row, 'input'); input.type = 'text'; input.maxLength = 100;
      input.placeholder = '已安装的字体名称'; input.autocomplete = 'off';
      input.dataset.font = key + '-name'; input.setAttribute('aria-label', title + '字体名称');
      controls.push(input);
      rows[key] = { select, input, group };
      select.onchange = () => {
        edit(key, select.value === 'custom' ? 'custom:' + input.value : select.value);
        if (!input.hidden) input.focus();
      };
      input.oninput = () => edit(key, 'custom:' + input.value);
    }
    const height = field(element(container, 'div', 'ny-font-row'), 'height', '正文行高');
    heights.forEach(v => height.add(new Option(v ? v + ' 倍' : '跟随主题', v)));
    height.onchange = () => edit('height', height.value);
    const panel = element(container, 'div', 'ny-font-library');
    const picker = element(panel, 'input'); picker.type = 'file'; picker.hidden = true;
    picker.accept = '.woff2,.woff,.ttf,.otf'; picker.dataset.font = 'file';
    picker.setAttribute('aria-label', '选择本机字体文件'); controls.push(picker);
    const add = button('import', '导入字体');
    add.onclick = () => picker.click();
    const manage = field(panel, 'library', '本机字体库');
    const remove = button('delete', '移除字体');
    element(container, 'p', 'ny-font-help', '仅保存在此浏览器，不上传。支持 WOFF2、WOFF、TTF、OTF，单个最多 20 MiB，合计 48 MiB。导入和移除均需保存。');
    const status = element(container, 'p', 'ny-font-status'); status.setAttribute('role', 'status');

    function sync() {
      controls.forEach(node => { node.disabled = locked(); });
      for (const [key, { select, input }] of Object.entries(rows)) {
        const custom = draft[key].startsWith('custom:');
        select.value = custom ? 'custom' : draft[key];
        input.hidden = !custom;
        input.disabled = locked() || !custom;
        if (custom && input.value !== draft[key].slice(7)) input.value = draft[key].slice(7);
        input.setCustomValidity(custom && !validName(input.value) ? '请输入有效的字体名称。' : '');
      }
      height.value = draft.height;
      picker.disabled = add.disabled = locked() || !canLoad;
      manage.disabled = locked() || !library.size;
      const protectedFont = used(saved, manage.value) || used(draft, manage.value);
      remove.disabled = manage.disabled || protectedFont;
      remove.title = protectedFont ? '请先切换引用此字体的设置并保存。' : '';
    }
    function rebuild(selected = manage.value) {
      manage.replaceChildren();
      if (!library.size) manage.add(new Option('暂无导入字体', ''));
      for (const row of Object.values(rows)) row.group.replaceChildren();
      for (const [id, record] of library) {
        const label = record.name + (record.face ? '' : '（无法加载）');
        manage.add(new Option(label, id));
        for (const row of Object.values(rows)) {
          const option = new Option(label, id);
          option.disabled = !record.face;
          row.group.append(option);
        }
      }
      if (library.has(selected)) manage.value = selected;
      sync();
    }
    manage.onchange = () => { sync(); notice(remove.title); };
    remove.onclick = () => {
      const id = manage.value;
      if (locked() || !library.has(id) || used(saved, id) || used(draft, id)) return;
      const { face } = library.get(id);
      if (!stored.has(id) && face) document.fonts.delete(face);
      library.delete(id); rebuild(); notice('已从草稿移除。'); changed();
    };
    function setWorking(value) {
      working = value; sync(); changed();
    }
    picker.onchange = async () => {
      const file = picker.files?.[0]; picker.value = '';
      if (!file || locked() || !canLoad) return;
      if (!file.size || file.size > 20 * MB) return notice('请选择非空且不超过 20 MiB 的字体。', true);
      setWorking(true); notice('正在验证字体…');
      try {
        const bytes = await file.arrayBuffer();
        inspect(file.name, bytes);
        const data = new Uint8Array(bytes);
        // 逐字节精确去重，也适用于不提供 SubtleCrypto 的局域网 HTTP 页面。
        for (const [id, record] of new Map([...stored, ...library])) {
          if (record.bytes.byteLength !== bytes.byteLength) continue;
          const other = new Uint8Array(record.bytes);
          if (!data.every((v, i) => other[i] === v)) continue;
          library.set(id, record); rebuild(id); notice('字体已在库中：' + record.name); return;
        }
        const total = [...library.values()].reduce((n, r) => n + r.bytes.byteLength, bytes.byteLength);
        if (total > 48 * MB || library.size >= 32) throw new Error('字体库最多 32 个文件、合计 48 MiB。');
        const id = 'f' + Array.from(crypto.getRandomValues(new Uint8Array(16)), n => n.toString(16).padStart(2, '0')).join('');
        const record = await decode({ id, name: file.name, bytes });
        library.set(id, record); rebuild(id); notice('验证通过，可在上方选择此字体。');
      } catch (error) { notice('导入失败：' + error.message, true); }
      finally { setWorking(false); }
    };

    function reset(cancel) {
      if (working) return;
      const before = JSON.stringify(draft), wasDirty = dirty();
      if (cancel) {
        for (const [id, record] of library) if (!stored.has(id) && record.face) document.fonts.delete(record.face);
        library = new Map(stored);
      }
      draft = { ...(cancel ? saved : initial) };
      Object.values(rows).forEach(row => { row.input.value = ''; });
      rebuild(); apply();
      if (db) notice('');
      if (cancel ? wasDirty : before !== JSON.stringify(draft)) changed();
    }
    async function save() {
      if (working) throw new Error('本机字体处理中，请稍后再试。');
      if (!dirty()) return;
      for (const key of Object.keys(roles)) {
        if (draft[key].startsWith('custom:') && !validName(draft[key].slice(7))) throw new Error('请输入有效的' + roles[key] + '字体名称。');
      }
      setWorking(true);
      try {
        await transaction(db, (latest, settings, files) => {
          if (latest !== version) throw new Error('其他页面已修改本机字体，请刷新后重新编辑。');
          for (const id of stored.keys()) if (!library.has(id)) files.delete(id);
          for (const [id, { name, bytes }] of library) if (!stored.has(id)) files.put({ id, name, bytes }, id);
          settings.put({ version: version + 1, values: draft }, 'current');
        });
        version++;
        for (const [id, record] of stored) if (!library.has(id) && record.face) document.fonts.delete(record.face);
        stored = new Map(library); saved = { ...draft }; notice('已保存到此浏览器。');
      } catch (error) {
        const reason = error.name === 'QuotaExceededError' ? '浏览器可用空间不足。' : error.message;
        notice('本机排版保存失败：' + reason, true); throw new Error(status.textContent);
      } finally { setWorking(false); }
    }
    async function load() {
      sync(); notice('正在读取本机排版…');
      try {
        db = await openDatabase();
        const [current, records] = await transaction(db);
        version = current?.version ?? 0;
        let broken = false;
        for (const record of records) {
          if (!/^f[0-9a-f]{32}$/.test(record.id)) continue;
          try { stored.set(record.id, await decode(record)); }
          catch { stored.set(record.id, record); broken = true; }
        }
        library = new Map(stored);
        for (const key of Object.keys(roles)) {
          const v = current?.values?.[key];
          if (typeof v === 'string' && (families.includes(v) || library.has(v) ||
              (v.startsWith('custom:') && validName(v.slice(7))))) saved[key] = v;
        }
        if (heights.includes(current?.values?.height)) saved.height = current.values.height;
        draft = { ...saved }; rebuild(); apply();
        if (!canLoad) notice('此浏览器不支持导入字体。', true);
        else notice(broken ? '部分字体无法加载，已回退到主题字体。' : '', broken);
      } catch {
        db?.close(); db = null;
        notice('无法读取本机排版，请检查浏览器的 IndexedDB 权限并刷新。', true);
      } finally { setWorking(false); }
    }
    load();
    return { dirty, busy: () => working, apply, disable(value) { disabled = !!value; sync(); },
      cancel: () => reset(true), defaults: () => reset(false), save };
  };
})();
