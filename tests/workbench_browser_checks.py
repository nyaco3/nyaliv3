"""Workbench v2 真实浏览器检查：只操作 tests/workbench_smoke_server.py 启动的离线隔离页面。

先由操作者启动冒烟服务，再运行本脚本：
    python tests/workbench_smoke_server.py --port 0 --info-file tests/artifacts/wb-smoke.json
    python tests/workbench_browser_checks.py --info-file tests/artifacts/wb-smoke.json
    # 或固定端口：python tests/workbench_smoke_server.py ; python tests/workbench_browser_checks.py

安全约束：
* 目标必须是回环地址，且 GET /__workbench_smoke__ 返回约定的服务标识（给出 nonce 时还必须一致），
  否则在发出任何页面请求之前退出——绝不操作不明的既有端口；
* 浏览器上下文拦截所有非目标 origin 的请求（无外网），不注入 JS 改写页面逻辑，只用真实点击/键入；
* 脚本不关闭、不重启任何服务；截图写入 tests/artifacts/wb-*.png。
"""
from __future__ import annotations

import argparse
import json
import re
import struct
import zlib
from pathlib import Path
import sys
import tempfile
import time
import traceback
from urllib.parse import parse_qs, urlparse
from urllib.request import urlopen

from playwright.sync_api import expect, sync_playwright

ARTIFACTS = Path(__file__).parent / 'artifacts'
SERVICE = 'nyaliv3-workbench-smoke'
DEFAULT_URL = 'http://127.0.0.1:15031/'
TITLE_MAIN = '工作台冒烟 · 主会话'
TITLE_MATH = '公式与分组 · 学习'
TITLE_BLANK = '空白冒烟会话'
TITLE_OHOS = '旧编译 Agent（只读历史）'
TITLE_LONG = '长历史分页 · 冒烟'
TOOL_TAIL = 'WB_TOOL_TAIL_'    # 与 workbench_smoke_server.LONG_TOOL_TAIL 一致


def make_png(size=24):
    """生成一张真实的 RGB 渐变 PNG（标准库实现，不依赖 Pillow）。"""
    def chunk(tag, data):
        body = tag + data
        return struct.pack('>I', len(data)) + body + struct.pack('>I', zlib.crc32(body) & 0xFFFFFFFF)

    rows = b''.join(b'\x00' + b''.join(bytes((x * 10 % 256, y * 10 % 256, 160)) for x in range(size))
                    for y in range(size))
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', size, size, 8, 2, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(rows)) + chunk(b'IEND', b''))


PNG_1X1 = make_png()


class Ctx:
    """一次检查运行的共享状态。"""

    def __init__(self, page, base, ident):
        self.page = page
        self.base = base
        self.ident = ident
        self.ids = ident['conversations']
        self.requests = []      # (method, url, post_data)
        self.active_request_times = []  # 仅页面发起的运行状态查询，校验至少 60 秒限频
        self.bad = []           # 非预期的 >=400 响应
        self.errors = []        # pageerror / console error
        self.fonts_ok = False

    def api(self, path):
        resp = self.page.request.get(self.base.rstrip('/') + path)
        assert resp.ok, f'GET {path} -> {resp.status}'
        return resp.json()

    def conv(self, cid):
        return self.api(f'/api/conversations/{cid}')['conversation']

    def count(self, needle, method=None):
        return sum(1 for m, u, _ in self.requests if needle in u and (method is None or m == method))

    def shot(self, name):
        ARTIFACTS.mkdir(exist_ok=True)
        self.page.screenshot(path=str(ARTIFACTS / f'wb-{name}.png'), full_page=False)

    def open_conv(self, title):
        page = self.page
        page.locator('.conv-item', has_text=title).locator('.conv-main').first.click()
        expect(page.locator('#conversationTitle')).to_have_text(title)
        page.wait_for_timeout(300)

    def wait_idle(self, timeout=20000):
        expect(self.page.locator('#stopBtn')).to_be_hidden(timeout=timeout)
        expect(self.page.locator('#input')).to_be_enabled(timeout=timeout)

    def send(self, text, click=True):
        self.page.locator('#input').fill(text)
        if click:
            self.page.locator('#sendBtn').click()

    def poll(self, fn, timeout=15.0, desc='条件'):
        end = time.time() + timeout
        last = None
        while time.time() < end:
            try:
                last = fn()
                if last:
                    return last
            except AssertionError as exc:
                last = exc
            self.page.wait_for_timeout(150)
        raise AssertionError(f'等待超时：{desc}（最后结果 {last!r}）')

    def tab(self, key):
        self.page.locator(f'#wbTab{key.capitalize()}').click()
        expect(self.page.locator(f'#wbPanel{key.capitalize()}')).to_be_visible()


CHECKS = []


def check(fn):
    CHECKS.append(fn)
    return fn


def identify(url, nonce):
    parsed = urlparse(url)
    if parsed.scheme != 'http' or parsed.hostname not in ('127.0.0.1', 'localhost', '::1'):
        raise SystemExit(f'拒绝非回环目标：{url}')
    with urlopen(url.rstrip('/') + '/__workbench_smoke__', timeout=5) as resp:
        ident = json.loads(resp.read().decode('utf-8'))
    if ident.get('service') != SERVICE:
        raise SystemExit(f'端口上不是 Workbench 冒烟服务（service={ident.get("service")!r}），已停止。')
    if nonce and ident.get('nonce') != nonce:
        raise SystemExit('冒烟服务 nonce 不一致：这不是你刚启动的那个实例，已停止。')
    return ident


# --------------------------------------------------------------------------- checks

@check
def polish_title_todo_and_controls(c: Ctx):
    page = c.page
    c.open_conv(TITLE_MAIN)
    page.locator('#settingsBtn').click()
    page.locator('#settingsTabTitle').click()
    panel = page.locator('#settingsTitlePanel')
    expect(panel).to_be_visible()
    padding = panel.evaluate('(n) => [getComputedStyle(n).paddingLeft, getComputedStyle(n).paddingRight].map(parseFloat)')
    assert min(padding) >= 16, padding
    head = panel.locator('.skill-settings-head').bounding_box()
    bounds = panel.bounding_box()
    assert head['x'] - bounds['x'] >= 16
    c.shot('polish-title-settings')
    page.locator('[data-source-close]').last.click()
    c.tab('todo')
    todo = page.locator('.wb-todo-list')
    expect(todo).to_be_visible()
    style = todo.evaluate('(n) => ({border:getComputedStyle(n).borderTopWidth, bg:getComputedStyle(n).backgroundColor})')
    assert style == {'border': '0px', 'bg': 'rgba(0, 0, 0, 0)'}, style
    for index, row in enumerate(todo.locator('.todo-item').all(), 1):
        assert row.evaluate('(n) => getComputedStyle(n).backgroundColor') == 'rgba(0, 0, 0, 0)'
        expect(row.locator('.todo-mark')).to_have_text(str(index))
        expect(row.locator('.todo-detail')).to_have_text('冒烟用待办')
        expect(row.locator('.todo-detail')).to_be_visible()
        title = row.locator('.todo-title').bounding_box()
        detail = row.locator('.todo-detail').bounding_box()
        assert detail['y'] >= title['y'] + title['height'] - 1
    # 真实布局测量：附件与模型热区至少 44px，与纸飞机按钮中心对齐。
    send = page.locator('#sendBtn').bounding_box()
    for selector in ('#attachBtn', '#modelSelBtn'):
        button = page.locator(selector).bounding_box()
        assert button['height'] >= 43.9, (selector, button)
        assert abs(button['y'] + button['height']/2 - send['y'] - send['height']/2) <= 2, (selector, button, send)
    assert page.locator('#attachBtn svg').bounding_box()['width'] >= 20
    c.shot('polish-todo-controls')


@check
def polish_long_text_editor(c: Ctx):
    page = c.page
    c.open_conv(TITLE_BLANK)
    field = page.locator('#input')
    toggle = page.locator('#expandInputBtn')
    field.fill('')
    expect(toggle).to_be_hidden()
    draft = '长文本草稿，展开后保持原文与光标。' * 20
    field.fill(draft)
    expect(toggle).to_be_visible()
    field.press('Control+Home')
    field.press('ArrowRight')
    cursor = field.evaluate('(n) => n.selectionStart')
    small = page.locator('#composer').bounding_box()['height']
    posts = c.count('/api/chat', 'POST')
    toggle.click()
    expect(toggle).to_have_attribute('aria-expanded', 'true')
    assert field.input_value() == draft
    assert field.evaluate('(n) => n.selectionStart') == cursor
    assert page.locator('#composer').bounding_box()['height'] > small * 2
    expect(page.locator('#composerExpandHint')).to_be_visible()
    field.press('Enter')
    assert field.input_value() == draft[:cursor] + '\n' + draft[cursor:]
    field.press('Control+Enter')
    assert field.input_value() == draft[:cursor] + '\n\n' + draft[cursor:]
    assert c.count('/api/chat', 'POST') == posts
    c.shot('polish-long-text')
    before = field.input_value()
    toggle.click()
    assert field.input_value() == before
    expect(toggle).to_have_attribute('aria-expanded', 'false')
    toggle.click()
    # 即使输入被替换为空串或斜杠命令，长文本模式的 Enter 也不转为发送/执行。
    field.fill('')
    field.press('Enter')
    assert field.input_value() == '\n'
    expect(toggle).to_have_attribute('aria-expanded', 'true')
    field.fill('/model')
    expect(page.locator('#skillSlashMenu')).to_be_visible()
    field.press('Enter')
    assert field.input_value() == '/model\n'
    expect(page.locator('#modelDialog')).to_be_hidden()
    assert c.count('/api/chat', 'POST') == posts
    field.fill('长文本模式下点击按钮发送')
    with page.expect_request(lambda r: r.url.endswith('/api/chat') and r.method == 'POST'):
        page.locator('#sendBtn').click()
    c.wait_idle()
    expect(toggle).to_be_hidden()
    expect(page.locator('#composer')).not_to_have_class(re.compile('is-expanded'))
    field.fill('一\n二\n三\n四')
    expect(toggle).to_be_visible()
    field.fill('')


@check
def polish_mobile_editor(c: Ctx):
    page = c.page
    page.set_viewport_size({'width': 390, 'height': 844})
    try:
        field = page.locator('#input')
        field.fill('移动端长文本验收。' * 30)
        toggle = page.locator('#expandInputBtn')
        expect(toggle).to_be_visible()
        toggle.click()
        expect(toggle).to_have_attribute('aria-expanded', 'true')
        for selector in ('#input', '#attachBtn', '#modelSelBtn', '#sendBtn', '#expandInputBtn'):
            box = page.locator(selector).bounding_box()
            assert box['x'] >= -1 and box['x'] + box['width'] <= 391, (selector, box)
            assert box['y'] >= 0 and box['y'] + box['height'] <= 845, (selector, box)
        posts = c.count('/api/chat', 'POST')
        field.press('End')
        field.press('Enter')
        assert c.count('/api/chat', 'POST') == posts
        c.shot('polish-mobile-editor')
        toggle.click()
        field.fill('')
    finally:
        page.set_viewport_size({'width': 1440, 'height': 900})


@check
def groups_single_popover(c: Ctx):
    page = c.page
    expect(page.locator('#convList .conv-item')).to_have_count(5)
    page.locator('#convGroupTrigger').click()
    pop = page.locator('#convGroupPop')
    expect(pop).to_be_visible()
    text = pop.inner_text()
    for needle in ('学习资料', '项目冲刺', '未分组'):
        assert needle in text, f'分组弹层缺少 {needle}：{text!r}'
    assert page.locator('.conv-group-pop:visible').count() == 1
    c.shot('groups-popover')
    pop.get_by_text('学习资料', exact=False).first.click()
    expect(page.locator('#convList .conv-item')).to_have_count(1)
    expect(page.locator('#convList')).to_contain_text(TITLE_MATH)
    page.locator('#groupBackBtn').click()
    expect(page.locator('#convList .conv-item')).to_have_count(5)


@check
def ohos_is_read_only(c: Ctx):
    page = c.page
    before = len(c.requests)
    c.open_conv(TITLE_OHOS)
    expect(page.locator('#conversationReadonly')).to_be_visible()
    assert page.locator('#conversationReadonly').inner_text().strip()
    expect(page.locator('#thread')).to_contain_text('旧会话历史仍然可读')
    expect(page.locator('#input')).to_be_disabled()
    expect(page.locator('#sendBtn')).to_be_disabled()
    for button in page.locator('.response-action-edit').all():
        expect(button).to_be_disabled()
    expect(page.locator('#attachBtn')).to_be_disabled()      # 只读会话不能添加附件
    c.tab('schedule')
    expect(page.locator('.wb-schedule')).to_have_count(1)
    for button in page.locator('#wbScheduleBody button.wb-mini-btn').all():
        expect(button).to_be_disabled()
    page.locator('#wbScheduleBody .wb-mini-btn').first.click(force=True)   # 被禁用：不应发出请求
    page.wait_for_timeout(300)
    assert not [r for r in c.requests[before:] if r[0] in ('POST', 'DELETE', 'PUT', 'PATCH')], c.requests[before:]
    c.tab('tools')
    c.shot('ohos-readonly')


@check
def rail_tabs_tools_context_todo(c: Ctx):
    page = c.page
    c.open_conv(TITLE_MAIN)
    tabs = page.locator('#wbTabs .wb-tab')
    expect(tabs).to_have_count(5)
    c.tab('tools')
    # 工具：开关、说明展开、策略写入服务端
    tools = page.locator('#agentTools .wb-tool')
    c.poll(lambda: tools.count() >= 4, desc='工具列表')
    first = tools.first
    name = first.locator('.wb-tool-id').first.inner_text() if first.locator('.wb-tool-id').count() else None
    switch = first.locator('.wb-switch')
    expect(switch).to_have_attribute('aria-checked', 'true')
    switch.click()
    expect(page.locator('#agentTools .wb-tool').first.locator('.wb-switch')).to_have_attribute('aria-checked', 'false')
    disabled = c.api(f'/api/conversations/{c.ids["main"]}/tools')['disabled']
    assert disabled and (name is None or name in disabled), disabled
    c.shot('tools-disabled')
    page.locator('#agentTools .wb-tool').first.locator('.wb-switch').click()
    c.poll(lambda: not c.api(f'/api/conversations/{c.ids["main"]}/tools')['disabled'], desc='工具恢复启用')
    more = page.locator('#agentTools .wb-tool-more')
    if more.count():
        more.first.click()
        expect(more.first).to_have_attribute('aria-expanded', 'true')
    # 上下文：字节而不是 token
    c.tab('context')
    body = page.locator('#wbContextBody')
    expect(body).to_contain_text('系统指令')
    expect(body).to_contain_text('字节')
    c.shot('context-tab')
    # 待办：直接展示，不嵌套卡片
    c.tab('todo')
    expect(page.locator('#wbTodoBody li').first).to_be_visible()
    assert page.locator('#wbTodoBody li').count() == 3
    c.tab('async')
    expect(page.locator('#wbAsyncBody')).to_contain_text('没有后台命令')
    # 键盘：方向键在五个标签之间移动
    page.locator('#wbTabAsync').focus()
    page.keyboard.press('ArrowRight')
    expect(page.locator('#wbTabTools')).to_have_attribute('aria-selected', 'true')


@check
def schedule_never_polls(c: Ctx):
    page = c.page
    c.open_conv(TITLE_MAIN)
    c.tab('tools')
    c.tab('context')
    c.tab('todo')
    base_count = c.count('namespace=schedule', 'GET')
    c.tab('schedule')
    c.poll(lambda: c.count('namespace=schedule', 'GET') >= base_count + 1, desc='进入标签时读取一次')
    rows = page.locator('#wbScheduleBody .wb-schedule')
    expect(rows).to_have_count(2)
    expect(rows.nth(0).locator('.wb-schedule-title')).to_have_text('每周汇总')
    # 完整指令默认折叠，正文不当标题展示
    assert '把本周数据汇总' not in rows.nth(0).locator('.wb-schedule-title').inner_text()
    rows.nth(0).get_by_role('button', name='查看完整指令').click()
    expect(rows.nth(0).locator('.wb-schedule-prompt')).to_be_visible()
    entered = c.count('namespace=schedule', 'GET')
    # 静置：倒计时由前端本地推进，期间不得再请求 schedule
    page.wait_for_timeout(11000)
    assert c.count('namespace=schedule', 'GET') == entered, '静置期间出现了 schedule 请求（疑似轮询）'
    expect(rows.nth(0).locator('.wb-schedule-countdown')).to_have_text('等待执行')
    assert '距下次触发' in rows.nth(1).locator('.wb-schedule-countdown').inner_text()
    c.shot('schedule-tab')
    # 手动刷新 = 一次读取
    page.locator('#wbScheduleRefresh').click()
    c.poll(lambda: c.count('namespace=schedule', 'GET') == entered + 1, desc='刷新读取一次')
    # 取消操作用响应数据更新，不再追加 GET
    after_refresh = c.count('namespace=schedule', 'GET')
    rows.nth(1).get_by_role('button', name='取消任务').click()
    expect(rows).to_have_count(1)
    assert c.count('/schedule/', 'DELETE') == 1
    assert c.count('namespace=schedule', 'GET') == after_refresh


@check
def formulas_four_delimiters(c: Ctx):
    page = c.page
    c.open_conv(TITLE_MATH)
    last = page.locator('.msg-assistant').last
    c.poll(lambda: last.locator('.katex').count() >= 4, desc='历史回复中 4 个公式已渲染')
    text = last.inner_text()
    assert '$5' in text, '转义美元应原样保留'
    assert last.locator('code', has_text='$code$').count() == 1, '行内代码里的美元不应渲染'
    # 新回复（流式路径）同样渲染
    c.send('再来一个公式')
    c.wait_idle()
    c.poll(lambda: page.locator('.msg-assistant').last.locator('.katex').count() >= 4, desc='新回复中 4 个公式')
    fonts = page.evaluate("() => Array.from(document.fonts).filter(f => /KaTeX/.test(f.family) && f.status === 'loaded').length")
    assert fonts >= 1 or c.fonts_ok, 'KaTeX 本地字体未加载'
    c.shot('math')


@check
def slash_prefix_and_requirement_kept(c: Ctx):
    page = c.page
    c.open_conv(TITLE_BLANK)
    box = page.locator('#input')
    menu = page.locator('#skillSlashMenu')
    options = menu.locator('.skill-slash-option')
    box.fill('/')
    expect(menu).to_be_visible()
    expect(options).to_have_count(6)           # 4 条内置命令 + 2 个 Skill
    box.fill('/fo')
    expect(options).to_have_count(1)
    assert 'fold' in options.first.inner_text()
    box.fill('/w')
    expect(options).to_have_count(2)           # 只按前缀匹配 wb-writer / wb-reviewer
    box.fill('/wb-w')
    expect(options).to_have_count(1)
    c.shot('slash-menu')
    # Esc 只关菜单，草稿保留
    box.press('Escape')
    expect(menu).to_be_hidden()
    assert box.input_value() == '/wb-w'
    # Enter 选中 Skill → 只替换命令词元
    box.fill('/wb-w')
    box.press('Enter')
    expect(page.locator('#composerSkillChip')).to_be_visible()
    expect(page.locator('#composerSkillName')).to_have_text('wb-writer')
    assert box.input_value() == ''
    box.fill('把需求整理成要点')
    with page.expect_request(lambda r: r.url.endswith('/api/chat') and r.method == 'POST') as info:
        page.locator('#sendBtn').click()
    body = json.loads(info.value.post_data)
    assert body.get('manual_skill') == 'wb-writer', body.get('manual_skill')
    assert isinstance(body.get('timezone_offset'), int)
    assert body['operation'] == 'append'
    assert isinstance(body['expected_history_revision'], int) and body['expected_history_revision'] >= 0
    assert body['client_turn_id'] and 'messages' not in body
    assert body['content'] == '把需求整理成要点'
    c.wait_idle()
    expect(page.locator('.msg-assistant').last).to_contain_text('skill=wb-writer')
    expect(page.locator('.msg-assistant').last).to_contain_text('正文：把需求整理成要点')
    expect(page.locator('#composerSkillChip')).to_be_hidden()
    # “/skill 余下文字”：余文原样作为消息发送
    box.fill('/wb-reviewer 请审阅这段需求 保留空格')
    with page.expect_request(lambda r: r.url.endswith('/api/chat') and r.method == 'POST') as info:
        box.press('Enter')
    body = json.loads(info.value.post_data)
    assert body.get('manual_skill') == 'wb-reviewer'
    assert body['operation'] == 'append'
    assert isinstance(body['expected_history_revision'], int) and body['expected_history_revision'] >= 0
    assert body['client_turn_id'] and 'messages' not in body
    assert body['content'] == '请审阅这段需求 保留空格', body['content']
    c.wait_idle()
    expect(page.locator('.msg-assistant').last).to_contain_text('skill=wb-reviewer')


@check
def usage_bar_has_no_legend(c: Ctx):
    page = c.page
    assert page.locator('#ctxFill .ctx-seg').count() == 3
    assert page.locator('.ctx-legend, .ctx-key').count() == 0
    block = page.locator('#ctxBlock').inner_text()
    for word in ('hit', 'miss', 'out'):
        assert word not in block.lower().split(), f'底部用量卡不应出现图例文字 {word}：{block!r}'
    assert '= ' not in page.locator('#ctxDetail').inner_text()
    detail = page.locator('#ctxDetail').inner_text().replace(' ', '')
    assert detail.count('+') == 2, detail
    assert page.locator('#ctxHitRate').inner_text().strip().endswith('%'), page.locator('#ctxHitRate').inner_text()
    c.shot('usage-bar')


@check
def model_and_fast(c: Ctx):
    page = c.page
    c.open_conv(TITLE_BLANK)
    cid = c.ids['blank']
    expect(page.locator('#modelSelName')).to_have_text('离线 Claude')
    page.locator('#modelSelBtn').click()
    dialog = page.locator('#modelDialog')
    expect(dialog).to_be_visible()
    rows = dialog.locator('.model-row')
    expect(rows).to_have_count(2)
    assert '¥' in dialog.inner_text(), '模型弹窗应保留价格明细'
    c.shot('model-dialog')
    rows.filter(has_text='离线 GPT').click()
    expect(page.locator('#modelSelName')).to_have_text('离线 GPT')
    c.poll(lambda: c.conv(cid)['model'] == 'wb-smoke-gpt', desc='模型选择已持久化')
    # Fast：强度弹层标题左侧的小闪电
    page.locator('#effortBtn').click()
    toggle = page.locator('#fastToggle')
    expect(toggle).to_be_visible()
    expect(toggle).to_have_attribute('aria-pressed', 'false')
    toggle.click()
    expect(toggle).to_have_attribute('aria-pressed', 'true')
    c.poll(lambda: c.conv(cid).get('service_tier') == 'priority', desc='Fast 已持久化')
    c.shot('fast-on')
    toggle.click()
    expect(toggle).to_have_attribute('aria-pressed', 'false')
    c.poll(lambda: c.conv(cid).get('service_tier') in (None, ''), desc='Fast 已关闭')
    page.keyboard.press('Escape')
    page.locator('#input').click()
    # 斜杠命令走同一保存路径
    page.locator('#input').fill('/fast on')
    page.locator('#input').press('Enter')
    expect(toggle).to_have_attribute('aria-pressed', 'true')
    assert page.locator('#input').input_value() == ''
    page.locator('#input').fill('/fast off')
    page.locator('#input').press('Enter')
    expect(toggle).to_have_attribute('aria-pressed', 'false')
    # 回到 Claude，保证后续检查用同一模型
    page.locator('#modelSelBtn').click()
    page.locator('#modelDialog .model-row', has_text='离线 Claude').click()
    expect(page.locator('#modelSelName')).to_have_text('离线 Claude')
    c.poll(lambda: c.conv(cid)['model'] == 'wb-smoke-claude', desc='恢复 Claude 已持久化')


@check
def attachments_text_image_and_server_file(c: Ctx):
    page = c.page
    c.open_conv(TITLE_BLANK)
    cid = c.ids['blank']
    root = Path(c.ident['root'])
    with tempfile.TemporaryDirectory(prefix='wb-browser-upload-', ignore_cleanup_errors=True) as tmp:
        note = Path(tmp) / 'note.txt'
        note.write_text('这是一个小文本附件。\n第二行。', encoding='utf-8')
        pic = Path(tmp) / 'dot.png'
        pic.write_bytes(PNG_1X1)
        page.locator('#attachBtn').click()
        expect(page.locator('#attachMenu')).to_be_visible()
        c.shot('attach-menu')
        stored = root / '.nyaliv3' / 'attachments' / 'tmp' / cid
        stored_before = len(list(stored.iterdir())) if stored.is_dir() else 0
        def choose(paths):
            """真实路径：菜单里点「上传本地文件…」→ 文件选择器（点击后菜单会自行关闭）。"""
            if page.locator('#attachMenu').is_hidden():
                page.locator('#attachBtn').click()
            with page.expect_file_chooser() as chooser:
                page.locator('#attachUploadBtn').click()
            chooser.value.set_files([str(p) for p in paths])

        choose([note, pic])
        expect(page.locator('#attachMenu')).to_be_hidden()
        chips = page.locator('#composerAttachments .attach-chip')
        expect(chips).to_have_count(2)
        expect(chips.filter(has_text='note.txt').locator('.attach-chip-main')).to_have_attribute('title', re.compile('文本内联'))
        expect(chips.filter(has_text='dot.png').locator('.attach-chip-main')).to_have_attribute('title', re.compile('图片'))
        assert chips.filter(has_text='dot.png').locator('.attach-chip-thumb').count() == 1
        assert stored.is_dir() and len(list(stored.iterdir())) - stored_before == 2, '上传文件应落在会话临时附件目录'
        c.shot('attachments')
        # 移除再重新选择：不静默丢失
        chips.filter(has_text='note.txt').locator('.attach-chip-remove').click()
        expect(chips).to_have_count(1)
        choose([note])
        expect(chips).to_have_count(2)
    # 服务器文件：按路径引用，不重新上传
    (root / 'server-note.txt').write_text('服务器上的文件', encoding='utf-8')
    page.locator('#attachBtn').click()
    page.locator('#attachServerBtn').click()
    picker = page.locator('.file-picker')
    expect(picker).to_be_visible()
    picker.locator('.cwd-browser-folder', has_text='server-note.txt').first.click()
    c.shot('file-picker')
    picker.locator('.cwd-picker-btn-primary').click()
    expect(chips).to_have_count(3)
    with page.expect_request(lambda r: r.url.endswith('/api/chat') and r.method == 'POST') as info:
        c.send('请看附件')
    body = json.loads(info.value.post_data)
    assert len(body.get('attachment_ids') or []) == 3, body.get('attachment_ids')
    c.wait_idle()
    expect(page.locator('.msg-assistant').last).to_contain_text('附件=3')
    expect(chips).to_have_count(0)


@check
def running_state_from_server(c: Ctx):
    page = c.page
    c.open_conv(TITLE_BLANK)
    cid = c.ids['blank']
    item = page.locator(f'.conv-item[data-id="{cid}"]')
    c.send('慢速运行测试')
    expect(item).to_have_class(re.compile(r'is-running'))
    c.open_conv(TITLE_MATH)
    c.send('第二个慢速运行测试')
    other = page.locator(f'.conv-item[data-id="{c.ids["math"]}"]')
    expect(other).to_have_class(re.compile(r'is-running'))
    c.open_conv(TITLE_MAIN)
    # 两个运行会话均未选中，也必须有实际扫光，而不只是添加状态类。
    for row in (item, other):
        expect(row).not_to_have_class(re.compile(r'\bactive\b'))
        expect(row).to_have_class(re.compile(r'is-running'))
        sweep = row.locator('.conv-main').evaluate('''n => {
            const s = getComputedStyle(n, '::before');
            return {animation:s.animationName, opacity:s.opacity, z:s.zIndex};
        }''')
        assert sweep == {'animation': 'conv-sweep', 'opacity': '1', 'z': '0'}, sweep

    def server_running():
        rows = c.api('/api/conversations?page=1&page_size=50')
        rows = rows.get('conversations') or rows.get('items') or rows
        return [r for r in rows if r['id'] == cid][0]['run_status'] in ('running', 'queued')

    c.poll(server_running, 10, '服务端报告运行中')
    expect(item).to_have_class(re.compile(r'is-running'), timeout=20000)
    assert item.locator('.conv-run-badge').count() == 1
    c.shot('running-row')
    # 不返回运行会话，不点停止：让后台根 Run 自然结束，周期快照必须清除扫光。
    lists_before = c.count('/api/conversations?', 'GET')
    active_before = c.count('/api/runs/active', 'GET')
    scroll_before = page.locator('.rail-convs').evaluate('(node) => node.scrollTop')
    c.poll(lambda: cid not in c.api('/api/runs/active')['runs'], 20, '后台运行自然结束')
    expect(item).not_to_have_class(re.compile(r'is-running'), timeout=125000)
    assert c.count('/api/runs/active', 'GET') > active_before
    assert c.count('/api/conversations?', 'GET') == lists_before, '状态刷新不得重取分页列表'
    assert page.locator('.rail-convs').evaluate('(node) => node.scrollTop') == scroll_before
    expect(other).not_to_have_class(re.compile(r'is-running'), timeout=125000)
    expect(page.locator('#conversationTitle')).to_have_text(TITLE_MAIN)
    times = c.active_request_times
    assert len(times) >= 2
    assert all(b - a >= 59.5 for a, b in zip(times, times[1:])), times
    c.shot('background-natural-finished')


def child_events(c: Ctx, cid):
    return ((c.api(f'/api/conversations/{cid}/run?replay=1').get('run') or {})
            .get('recovery') or {}).get('events', [])


def child_records(c: Ctx, cid):
    return [json.loads(m['content']) for m in c.conv(cid)['messages'] if m['role'] == 'subagent']


@check
def subagent_switch_model_real_header(c: Ctx):
    page, cid = c.page, c.ids['blank']
    c.open_conv(TITLE_BLANK)
    if page.locator('#modelSelName').inner_text() != '离线 Claude':
        page.locator('#modelSelBtn').click()
        page.locator('#modelDialog .model-row', has_text='离线 Claude').click()
        c.poll(lambda: c.conv(cid)['model'] == 'wb-smoke-claude', desc='父模型为离线 Claude')
    c.send('WB_BROWSER_SWITCH_CHILD')
    card = page.locator('.subagent-card', has=page.locator('.subagent-task', has_text='WB_CHILD_SWITCH_WORK')).last
    expect(card).to_be_visible()
    expect(card.locator('.subagent-body')).to_contain_text('子代理离线流开始')
    expect(card.locator('.subagent-model')).to_have_text('离线 Claude')
    button = card.locator('.subagent-menu-btn')
    expect(button).to_be_enabled()
    # 只操作当前隔离页的子代理卡头；不访问 Agent 自己的授权 UI。
    button.click()
    card.get_by_role('menuitem', name='切换模型…').click()
    form = card.locator('.subagent-switch')
    expect(form).to_be_visible()
    expect(form.locator('select.subagent-switch-model option')).to_have_count(2)
    form.locator('.subagent-switch-model').select_option('wb-smoke-gpt')
    form.locator('.subagent-switch-effort').select_option('max')
    c.shot('subagent-switch-form')
    with page.expect_response(lambda r: '/subagents/' in r.url and r.url.endswith('/control')) as response:
        form.get_by_role('button', name='应用').click()
    accepted = response.value.json()
    assert response.value.status == 202 and accepted['accepted'], accepted
    sid = accepted['id']
    expect(card.locator('.subagent-model')).to_have_text('离线 GPT')
    expect(card.locator('.subagent-effort')).to_have_text('max')
    c.poll(lambda: any(e.get('state') == 'model_changed' and e.get('id') == sid
                      and e.get('model') == 'wb-smoke-gpt' and e.get('effort') == 'max'
                      for e in child_events(c, cid)), desc='真实 model_changed 新模型事件')
    c.shot('subagent-model-changed')
    c.wait_idle(30000)
    expect(card).to_have_class(re.compile(r'\bdone\b'))
    expect(card.locator('.subagent-result')).to_contain_text('WB_SWITCHED_RESULT')
    expect(button).to_be_disabled()
    expect(page.locator('.msg-assistant').last).to_contain_text('WB_PARENT_SWITCH_DONE')
    records = child_records(c, cid)
    record = next(r for r in records if r['id'] == sid)
    assert not record['aborted'] and record['model'] == 'wb-smoke-gpt' and record['effort'] == 'max'
    assert 'WB_SWITCHED_RESULT' in record['result']
    assert any(e.get('type') == 'model_changed' and e.get('model') == 'wb-smoke-gpt'
               for e in record['events'])
    messages = c.conv(cid)['messages']
    assert any(m.get('tool_call_id') == 'wb-WB_CHILD_SWITCH_WORK'
               and 'WB_SWITCHED_RESULT' in m['content'] for m in messages), '父工具调用必须真实闭合'
    assert c.api(f'/api/conversations/{cid}/run')['status'] == 'done'
    c.shot('subagent-switch-closed')


@check
def subagent_stop_only_target_sibling_and_parent_survive(c: Ctx):
    page, cid = c.page, c.ids['blank']
    c.open_conv(TITLE_BLANK)
    c.send('WB_BROWSER_STOP_CHILD')
    target = page.locator('.subagent-card', has=page.locator('.subagent-task', has_text='WB_CHILD_STOP_READ')).last
    sibling = page.locator('.subagent-card', has=page.locator('.subagent-task', has_text='WB_CHILD_SIBLING_READ')).last
    expect(target.locator('.subagent-body')).to_contain_text('子代理离线流开始')
    expect(sibling.locator('.subagent-body')).to_contain_text('子代理离线流开始')
    expect(sibling.locator('.subagent-menu-btn')).to_be_enabled()
    c.shot('subagent-parallel-running')
    target.locator('.subagent-menu-btn').click()
    with page.expect_response(lambda r: '/subagents/' in r.url and r.url.endswith('/control')) as response:
        target.get_by_role('menuitem', name='停止子代理').click()
    accepted = response.value.json()
    assert response.value.status == 202 and accepted['accepted'], accepted
    sid = accepted['id']
    expect(target.locator('.subagent-result')).to_contain_text('独立停止')
    expect(target).to_have_class(re.compile(r'\berror\b'))
    # 此时 sibling 仍活跃，根 Run 未被 stop 取消；然后自然完成并回到父模型。
    expect(sibling).to_have_class(re.compile(r'is-active'))
    expect(sibling.locator('.subagent-menu-btn')).to_be_enabled()
    assert c.api(f'/api/conversations/{cid}/run')['status'] == 'running'
    c.shot('subagent-only-target-stopped')
    c.wait_idle(30000)
    expect(sibling).to_have_class(re.compile(r'\bdone\b'))
    expect(sibling.locator('.subagent-result')).to_contain_text('WB_SIBLING_DONE')
    expect(page.locator('.msg-assistant').last).to_contain_text('WB_PARENT_STOP_DONE')
    records = child_records(c, cid)
    stopped = next(r for r in records if r['id'] == sid)
    survived = next(r for r in records if r['task'] == 'WB_CHILD_SIBLING_READ')
    assert stopped['aborted'] and '独立停止' in stopped['error']
    assert not survived['aborted'] and 'WB_SIBLING_DONE' in survived['result']
    messages = c.conv(cid)['messages']
    assert {'wb-WB_CHILD_STOP_READ', 'wb-WB_CHILD_SIBLING_READ'} <= {
        m.get('tool_call_id') for m in messages}, '两个父工具调用均须真实闭合'
    assert c.api(f'/api/conversations/{cid}/run')['status'] == 'done'
    events = child_events(c, cid)
    assert any(e.get('state') == 'done' and e.get('id') == sid and e.get('aborted') for e in events)
    assert not [u for method, u, _ in c.requests if method == 'POST' and u.endswith('/cancel')]
    c.shot('subagent-stop-closed')


@check
def edit_cancel_then_confirm(c: Ctx):
    page = c.page
    cid = c.ids['main']
    c.open_conv(TITLE_MAIN)

    def snapshot():
        return [(m['role'], m['content']) for m in c.conv(cid)['messages']]

    original = snapshot()
    assert len(original) == 4, original
    posts = c.count('/api/chat', 'POST')
    bubble = page.locator('.msg-user').first
    bubble.locator('.response-action-edit').click()
    editor = page.locator('.user-edit')
    expect(editor).to_be_visible()
    area = editor.locator('.user-edit-input')
    assert area.input_value().startswith('第一条问题')
    area.fill('改后的第一条问题')
    c.shot('edit-open')
    editor.get_by_role('button', name='取消').click()
    expect(editor).to_have_count(0)
    expect(page.locator('.msg-user').first).to_contain_text('第一条问题')
    assert snapshot() == original, '取消编辑不得改动历史'
    assert c.count('/api/chat', 'POST') == posts
    # 再次编辑：确定 → 先出现影响说明，返回修改不会提交，确认发送才会提交
    page.locator('.msg-user').first.locator('.response-action-edit').click()
    editor.locator('.user-edit-input').fill('改后的第一条问题')
    editor.get_by_role('button', name='确定').click()
    confirm = editor.locator('.user-edit-confirm')
    expect(confirm).to_be_visible()
    expect(confirm).to_contain_text('不会被撤销')
    expect(confirm).to_contain_text('删除这条消息之后')
    c.shot('edit-confirm')
    assert c.count('/api/chat', 'POST') == posts
    editor.get_by_role('button', name='返回修改').click()
    expect(confirm).to_be_hidden()
    assert snapshot() == original
    editor.get_by_role('button', name='确定').click()
    with page.expect_request(lambda r: r.url.endswith('/api/chat') and r.method == 'POST') as info:
        editor.get_by_role('button', name='确认发送').click()
    body = json.loads(info.value.post_data)
    assert body['operation'] == 'edit' and body['message_index'] == 0
    assert body['content'] == '改后的第一条问题' and 'messages' not in body
    assert isinstance(body['expected_history_revision'], int) and body['expected_history_revision'] >= 0
    assert body['client_turn_id']
    c.wait_idle()
    expect(page.locator('.msg-assistant').last).to_contain_text('正文：改后的第一条问题')
    after = snapshot()
    assert len(after) == 2 and after[0][1] == '改后的第一条问题', after

    edited_revision = c.conv(cid)['history_revision']
    with page.expect_request(lambda r: r.url.endswith('/api/chat') and r.method == 'POST') as info:
        page.locator('.response-action-retry').last.click()
    retry = json.loads(info.value.post_data)
    assert retry['operation'] == 'regenerate' and retry['message_index'] == 1
    assert retry['expected_history_revision'] == edited_revision
    assert not {'messages', 'content', 'timezone_offset'} & retry.keys()
    c.wait_idle()
    assert snapshot() == after

# ------------------------------------------------------------ 长历史分页（绝对序号）

def long_head(c: Ctx):
    """服务端当前最近页的真实游标 (history_start, history_total, history_revision)。"""
    head = c.api(f'/api/conversations/{c.ids["long"]}/history')['conversation']
    return head['history_start'], head['history_total'], head['history_revision']


def user_indices(c: Ctx):
    """当前已挂载的用户气泡的绝对序号（data-message-index）。"""
    return c.page.locator('.msg-user').evaluate_all('(nodes) => nodes.map((n) => Number(n.dataset.messageIndex))')


def history_queries(c: Ctx, since):
    """since 之后页面发出的 GET /history?…（不含 /history/<n> 详情）的查询参数。"""
    found = []
    for method, url, _ in c.requests[since:]:
        parts = urlparse(url)
        if method == 'GET' and re.fullmatch(r'/api/conversations/[^/]+/history', parts.path):
            found.append({k: v[0] for k, v in parse_qs(parts.query).items()})
    return found


def detail_requests(c: Ctx, since):
    """since 之后页面发出的 GET /history/<ordinal>?revision=R 单条详情请求 → [(ordinal, revision)]。"""
    found = []
    for method, url, _ in c.requests[since:]:
        parts = urlparse(url)
        hit = re.fullmatch(r'/api/conversations/[^/]+/history/(\d+)', parts.path)
        if method == 'GET' and hit:
            found.append((int(hit.group(1)), parse_qs(parts.query).get('revision', [None])[0]))
    return found


def full_conversation_gets(c: Ctx, since):
    cid = c.ids['long']
    return [url for method, url, _ in c.requests[since:]
            if method == 'GET' and urlparse(url).path == f'/api/conversations/{cid}']


def is_chat_post(request):
    return request.url.endswith('/api/chat') and request.method == 'POST'


def is_history_get(request, **expect):
    """匹配 GET /history?… 且查询参数包含给定键值（值用字符串比较）。"""
    parts = urlparse(request.url)
    if request.method != 'GET' or not re.fullmatch(r'/api/conversations/[^/]+/history', parts.path):
        return False
    query = {k: v[0] for k, v in parse_qs(parts.query).items()}
    return all(query.get(k) == str(v) for k, v in expect.items())


def reset_history_ui(c: Ctx):
    """上一个检查失败时可能留下工具详情弹窗，会拦截后续点击。"""
    if c.page.locator('#toolDetailDialog').is_visible():
        c.page.keyboard.press('Escape')
        expect(c.page.locator('#toolDetailDialog')).to_be_hidden()


def open_tool_detail(c: Ctx, call_id):
    chip = c.page.locator(f'.tool-chip[data-call-id="{call_id}"]')
    expect(chip).to_have_count(1)
    chip.scroll_into_view_if_needed()
    chip.click()
    dialog = c.page.locator('#toolDetailDialog')
    expect(dialog).to_be_visible()
    # 弹窗在下一帧才加 show；在此之前按 Esc 会被随后的 rAF 重新打开，须等动画态就绪。
    expect(dialog).to_have_class(re.compile(r'\bshow\b'))


def close_tool_detail(c: Ctx):
    c.page.keyboard.press('Escape')
    expect(c.page.locator('#toolDetailDialog')).to_be_hidden()


def climb_to(c: Ctx, ordinal, timeout=25.0):
    """真实上滚手势（鼠标滚轮）直到目标用户回合被渐进挂载。"""
    page = c.page
    page.locator('#thread').hover()
    target = page.locator(f'.msg-user[data-message-index="{ordinal}"]')

    def step():
        if target.count() == 1:
            return True
        page.mouse.wheel(0, -1500)
        return False

    c.poll(step, timeout, f'上滚挂载序号 {ordinal} 的回合')
    target.scroll_into_view_if_needed()


def edit_user(c: Ctx, ordinal, text):
    page = c.page
    bubble = page.locator(f'.msg-user[data-message-index="{ordinal}"]')
    expect(bubble).to_have_count(1)
    bubble.locator('.response-action-edit').click()
    editor = page.locator('.user-edit')
    expect(editor).to_be_visible()
    editor.locator('.user-edit-input').fill(text)
    editor.get_by_role('button', name='确定').click()
    with page.expect_request(is_chat_post) as info:
        editor.get_by_role('button', name='确认发送').click()
    return json.loads(info.value.post_data)


def load_older_by_click(c: Ctx, before, revision):
    """点击顶部「加载更早的消息」：断言请求游标与响应窗口，返回响应里的 conversation。"""
    button = c.page.locator('.history-older-btn')
    expect(button).to_be_visible()
    expect(button).to_have_text('加载更早的消息')
    expect(button).to_be_enabled()
    with c.page.expect_response(lambda r: is_history_get(r.request, before=before, revision=revision)) as info:
        button.click()
    assert info.value.status == 200, info.value.status
    data = info.value.json()['conversation']
    assert data['history_mode'] == 'page' and data['history_revision'] == revision, data.get('history_mode')
    assert data['history_start'] + len(data['messages']) == before, (data['history_start'], before)
    return data


@check
def history_open_latest_page_and_lazy_detail(c: Ctx):
    page, cid = c.page, c.ids['long']
    reset_history_ui(c)
    start, total, revision = long_head(c)
    assert 0 < start < total and start % 4 == 0, (start, total)
    mark = len(c.requests)
    c.open_conv(TITLE_LONG)
    # 打开只取最近一页：无 before / since 游标，不读完整会话，也不预取任何单条详情。
    queries = history_queries(c, mark)
    assert queries and all(set(q) == set() for q in queries), queries
    assert not full_conversation_gets(c, mark), '打开长会话不应读取完整历史'
    assert not detail_requests(c, mark), '打开时不应预取工具详情'
    assert user_indices(c) == list(range(start, total, 4)), (user_indices(c), start, total)
    expect(page.locator('#thread')).not_to_contain_text(f'长历史第 {start // 4 - 1:02d} 轮提问')
    expect(page.locator('#thread')).to_contain_text(f'长历史第 {total // 4 - 1:02d} 轮提问')
    button = page.locator('.history-older-btn')
    expect(button).to_be_visible()
    expect(button).to_have_text('加载更早的消息')
    # 打开后落在底部；末回合操作条在运行状态查证后才出现（约 42px，当前不会再补滚动），故允许一个操作条高度的余量。
    c.poll(lambda: page.locator('#thread').evaluate(
        'n => n.scrollHeight - n.scrollTop - n.clientHeight') <= 64, desc='打开后定位到底部')
    c.shot('history-latest-page')
    # 预览之外的内容不在页面里。服务端对非 App Block 回执的 tool 消息一律 detail_deferred（含短结果），
    # 因此短结果同样是点击才取：序号 4*12+2 = 50。
    assert TOOL_TAIL not in page.locator('#thread').inner_text()
    mark = len(c.requests)
    with page.expect_request(lambda r: r.method == 'GET' and urlparse(r.url).path.endswith('/history/50')):
        open_tool_detail(c, 'long-call-12')
    expect(page.locator('#toolDetailJson')).to_contain_text('SHORT_RESULT_12')
    assert detail_requests(c, mark) == [(50, str(revision))], detail_requests(c, mark)
    close_tool_detail(c)
    mark = len(c.requests)
    # 长结果：点击详情才读取 /history/<绝对序号>?revision=R，序号 = 窗口起点 + 本地下标。
    last_ordinal = 4 * (total // 4 - 1) + 2
    with page.expect_request(lambda r: r.method == 'GET' and urlparse(r.url).path.endswith(f'/history/{last_ordinal}')) as info:
        open_tool_detail(c, f'long-call-{total // 4 - 1}')
    assert parse_qs(urlparse(info.value.url).query) == {'revision': [str(revision)]}, info.value.url
    expect(page.locator('#toolDetailJson')).to_contain_text(f'{TOOL_TAIL}{total // 4 - 1:02d}')
    assert detail_requests(c, mark) == [(last_ordinal, str(revision))], detail_requests(c, mark)
    c.shot('history-lazy-detail')
    close_tool_detail(c)
    # 再次打开同一卡片复用已加载结果，不重复请求。
    open_tool_detail(c, f'long-call-{total // 4 - 1}')
    expect(page.locator('#toolDetailJson')).to_contain_text(f'{TOOL_TAIL}{total // 4 - 1:02d}')
    assert len(detail_requests(c, mark)) == 1, detail_requests(c, mark)
    close_tool_detail(c)


@check
def history_older_prepend_click_and_wheel(c: Ctx):
    page, cid = c.page, c.ids['long']
    reset_history_ui(c)
    start, total, revision = long_head(c)
    assert (start, total) == (36, 56), (start, total)   # 新种子：56 条 → 页起点 36 → 16 → 0（本检查须先于会改动历史的检查）
    c.open_conv(TITLE_LONG)
    thread = page.locator('#thread')
    # 1) 点击：回到顶部后点「加载更早的消息」，请求游标是 (before=窗口起点, revision)。
    thread.evaluate('(n) => { n.scrollTop = 0; }')   # CSS 为 smooth：等动画真正到顶
    c.poll(lambda: thread.evaluate('(n) => n.scrollTop') == 0, desc='滚到顶部')
    page.wait_for_timeout(200)
    anchor = page.locator(f'.msg-user[data-message-index="{start}"]')
    before_y = anchor.bounding_box()['y'] - thread.bounding_box()['y']
    mark = len(c.requests)
    data = load_older_by_click(c, start, revision)
    older_start = data['history_start']
    assert older_start == start - 20 and len(data['messages']) == 20, (older_start, len(data['messages']))
    assert [m['role'] for m in data['messages']][0] == 'user'
    assert sum(1 for q in history_queries(c, mark) if q.get('before') == str(start)) == 1
    # 只挂载一个更早回合；原先的首个回合位置不跳动（scrollTop 补偿）。
    c.poll(lambda: user_indices(c)[0] == start - 4, desc='更早的一个回合已挂载')
    page.wait_for_timeout(300)
    assert user_indices(c) == list(range(start - 4, total, 4)), user_indices(c)
    after_y = anchor.bounding_box()['y'] - thread.bounding_box()['y']
    assert abs(after_y - before_y) <= 6, (before_y, after_y)
    c.shot('history-older-prepended')
    # 2) 前插后的详情序号仍是绝对序号：新页回合与原最近页回合都保持正确。
    mark = len(c.requests)
    older_ordinal = 4 * (start // 4 - 1) + 2
    open_tool_detail(c, f'long-call-{start // 4 - 1}')
    expect(page.locator('#toolDetailJson')).to_contain_text(f'{TOOL_TAIL}{start // 4 - 1:02d}')
    close_tool_detail(c)
    latest = total // 4 - 1
    open_tool_detail(c, f'long-call-{latest}')
    expect(page.locator('#toolDetailJson')).to_contain_text(f'{TOOL_TAIL}{latest:02d}')
    close_tool_detail(c)
    assert detail_requests(c, mark) == [(older_ordinal, str(revision)), (4 * latest + 2, str(revision))], \
        detail_requests(c, mark)
    # 3) 上滚手势：滚轮连续上滚，挂完内存回合后自动拉取下一页（一次且仅一次），直到起点 0。
    mark = len(c.requests)
    climb_to(c, 0)
    queries = [q for q in history_queries(c, mark) if 'before' in q]
    assert older_start == 16 and [q['before'] for q in queries] == ['16'], (older_start, queries)
    assert all(q['revision'] == str(revision) for q in queries), queries
    expect(page.locator('.history-older-btn')).to_be_hidden()
    assert user_indices(c) == sorted(set(user_indices(c))), '前插后气泡序号应严格递增且不重复'
    assert user_indices(c)[0] == 0
    expect(page.locator('#thread')).to_contain_text('长历史第 00 轮提问')
    # 最早回合的详情：序号 2，不受前面多次前插影响。
    mark = len(c.requests)
    open_tool_detail(c, 'long-call-0')
    expect(page.locator('#toolDetailJson')).to_contain_text(f'{TOOL_TAIL}00')
    close_tool_detail(c)
    assert detail_requests(c, mark) == [(2, str(revision))], detail_requests(c, mark)
    c.shot('history-oldest')


@check
def history_append_delta_with_nonzero_offset(c: Ctx):
    page, cid = c.page, c.ids['long']
    reset_history_ui(c)
    start, total, revision = long_head(c)
    assert start > 0
    c.open_conv(TITLE_LONG)
    assert user_indices(c) == list(range(start, total, 4)), (user_indices(c), start, total)
    mark = len(c.requests)
    page.locator('#input').fill('增量追加验证一')
    with page.expect_response(lambda r: is_history_get(r.request, since_revision=revision, start=start)) as resp:
        with page.expect_request(is_chat_post) as req:
            page.locator('#sendBtn').click()
    body = json.loads(req.value.post_data)
    assert body['operation'] == 'append' and 'message_index' not in body, body
    assert body['expected_history_revision'] == revision and body['content'] == '增量追加验证一'
    c.wait_idle()
    delta = resp.value.json()['conversation']
    assert (delta['history_mode'], delta['history_start'], delta['history_total']) == ('delta', total, total + 2), delta
    assert [m['role'] for m in delta['messages']] == ['user', 'assistant'], delta['messages']
    assert delta['messages'][0]['content'] == '增量追加验证一'
    # 窗口起点不变、尾部追加；没有读取完整会话，也没有退回最近页重置。
    assert user_indices(c) == list(range(start, total, 4)) + [total], user_indices(c)
    expect(page.locator('.msg-assistant').last).to_contain_text('正文：增量追加验证一')
    assert not full_conversation_gets(c, mark)
    assert all('since_revision' in q for q in history_queries(c, mark)), history_queries(c, mark)
    stored = c.conv(cid)
    assert len(stored['messages']) == total + 2 and stored['messages'][total]['content'] == '增量追加验证一'
    assert stored['history_revision'] == delta['history_revision']
    c.shot('history-append-delta')
    # 追加后更早分页使用新版本；前插后的第二次追加，增量游标 start 为新的窗口起点。
    data = load_older_by_click(c, start, stored['history_revision'])
    assert data['history_start'] == start - 20
    revision2 = stored['history_revision']
    mark = len(c.requests)
    page.locator('#input').fill('增量追加验证二')
    with page.expect_response(lambda r: is_history_get(r.request, since_revision=revision2, start=start - 20)) as resp2:
        page.locator('#sendBtn').click()
    c.wait_idle()
    delta2 = resp2.value.json()['conversation']
    assert (delta2['history_mode'], delta2['history_start'], delta2['history_total']) == ('delta', total + 2, total + 4), delta2
    assert user_indices(c)[-2:] == [total, total + 2], user_indices(c)
    assert min(user_indices(c)) >= start - 4
    expect(page.locator('.msg-assistant').last).to_contain_text('正文：增量追加验证二')
    assert not full_conversation_gets(c, mark)
    assert len(c.conv(cid)['messages']) == total + 4


@check
def history_edit_regen_absolute_index_in_offset_window(c: Ctx):
    page, cid = c.page, c.ids['long']
    reset_history_ui(c)
    start, total, _ = long_head(c)
    assert start > 0
    c.open_conv(TITLE_LONG)
    indices = user_indices(c)
    target = indices[len(indices) // 2]
    assert target > start + 4, (target, start)   # 本地下标与绝对序号明显不同
    before = [(m['role'], m['content']) for m in c.conv(cid)['messages']]
    assert before[target][0] == 'user'
    body = edit_user(c, target, '偏移窗口里的编辑')
    assert body['operation'] == 'edit' and body['message_index'] == target, (body['message_index'], target, start)
    assert body['content'] == '偏移窗口里的编辑' and 'messages' not in body
    c.wait_idle()
    after = [(m['role'], m['content']) for m in c.conv(cid)['messages']]
    assert len(after) == target + 2 and after[:target] == before[:target], (len(after), target)
    assert after[target] == ('user', '偏移窗口里的编辑')
    assert user_indices(c)[-1] == target and user_indices(c)[0] >= start
    expect(page.locator('.msg-assistant').last).to_contain_text('正文：偏移窗口里的编辑')
    revision = c.conv(cid)['history_revision']
    with page.expect_request(is_chat_post) as info:
        page.locator('.response-action-retry').last.click()
    retry = json.loads(info.value.post_data)
    assert retry['operation'] == 'regenerate' and retry['message_index'] == target + 1, (retry, target)
    assert retry['expected_history_revision'] == revision
    assert not {'messages', 'content', 'timezone_offset'} & retry.keys()
    c.wait_idle()
    assert [(m['role'], m['content']) for m in c.conv(cid)['messages']] == after
    c.shot('history-edit-regen-window')


@check
def history_edit_regen_absolute_index_after_prepend(c: Ctx):
    page, cid = c.page, c.ids['long']
    reset_history_ui(c)
    start, total, revision = long_head(c)
    assert start >= 24, (start, total)
    c.open_conv(TITLE_LONG)
    data = load_older_by_click(c, start, revision)
    new_start = data['history_start']
    assert new_start == start - 20 and new_start > 0
    climb_to(c, new_start)              # 前插页最前面的回合：绝对序号 = new_start，本地下标 = 0
    before = [(m['role'], m['content']) for m in c.conv(cid)['messages']]
    assert before[new_start][0] == 'user'
    mark = len(c.requests)
    body = edit_user(c, new_start, '前插页里的编辑')
    assert body['operation'] == 'edit' and body['message_index'] == new_start, (body['message_index'], new_start)
    assert body['expected_history_revision'] == revision
    c.wait_idle()
    after = [(m['role'], m['content']) for m in c.conv(cid)['messages']]
    assert len(after) == new_start + 2 and after[:new_start] == before[:new_start]
    assert after[new_start] == ('user', '前插页里的编辑')
    # 编辑点恰为窗口首条：同步后窗口可能重置为服务端最近页（含更早回合），但被编辑的回合必为末尾，序号不变。
    shown = user_indices(c)
    assert shown[-1] == new_start and shown == sorted(set(shown)) and set(shown) <= set(range(0, new_start + 1, 4)), \
        (shown, new_start, history_queries(c, mark))
    expect(page.locator('.msg-assistant').last).to_contain_text('正文：前插页里的编辑')
    edited_revision = c.conv(cid)['history_revision']
    with page.expect_request(is_chat_post) as info:
        page.locator('.response-action-retry').last.click()
    retry = json.loads(info.value.post_data)
    assert retry['operation'] == 'regenerate' and retry['message_index'] == new_start + 1, (retry, new_start)
    assert retry['expected_history_revision'] == edited_revision
    c.wait_idle()
    assert [(m['role'], m['content']) for m in c.conv(cid)['messages']] == after
    c.shot('history-edit-regen-prepended')


# --------------------------------------------------------------------------- runner

def main(argv=None):
    # Windows 控制台可能默认 GBK；失败的 ARIA 快照有 Unicode 图标，不能让汇总器二次崩溃。
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8', errors='backslashreplace')
    parser = argparse.ArgumentParser(description='Workbench v2 浏览器检查（仅限隔离冒烟服务）')
    parser.add_argument('--url', default=None)
    parser.add_argument('--nonce', default=None)
    parser.add_argument('--info-file', type=Path, default=None)
    parser.add_argument('--only', default=None, help='只运行函数名包含该子串的检查')
    args = parser.parse_args(argv)
    url, nonce = args.url or DEFAULT_URL, args.nonce
    if args.info_file:
        info = json.loads(args.info_file.read_text(encoding='utf-8'))
        url, nonce = info['url'], info['nonce']
    ident = identify(url, nonce)
    base = url if url.endswith('/') else url + '/'
    origin = urlparse(base)
    print(f'目标已确认：{base}（pid={ident["pid"]}）', flush=True)
    failures = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(viewport={'width': 1440, 'height': 900}, locale='zh-CN',
                                      timezone_id='Asia/Shanghai', service_workers='block')

        def gate(route):
            target = route.request.url
            if target.startswith(('data:', 'blob:', 'about:')) or urlparse(target).netloc == origin.netloc:
                route.continue_()
            else:
                route.abort()

        context.route('**/*', gate)
        page = context.new_page()
        page.set_default_timeout(15000)
        c = Ctx(page, base, ident)
        def record_request(r):
            c.requests.append((r.method, r.url, r.post_data))
            if r.url.endswith('/api/runs/active'):
                c.active_request_times.append(time.monotonic())
        page.on('request', record_request)
        page.on('response', lambda r: (c.bad.append(r) if r.status >= 400 else None))
        page.on('response', lambda r: setattr(c, 'fonts_ok', c.fonts_ok or ('KaTeX_' in r.url and r.status == 200)))
        page.on('pageerror', lambda e: c.errors.append(str(e)))
        page.on('console', lambda m: c.errors.append(m.text) if m.type == 'error' else None)
        try:
            response = page.goto(base, wait_until='domcontentloaded')
            assert response.status == 200
            expect(page.locator('#convList .conv-item').first).to_be_visible()
            c.shot('home')
            for fn in CHECKS:
                if args.only and args.only not in fn.__name__:
                    continue
                started = time.time()
                try:
                    fn(c)
                    print(f'PASS {fn.__name__} ({time.time() - started:.1f}s)', flush=True)
                except Exception as exc:  # noqa: BLE001 - 汇总所有检查后统一失败
                    failures.append(fn.__name__)
                    print(f'FAIL {fn.__name__}: {type(exc).__name__}: {str(exc)[:600]}', flush=True)
                    traceback.print_exc(limit=3)
                    try:
                        c.shot(f'fail-{fn.__name__}')
                    except Exception:  # noqa: BLE001
                        pass
            if c.bad:
                failures.append('http_errors')
                for r in c.bad[:10]:
                    try:
                        detail = r.text()[:300]
                    except Exception:  # noqa: BLE001
                        detail = '<无法读取响应体>'
                    print(f'FAIL 非预期的 HTTP {r.status} {r.request.method} {r.url} -> {detail}', flush=True)
            else:
                print('PASS 没有 4xx/5xx 响应（含 KaTeX 字体与 smoke_scope 拒绝）', flush=True)
            if c.errors:
                failures.append('browser_errors')
                print('FAIL 浏览器错误：', c.errors[:10], flush=True)
            else:
                print('PASS 没有未捕获的浏览器错误', flush=True)
        finally:
            browser.close()
    if failures:
        print(f'失败项：{failures}', flush=True)
        return 1
    print('全部通过', flush=True)
    return 0


if __name__ == '__main__':
    sys.exit(main())
