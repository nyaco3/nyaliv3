"""Offline Chromium regression. Run: python -B tests/role_editor_browser.py

Requires Playwright and a locally installed Playwright Chromium. No Flask app,
user data, network access, or browser download is needed at test time.
"""

import re
from pathlib import Path

from playwright.sync_api import expect, sync_playwright


SERVER = Path(__file__).resolve().parents[1] / 'server'
STATIC = SERVER / 'static'
FIELDS = ('self_identity', 'capability', 'behavior', 'chat_rules', 'boundaries', 'output_format')


def assets():
    template = (SERVER / 'templates/index.html').read_text(encoding='utf-8')
    start = template.index('<div class="source-dialog"')
    end = template.index('<div class="model-dialog"', start)
    dialog = template[start:template.rindex('</div>', start, end) + len('</div>')]
    paths = re.findall(r'''filename=['"]([^'"]+\.css)['"]''', template[:start])
    assert 'css/style.css' in paths and 'css/mobile.css' in paths, paths
    styles = [(STATIC / path).read_text(encoding='utf-8') for path in paths]
    app = (STATIC / 'js/app.js').read_text(encoding='utf-8')
    start = app.index('const ROLE_PROMPT_FIELDS')
    end = app.index('/* ---------- 权限管理：工具授权', start)
    return dialog, styles, app[start:end]


BOOT = r'''
const $ = sel => document.querySelector(sel);
function el(tag, cls, text) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined) node.textContent = text;
  return node;
}
const state = {convId: 1};
function announce() {}
function renderAgentRail() {}
const dialog = $('#sourceDialog');
dialog.hidden = false;
dialog.classList.add('show');
for (const tab of dialog.querySelectorAll('[data-settings-tab]')) {
  const active = tab.dataset.settingsTab === 'roles';
  tab.classList.toggle('is-active', active);
  tab.setAttribute('aria-selected', String(active));
  tab.tabIndex = active ? 0 : -1;
  document.getElementById(tab.getAttribute('aria-controls')).hidden = !active;
}
const tools = Array.from({length: 36}, (_, i) => {
  const id = i === 35 ? 'read_file' : 'tool_' + String(i).padStart(2, '0');
  return {id, name: id, display_name: '工具 ' + id};
});
const default_flags = {enable_browser: false, enable_visualization: true, needs_cwd: false};
const roles = Array.from({length: 18}, (_, i) => ({
  key: 'editor_' + i, display_name: i === 0 ? '星河审校' : '测试角色 ' + i,
  description: '离线样例描述'.repeat(8), archived: i === 17,
  tools: ['tool_02', 'tool_00'], flags: {...default_flags},
  ...Object.fromEntries(fields.map(k => [k, 'seed:' + k]))
}));
window.writes = [];
window.unexpected = [];
async function sourceRequest(url, opts = {}) {
  const method = opts.method || 'GET';
  const base = '/api/settings/roles';
  if (method === 'GET' && url === base)
    return structuredClone({roles, tools, default_flags, cards_enabled: true});
  if (method === 'GET' && url === '/api/roles') return {roles: {}};
  if (method === 'PUT' && url === base + '/editor_0') {
    const payload = JSON.parse(opts.body);
    window.writes.push(payload);
    Object.assign(roles[0], structuredClone(payload));
    return {key: roles[0].key};
  }
  window.unexpected.push(method + ' ' + url);
  throw Error(window.unexpected.at(-1));
}
'''


def check_layout(page, stage):
    overflow = page.evaluate('''() => {
      const nodes = document.querySelectorAll(
        'html,body,#sourceDialog,.source-dialog-panel,#settingsRolesPanel,#roleEditorForm');
      return [...nodes].filter(n => n.clientWidth && n.scrollWidth > n.clientWidth + 1)
        .map(n => [n.id || n.className || n.tagName, n.clientWidth, n.scrollWidth]);
    }''')
    assert not overflow, (page.viewport_size, stage, overflow)
    save = page.locator('#roleSaveBtn')
    # Trial click uses actual scrolling and hit testing, including sticky overlays.
    save.click(trial=True)
    expect(save).to_be_in_viewport(ratio=0.99)


def exercise(page):
    loc = page.locator
    search = loc('#roleSearch')
    search.fill('星河审校')
    expect(loc('#rolesList .role-item:visible')).to_have_count(1)
    loc('.role-item[data-key="editor_0"]').click()
    search.fill('')
    expect(loc('#rolesList .role-item:visible')).to_have_count(17)
    tabs = loc('.role-tabs button[role=tab]')
    expect(tabs).to_have_count(4)
    tabs.nth(0).click()
    name = loc('#roleDisplayName')
    expect(name).to_have_value('星河审校')
    name.fill('星河草稿')
    expect(loc('#settingsRolesPanel .role-dirty')).to_be_visible()
    check_layout(page, '基本')

    def move(index, key='ArrowRight'):
        page.keyboard.press(key)
        expect(tabs.nth(index)).to_be_focused()
        expect(tabs.nth(index)).to_have_attribute('aria-selected', 'true')
        expect(loc('.role-tabs button[aria-selected=true]')).to_have_count(1)

    tabs.nth(0).focus()
    move(1)
    segments = loc('.role-segments button')
    expect(segments).to_have_count(6)
    prompt = loc('#roleEditorForm textarea:visible')
    drafts = {field: '草稿:' + field for field in FIELDS}
    for i, field in enumerate(FIELDS):
        segments.nth(i).click()
        expect(prompt).to_have_value('seed:' + field)
        prompt.fill(drafts[field])
    check_layout(page, '提示词')
    tabs.nth(1).focus()
    move(2)
    check_layout(page, '工具')
    filt = loc('#roleToolFilter')
    query = loc('#roleToolSearch')
    visible = loc('#roleToolsBox label:visible')
    filt.select_option('all')
    expect(visible).to_have_count(36)
    group = loc('#roleToolCategory')
    group.select_option('文件操作')
    expect(visible).to_have_count(1)
    group.select_option('')
    filt.select_option('on')
    expect(visible).to_have_count(2)
    query.fill('tool_07')
    expect(visible).to_have_count(0)
    filt.select_option('off')
    expect(visible).to_have_count(1)
    visible.click()
    filt.select_option('on')
    expect(visible).to_have_count(1)
    expect(visible.locator('input')).to_be_checked()
    query.fill('')
    expect(visible).to_have_count(3)
    # Leave checked tools filtered out when saving.
    filt.select_option('off')
    expect(visible).to_have_count(33)
    tabs.nth(2).focus()
    move(3)
    flag = loc('#roleFlagsBox input[value="enable_browser"]')
    flag.locator('xpath=ancestor::label').click()
    expect(flag).to_be_checked()
    check_layout(page, '功能')
    tabs.nth(3).focus()
    move(2, 'ArrowLeft')
    move(1, 'ArrowLeft')
    segments.first.click()
    expect(prompt).to_have_value(drafts[FIELDS[0]])
    tabs.nth(1).focus()
    move(0, 'ArrowLeft')
    expect(name).to_have_value('星河草稿')
    name.fill('')
    tabs.nth(3).click()
    loc('#roleSaveBtn').click()
    expect(name).to_be_visible()
    name.fill('星河草稿')
    assert page.evaluate('window.writes') == []
    loc('#roleSaveBtn').click()
    expect(loc('#roleFormStatus')).to_contain_text('已保存')
    payload, = page.evaluate('window.writes')
    assert payload['display_name'] == '星河草稿', payload
    assert {key: payload[key] for key in FIELDS} == drafts, payload
    assert payload['tools'] == ['tool_02', 'tool_00', 'tool_07'], payload
    assert payload['flags']['enable_browser'] is True, payload
    expect(name).to_have_value('星河草稿')

    archives = loc('details.role-archives')
    expect(archives).to_be_visible()
    archived = archives.locator('.role-item[data-key="editor_17"]')
    expect(archived).to_be_hidden()
    archives.locator('summary').click()
    archived.click()
    expect(name).to_have_value('测试角色 17')
    expect(name).to_be_disabled()
    expect(loc('#roleSaveBtn')).to_be_hidden()
    expect(loc('#roleRestoreBtn')).to_be_visible()
    page.evaluate('window.previewTest()')
    expect(loc('.role-card-content')).to_be_visible()
    loc('button',).filter(has_text='取消导入').click()
    expect(name).to_be_disabled()
    assert page.evaluate('window.unexpected') == []


def main():
    dialog, styles, code = assets()
    script = 'async fields => {\n' + BOOT + code + '''
      rolesUI.form.addEventListener('submit', submitRoleEditor);
      await loadRoleCatalog(true);
      window.previewTest = () => showCardPreview({...roles[0], behavior:'长文本'.repeat(7000)}, 'preview');
    }'''
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        for width, height in [(1270, 920), (1024, 720), (390, 844)]:
            context = browser.new_context(viewport={'width': width, 'height': height},
                                          offline=True, service_workers='block')
            context.route('**/*', lambda route: route.abort())
            page = context.new_page()
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.set_default_timeout(5000)
            page.set_content('<!doctype html><html lang="zh-CN"><body>' + dialog + '</body></html>')
            for css in styles:
                page.add_style_tag(content=css)
            page.evaluate(script, list(FIELDS))
            exercise(page)
            assert not errors, errors
            context.close()
            print(f'PASS role editor {width}x{height}')
        browser.close()


if __name__ == '__main__':
    main()
