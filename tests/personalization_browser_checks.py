"""离线浏览器验收：先用本脚本 --serve 启动隔离服务，再以 --info-file 运行。

每轮浏览器检查会将该临时服务的个性化设置重置为默认值；绝不连接生产服务。
需要安装 Playwright 的 Chromium、Firefox、WebKit 浏览器。
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from urllib.parse import urlsplit
from urllib.request import urlopen

import workbench_smoke_server as smoke
from server.settings import DEFAULT_PERSONALIZATION as DEFAULTS

TITLE = '个性化浏览器验收'
BLOCK_ID = 'personalization-browser-probe'
CWD_ROLE = 'personalization-browser-cwd'


class CwdProbePrompt(smoke.OfflinePrompt):
    display_name = '目录选择验收（离线）'
    needs_cwd = True


def seed(original, app, store, root):
    ids = original(app, store, root)
    app.config['PROMPT_REGISTRY'].register(CWD_ROLE, CwdProbePrompt, description='离线检查新建会话的目录选取。')
    cid = store.create(smoke.ROLE, smoke.CLAUDE, 'high', True, title=TITLE, cwd=str(root))['id']
    content = '''<section style="color: var(--viz-text); background: var(--viz-card)"><label>卡片临时状态 <input id="probe-state"></label><button type="button" id="probe-click">点击</button><output id="probe-count">0</output><script>document.getElementById('probe-click').addEventListener('click', () => { const count = document.getElementById('probe-count'); count.textContent = String(Number(count.textContent) + 1); });</script></section>'''
    store.save_messages(cid, [
        {'role': 'user', 'content': '验收设置与卡片。'},
        {'role': 'assistant', 'content': '', 'reasoning_summary': ['普通思考文字和 **加粗思考文字**'],
         'tool_calls': [
             {'id': 'visualize-probe', 'type': 'function', 'function': {
                 'name': 'visualize', 'arguments': json.dumps({'blocks': [{'content': content}]})}},
             {'id': 'grep-probe', 'type': 'function', 'function': {
                 'name': 'grep', 'arguments': json.dumps({'pattern': 'example', 'path': '/tmp'})}},
             {'id': 'failed-probe', 'type': 'function', 'function': {
                 'name': 'read_file', 'arguments': json.dumps({'path': '/missing-example.py'})}},
         ]},
        {'role': 'tool', 'tool_call_id': 'visualize-probe', 'content': json.dumps({
            'ok': True, 'rendered': True, 'language': 'html', 'entrypoint': 'index.html',
            'bundle_version': 1, 'blocks': [{'app_block_id': BLOCK_ID}],
        })},
        {'role': 'tool', 'tool_call_id': 'grep-probe', 'content': json.dumps({
            'ok': True, 'matches': [{'path': 'example.py', 'content': '1:example = 1'}], 'count': 1,
        })},
        {'role': 'tool', 'tool_call_id': 'failed-probe', 'content': '读取失败：示例文件不存在',
         'tool_results': [{'content': '读取失败：示例文件不存在', 'ok': False}]},
        {'role': 'assistant', 'content': '卡片应保留交互状态。'},
    ])
    store.set_state(cid, 'todo', '1', {'title': '验证输入区尺寸', 'status': 'in_progress'})
    store.save_usage(cid, {'tokens': 900, 'hit': 500, 'miss': 300, 'completion': 100,
                           'write': 20, 'total_hit': 500, 'total_miss': 300,
                           'total_completion': 100, 'total_write': 20},
                     model=smoke.CLAUDE, label='验收 Token 组分', context_limit=1000,
                     invocation_id='personalization-browser-usage')
    return {**ids, 'personalization': cid}


# 以计算后的背景色逐层 alpha 合成，再计算 WCAG 相对亮度；色带传入时额外合成于行背景之上。
CONTRAST = r'''(node, barSelector) => {
  const rgba = value => {
    const m = value.match(/[\d.]+/g);
    if (!m || m.length < 3) throw Error('Unsupported color: ' + value);
    return [Number(m[0]), Number(m[1]), Number(m[2]), m.length > 3 ? Number(m[3]) : 1];
  };
  const over = (top, bottom) => {
    const a = top[3] + bottom[3] * (1 - top[3]);
    return a ? [0, 1, 2].map(i => (top[i] * top[3] + bottom[i] * bottom[3] * (1 - top[3])) / a).concat(a) : [0, 0, 0, 0];
  };
  let layers = [], current = node;
  while (current) { layers.push(rgba(getComputedStyle(current).backgroundColor)); current = current.parentElement; }
  let bg = [255, 255, 255, 1];
  for (const layer of layers.reverse()) bg = over(layer, bg);
  if (barSelector) bg = over(rgba(getComputedStyle(document.querySelector(barSelector)).backgroundColor), bg);
  const fg = over(rgba(getComputedStyle(node).color), bg);
  const lum = c => c.slice(0, 3).map(v => v / 255).map(v => v <= .04045 ? v / 12.92 : ((v + .055) / 1.055) ** 2.4)
    .reduce((sum, v, i) => sum + v * [.2126, .7152, .0722][i], 0);
  const a = lum(fg), b = lum(bg);
  return (Math.max(a, b) + .05) / (Math.min(a, b) + .05);
}'''

# 与文本对比度使用相同的逐层合成，检查实际可见底色而非只检查透明子元素。
BACKGROUND_LUMINANCE = CONTRAST.replace(
    'return (Math.max(a, b) + .05) / (Math.min(a, b) + .05);', 'return b;')


def browser_check(info_file, engines, screenshots=False):
    from playwright.sync_api import expect, sync_playwright

    info = json.loads(info_file.read_text(encoding='utf-8'))
    url = info['url']
    parts = urlsplit(url)
    if parts.scheme != 'http' or parts.hostname != '127.0.0.1' or parts.path != '/' or parts.username:
        raise ValueError('仅允许测试脚本启动的回环服务。')
    with urlopen(url + '__workbench_smoke__', timeout=3) as response:
        identity = json.load(response)
    if identity.get('nonce') != info['nonce'] or identity.get('service') != smoke.SERVICE or not identity.get('conversations', {}).get('personalization'):
        raise ValueError('离线验收实例标识不符。')
    origin = url.rstrip('/')

    with sync_playwright() as playwright:
        for engine_name in engines:
            browser = getattr(playwright, engine_name).launch()

            def context(**kwargs):
                ctx = browser.new_context(service_workers='block', reduced_motion='reduce', **kwargs)
                ctx.route('**/*', lambda r: r.continue_() if r.request.url.startswith(origin + '/') else r.abort())
                return ctx

            first = context(viewport={'width': 1400, 'height': 900}, color_scheme='light')
            # 只写已验证 nonce 的隔离临时库，避免上次运行的保存状态影响本轮。
            auth = first.request.get(origin + '/api/auth/status')
            assert auth.ok and auth.json()['mode'] == 'local'
            response = first.request.patch(origin + '/api/settings/personalization', data=DEFAULTS,
                                           headers={'Origin': origin, 'X-CSRF-Token': auth.json()['csrf_token']})
            assert response.ok, f'{engine_name}: 重置临时设置失败: {response.status}'
            # 单页仅拦截首次 GET；重试必须走真实服务，其他页面不受影响。
            retry_page = first.new_page()
            get_attempts = []
            def fail_first_get(route):
                if route.request.method == 'GET':
                    get_attempts.append(route.request.url)
                    if len(get_attempts) == 1:
                        route.fulfill(status=503, content_type='application/json', body='{"error":"临时不可用"}')
                        return
                route.continue_()
            retry_page.route(origin + '/api/settings/personalization', fail_first_get)
            retry_page.goto(url)
            retry_page.locator('#settingsBtn').click()
            retry_page.get_by_role('tab', name='个性化').click()
            expect(retry_page.locator('#personalizationRetry')).to_be_visible()
            expect(retry_page.locator('#personalizationSave')).to_be_disabled()
            expect(retry_page.locator('#personalizationForm select[name=detail]')).to_be_disabled()
            with retry_page.expect_response(lambda res: res.url == origin + '/api/settings/personalization' and res.request.method == 'GET') as retry_response:
                retry_page.locator('#personalizationRetry').click()
            assert retry_response.value.ok and len(get_attempts) == 2
            expect(retry_page.locator('#personalizationForm input[name=theme][value=classic]')).to_be_checked()
            expect(retry_page.locator('#personalizationRetry')).to_be_hidden()
            retry_page.close()
            second = context(viewport={'width': 390, 'height': 844}, color_scheme='light')
            page, peer = first.new_page(), second.new_page()
            for current in (page, peer):
                current.goto(url)
                expect(current.locator('#settingsBtn')).to_be_enabled()
                expect(current.locator('html')).to_have_attribute('data-theme', 'classic')
            # 此夹具最后创建本会话，启动时已自动打开。不要再点同一会话造成第二次历史回放，
            # 否则填完卡片后，异步导航可能把它正常重建，与换肤无关。
            expect(page.locator('#thread').get_by_text('卡片应保留交互状态。')).to_be_visible()
            expect(page.locator('#thread .response-actions').last).to_be_attached()
            frame = page.frame_locator(f'iframe[data-app-block-id="{BLOCK_ID}"]')
            state = frame.locator('#probe-state')
            state.fill('不应被重载')
            frame.locator('#probe-click').click()
            expect(frame.locator('#probe-count')).to_have_text('1')
            block = frame.locator('#app-block-main > section')
            classic_ink = block.evaluate('e => getComputedStyle(e).color')

            def open_settings(current):
                current.locator('#settingsBtn').click()
                current.get_by_role('tab', name='个性化').click()
                expect(current.locator('#personalizationForm input[name=theme][value=classic]')).to_be_enabled()
                expect(current.locator('#personalizationPreview')).to_be_visible()

            def choose(current, name, value):
                if name == 'theme':
                    radio = current.locator(f'#personalizationForm input[type=radio][name="{name}"][value="{value}"]')
                    expect(radio).to_be_enabled()
                    radio.locator('..').click()
                    expect(radio).to_be_checked()
                else:
                    select = current.locator(f'#personalizationForm select[name="{name}"]')
                    expect(select).to_be_enabled()
                    select.select_option(value)
                    expect(select).to_have_value(value)

            def attr(current, name, value):
                expect(current.locator('html')).to_have_attribute('data-' + name, value)

            def token_snapshot():
                page.locator('#ctxBlock').click()
                expect(page.locator('#tokenDialog')).to_be_visible()
                expect(page.locator('.token-ledger-row')).to_have_count(1)
                selectors = ['.token-ledger-columns', '.token-ledger-row', '.token-ledger-bars .is-hit']
                return [page.locator(s).evaluate('(e) => getComputedStyle(e).backgroundColor') for s in selectors]

            classic_token = token_snapshot()
            page.locator('#tokenDialogClose').click()
            open_settings(page)
            preview = page.locator('#personalizationPreview')
            expect(page.locator('.personalization-theme-card')).to_have_count(5)
            expect(page.locator('[data-theme-sample="neo"] img')).to_have_count(0)
            expect(page.locator('[data-theme-sample="prism"]')).to_have_count(1)
            expect(page.locator('.personalization-theme-card').filter(has=page.locator('input[name=theme][value=prism]'))).to_contain_text('PRiSM')
            expect(preview.locator('.personalization-preview-card')).to_have_count(2)
            for label in ('正文字号', '阅读宽度', '内容间距', '对话详情'):
                expect(page.get_by_role('combobox', name=label, exact=True)).to_be_enabled()
            for card in page.locator('.personalization-theme-card').all():
                assert card.evaluate('''e => {
                    const top = e.querySelector('.personalization-theme-overview').getBoundingClientRect();
                    const name = e.querySelector('.personalization-theme-name').getBoundingClientRect();
                    return top.bottom <= name.top + 1 && parseFloat(getComputedStyle(e).borderRadius) > 0;
                }'''), '主题名应位于圆角概览卡的下半部'
            assert page.locator('.personalization-options-list').evaluate('''e =>
                e.getBoundingClientRect().right <= document.querySelector('#personalizationPreview').getBoundingClientRect().left
            '''), '桌面设置应在左、预览在右'
            copy = preview.locator('.personalization-preview-copy')
            trace = preview.locator('.personalization-preview-trace')
            tool = preview.locator('.personalization-preview-tool').first
            failed_tool = preview.locator('.personalization-preview-tool-error')
            stats = preview.locator('.personalization-preview-stats')
            process_status = preview.locator('.personalization-preview-status')
            sample_thread = preview.locator('.personalization-preview-thread')
            def measure():
                return [copy.evaluate('(e) => parseFloat(getComputedStyle(e).fontSize)'),
                        sample_thread.evaluate('(e) => e.getBoundingClientRect().width'),
                        sample_thread.evaluate('(e) => parseFloat(getComputedStyle(e).rowGap)')]

            initial_sample = measure()
            labels = page.locator('#personalizationForm textarea[name=thinking_labels]')
            name_input = page.locator('#personalizationForm input[name=brand_name]')
            subtitle_input = page.locator('#personalizationForm input[name=brand_subtitle]')
            brand_title = page.locator('.brand-name-text')
            brand_subtitle = page.locator('.brand-sub')
            default_labels = '\n'.join(DEFAULTS['thinking_labels'])
            expect(page.locator('#thinkingLabelPreset')).to_have_count(0)
            expect(page.locator('#personalizationForm select[name=detail]')).to_have_value('standard')
            attr(page, 'chat-detail', 'standard')
            expect(labels).to_be_editable()
            expect(labels).to_have_value(default_labels)
            expect(process_status).to_have_text(DEFAULTS['thinking_labels'][0])
            expect(name_input).to_have_value(DEFAULTS['brand_name'])
            expect(subtitle_input).to_have_value(DEFAULTS['brand_subtitle'])
            expect(brand_title).to_have_text(DEFAULTS['brand_name'])
            expect(brand_subtitle).to_have_text(DEFAULTS['brand_subtitle'])
            expect(copy).to_be_visible()
            expect(trace).to_be_hidden()
            expect(tool).to_be_visible()
            expect(failed_tool).to_be_visible()
            expect(stats).to_be_hidden()
            expect(process_status).to_be_visible()
            expect(page.locator('.ctl-sampling')).to_have_count(2)
            for control in page.locator('.ctl-sampling').all():
                expect(control).to_be_hidden()

            # 按 Unicode 码点校验；长文本只截断显示，不挤出顶栏控件。
            topbar_height = page.locator('.topbar').evaluate('e => e.getBoundingClientRect().height')
            name_input.fill('   ')
            assert not name_input.evaluate('e => e.checkValidity()')
            name_input.fill('🐱' * 33)
            assert not name_input.evaluate('e => e.checkValidity()')
            name_input.fill('🐱' * 32)
            assert name_input.evaluate('e => e.checkValidity()')
            subtitle_input.fill('🐱' * 81)
            assert not subtitle_input.evaluate('e => e.checkValidity()')
            subtitle_input.fill('🐱' * 80)
            assert subtitle_input.evaluate('e => e.checkValidity()')
            assert page.locator('.topbar').evaluate('''e => {
                const brand = e.querySelector('.brand').getBoundingClientRect();
                const controls = e.querySelector('.controls').getBoundingClientRect();
                const bounds = e.getBoundingClientRect();
                return e.scrollWidth <= e.clientWidth + 1 && brand.right <= bounds.right + 1 && controls.right <= bounds.right + 1;
            }''')
            assert abs(page.locator('.topbar').evaluate('e => e.getBoundingClientRect().height') - topbar_height) <= 1
            # 桌面中等宽度、详情模式下也不能因品牌文案变长而挤换行。
            choose(page, 'detail', 'detailed')
            for width in (800, 1024):
                page.set_viewport_size({'width': width, 'height': 900})
                name_input.fill(DEFAULTS['brand_name'])
                subtitle_input.fill(DEFAULTS['brand_subtitle'])
                baseline = page.locator('.topbar').evaluate('e => e.getBoundingClientRect().height')
                name_input.fill('🐱' * 32)
                subtitle_input.fill('🐱' * 80)
                assert abs(page.locator('.topbar').evaluate('e => e.getBoundingClientRect().height') - baseline) <= 1
            page.set_viewport_size({'width': 1400, 'height': 900})
            choose(page, 'detail', 'standard')
            choose(page, 'theme', 'prism')
            assert page.locator('.brand').evaluate('''e => {
                const title = e.querySelector('.brand-name').getBoundingClientRect();
                return title.right <= e.getBoundingClientRect().right + 1;
            }''')
            choose(page, 'theme', 'classic')
            subtitle_input.fill('')
            expect(brand_subtitle).to_be_hidden()
            page.locator('#personalizationCancel').click()
            expect(brand_title).to_have_text(DEFAULTS['brand_name'])
            expect(brand_subtitle).to_have_text(DEFAULTS['brand_subtitle'])
            expect(page.locator('#personalizationSave')).to_be_disabled()

            # 自定义按行保存，预览取首行；取消后恢复已保存文案。
            custom_labels = ['正在整理思路……', '正在核对细节……']
            labels.fill('\n'.join(custom_labels))
            with page.expect_response(lambda res: res.url == origin + '/api/settings/personalization' and res.request.method == 'PATCH') as pending:
                page.locator('#personalizationSave').click()
            assert pending.value.ok and pending.value.request.post_data_json == {'thinking_labels': custom_labels}
            expect(process_status).to_have_text(custom_labels[0])
            labels.fill('不应保存的文案')
            page.locator('#personalizationCancel').click()
            expect(labels).to_have_value('\n'.join(custom_labels))
            expect(process_status).to_have_text(custom_labels[0])

            # 文案按纯文本渲染；保存时标题由后端去除首尾空白。
            custom_name = '<b>工具喵</b>'
            custom_subtitle = '<img src=x onerror=alert(1)>'
            name_input.fill('  ' + custom_name + '  ')
            subtitle_input.fill(custom_subtitle)
            expect(brand_title).to_have_text(custom_name)
            expect(brand_subtitle).to_have_text(custom_subtitle)
            expect(page.locator('.brand-name-text b, .brand-sub img')).to_have_count(0)
            with page.expect_response(lambda res: res.url == origin + '/api/settings/personalization' and res.request.method == 'PATCH') as pending:
                page.locator('#personalizationSave').click()
            assert pending.value.ok and pending.value.request.post_data_json == {
                'brand_name': '  ' + custom_name + '  ', 'brand_subtitle': custom_subtitle}
            expect(name_input).to_have_value(custom_name)
            expect(labels).to_have_value('\n'.join(custom_labels))

            # 窄屏重新加载保留标题和手填文案；空小字保存后跨页面仍隐藏。
            peer.reload()
            expect(peer.locator('.brand-name-text')).to_have_text(custom_name)
            expect(peer.locator('.brand-sub')).to_have_text(custom_subtitle)
            open_settings(peer)
            expect(peer.locator('textarea[name=thinking_labels]')).to_have_value('\n'.join(custom_labels))
            peer.locator('input[name=brand_name]').fill('🐱' * 32)
            peer.locator('input[name=brand_subtitle]').fill('🐱' * 80)
            choose(peer, 'theme', 'prism')
            assert peer.locator('.topbar').evaluate('''e => {
                const bounds = e.getBoundingClientRect();
                return e.scrollWidth <= e.clientWidth + 1 &&
                    [...e.children].every(child => child.getBoundingClientRect().right <= bounds.right + 1);
            }''')
            peer.locator('#personalizationCancel').click()
            peer.locator('input[name=brand_subtitle]').fill('')
            expect(peer.locator('.brand-sub')).to_be_hidden()
            with peer.expect_response(lambda res: res.url == origin + '/api/settings/personalization' and res.request.method == 'PATCH') as pending:
                peer.locator('#personalizationSave').click()
            assert pending.value.ok and pending.value.request.post_data_json == {'brand_subtitle': ''}
            peer.reload()
            expect(peer.locator('.brand-name-text')).to_have_text(custom_name)
            expect(peer.locator('.brand-sub')).to_be_hidden()

            # 后续检查详细档的原有内容，单独保存避免影响其他差量断言。
            choose(page, 'detail', 'detailed')
            with page.expect_response(lambda res: res.url == origin + '/api/settings/personalization' and res.request.method == 'PATCH') as pending:
                page.locator('#personalizationSave').click()
            assert pending.value.ok and pending.value.request.post_data_json == {'detail': 'detailed'}
            expect(trace).to_be_visible()
            expect(stats).to_be_visible()
            expect(process_status).to_be_hidden()
            for control in page.locator('.ctl-sampling').all():
                expect(control).to_be_visible()
            # 主题通过真实 label 点击，其他设置使用原生 select。
            expect(page.locator('#personalizationSave')).to_be_disabled()
            choose(page, 'theme', 'dark')
            expect(page.locator('#personalizationSave')).to_be_enabled()
            page.locator('#personalizationCancel').click()
            expect(page.locator('#personalizationSave')).to_be_disabled()
            # 原生单选组的方向键改变选中值，验证同一路径更新草稿。
            classic_radio = page.locator('#personalizationForm input[name=theme][value=classic]')
            classic_radio.focus()
            classic_radio.press('ArrowRight')
            expect(page.locator('#personalizationForm input[name=theme][value=dark]')).to_be_checked()
            expect(page.locator('#personalizationSave')).to_be_enabled()
            attr(page, 'theme', 'dark')
            expect(frame.locator('html')).to_have_attribute('data-theme', 'dark')
            choose(page, 'font_size', 'large')
            attr(page, 'font-size', 'large')
            choose(page, 'line_width', 'wide')
            attr(page, 'line-width', 'wide')
            choose(page, 'density', 'spacious')
            attr(page, 'density', 'spacious')
            expect(sample_thread).not_to_have_css('row-gap', f'{initial_sample[2]:g}px')
            adjusted_sample = measure()
            assert all(after > before for before, after in zip(initial_sample, adjusted_sample)), (initial_sample, adjusted_sample)
            if screenshots:
                page.screenshot(path=info_file.parent / f'personalization-{engine_name}-dark.png')
            choose(page, 'detail', 'standard')
            attr(page, 'chat-detail', 'standard')
            expect(trace).to_be_hidden()
            expect(tool).to_be_visible()
            expect(failed_tool).to_be_visible()
            expect(stats).to_be_hidden()
            expect(process_status).to_be_visible()
            for control in page.locator('.ctl-sampling').all():
                expect(control).to_be_hidden()
            expect(page.locator('#thread .tool-chip[data-call-id="failed-probe"]')).to_be_visible()
            choose(page, 'detail', 'concise')
            expect(trace).to_be_hidden()
            expect(tool).to_be_hidden()
            expect(failed_tool).to_be_hidden()
            expect(stats).to_be_hidden()
            expect(process_status).to_be_visible()
            for control in page.locator('.ctl-sampling').all():
                expect(control).to_be_hidden()
            # 模拟真实卡片在回答后获得 answered 类，等待淡出结束而非仅检查不可见。
            page.locator('#thread').evaluate('''thread => {
                for (const id of ['answered-detail-probe', 'pending-detail-probe']) {
                    const card = document.createElement('div');
                    card.id = id;
                    card.className = 'question-card';
                    card.textContent = id;
                    thread.appendChild(card);
                }
            }''')
            answered = page.locator('#answered-detail-probe')
            unanswered = page.locator('#pending-detail-probe')
            expect(answered).to_be_visible()
            answered.evaluate("e => e.classList.add('answered')")
            expect(answered).to_have_css('display', 'none', timeout=10000)
            expect(unanswered).to_be_visible()
            choose(page, 'detail', 'detailed')
            expect(answered).to_be_visible()
            expect(unanswered).to_be_visible()
            choose(page, 'detail', 'concise')
            expect(answered).to_have_css('display', 'none', timeout=10000)
            answered.evaluate('e => e.remove()')
            unanswered.evaluate('e => e.remove()')
            expect(page.locator('#thread .tool-chip').first).to_be_hidden()
            expect(page.locator('#thread .tool-chip[data-call-id="failed-probe"]')).to_be_hidden()
            expect(state).to_have_value('不应被重载')
            page.locator('#personalizationCancel').click()
            expect(frame.locator('html')).to_have_attribute('data-theme', 'classic')
            expect(page.locator('#thread .tool-chip').first).to_be_visible()
            expect(state).to_have_value('不应被重载')
            expect(stats).to_be_visible()
            expect(failed_tool).to_be_visible()
            expect(page.locator('#thread .tool-chip[data-call-id="failed-probe"]')).to_be_visible()
            expect(page.locator('#personalizationForm select[name=font_size]')).to_have_value('medium')

            # PRiSM 独立预览、取消、保存及跨页面读取；原有沙箱不重载。
            theme_meta = page.locator('meta[name="theme-color"]')
            default_theme_color = theme_meta.get_attribute('content')
            choose(page, 'theme', 'prism')
            attr(page, 'theme', 'prism')
            expect(theme_meta).to_have_attribute('content', '#ffffff')
            expect(frame.locator('html')).to_have_attribute('data-theme', 'prism')
            expect(block).to_have_css('color', copy.evaluate('e => getComputedStyle(e).color'))
            assert copy.evaluate(CONTRAST, None) >= 4.5
            expect(state).to_have_value('不应被重载')
            expect(frame.locator('#probe-count')).to_have_text('1')
            page.locator('#personalizationCancel').click()
            attr(page, 'theme', 'classic')
            expect(theme_meta).to_have_attribute('content', default_theme_color)
            expect(frame.locator('html')).to_have_attribute('data-theme', 'classic')
            choose(page, 'theme', 'prism')
            with page.expect_response(lambda res: res.url == origin + '/api/settings/personalization' and res.request.method == 'PATCH') as pending:
                page.locator('#personalizationSave').click()
            assert pending.value.ok and pending.value.request.post_data_json == {'theme': 'prism'}
            peer.reload()
            attr(peer, 'theme', 'prism')
            open_settings(peer)
            expect(peer.locator('input[name=theme][value=prism]')).to_be_checked()
            expect(peer.locator('#personalizationSave')).to_be_in_viewport()
            assert peer.locator('.personalization-content').evaluate('e => e.scrollWidth <= e.clientWidth + 1')
            if screenshots:
                peer.screenshot(path=info_file.parent / f'prism-{engine_name}-settings-mobile.png')
            peer.get_by_role('button', name='关闭设置').click()
            prism_loaded = first.new_page()
            prism_loaded.goto(url)
            attr(prism_loaded, 'theme', 'prism')
            expect(prism_loaded.locator('meta[name="theme-color"]')).to_have_attribute('content', '#ffffff')
            prism_frame = prism_loaded.frame_locator(f'iframe[data-app-block-id="{BLOCK_ID}"]')
            expect(prism_frame.locator('html')).to_have_attribute('data-theme', 'prism')
            expect(prism_frame.locator('#app-block-main > section')).to_have_css('color', 'rgb(22, 32, 92)')
            # 宽桌面上输入面板应贴齐消息面板，而不是受正文行宽的上限约束。
            prism_loaded.set_viewport_size({'width': 1920, 'height': 1080})
            for viewport in (prism_loaded, peer):
                composer = viewport.locator('#composer')
                composer.scroll_into_view_if_needed()
                panel, box = viewport.locator('#thread').bounding_box(), composer.bounding_box()
                assert abs(panel['x'] - box['x']) <= 1 and abs(panel['width'] - box['width']) <= 1
                editor, toggle = viewport.locator('#input'), viewport.locator('#expandInputBtn')
                draft = '未发送的草稿\n' * 8
                editor.fill(draft)
                toggle.click()
                expect(toggle).to_have_attribute('aria-expanded', 'true')
                toggle.click()
                expect(editor).to_have_value(draft)
                editor.fill('')
            assert prism_loaded.locator('#input').evaluate('''el => {
                const s = getComputedStyle(el);
                return (el.clientHeight - parseFloat(s.paddingTop) - parseFloat(s.paddingBottom)) / parseFloat(s.lineHeight) >= 4;
            }'''), '默认输入区应能写多行，且不会压到发送工具条'
            for call_id, verdict in [('grep-probe', 'success'), ('failed-probe', 'fail')]:
                chip = prism_loaded.locator(f'.tool-chip[data-call-id="{call_id}"]')
                expect(chip).to_have_attribute('data-prism-verdict', verdict)
                badge = chip.locator('.prism-tool-verdict')
                assert badge.evaluate('el => getComputedStyle(el, "::after").content') not in ('none', 'normal', '""')
            prism_loaded.locator('#wbTabTodo').click()
            mark = prism_loaded.locator('.wb-todo-list .todo-in_progress .todo-mark')
            expect(mark).to_be_visible()
            assert mark.evaluate(CONTRAST, None) >= 4.5
            expect(mark).to_have_css('animation-name', 'none')
            prism_loaded.emulate_media(reduced_motion='no-preference')
            expect(mark).not_to_have_css('animation-name', 'none')
            expect(mark).to_have_css('opacity', '1')
            prism_loaded.emulate_media(reduced_motion='reduce')
            if screenshots:
                prism_loaded.screenshot(path=info_file.parent / f'prism-{engine_name}-chat.png')
                prism_loaded.locator('#newChatBtn').click()
                expect(prism_loaded.locator('.pick-card').first).to_be_visible()
                prism_loaded.screenshot(path=info_file.parent / f'prism-{engine_name}-welcome.png')
                prism_loaded.set_viewport_size({'width': 390, 'height': 844})
                prism_loaded.locator('#thread').scroll_into_view_if_needed()
                prism_loaded.screenshot(path=info_file.parent / f'prism-{engine_name}-welcome-mobile.png')
            prism_loaded.close()
            expect(state).to_have_value('不应被重载')
            choose(page, 'theme', 'classic')
            with page.expect_response(lambda res: res.url == origin + '/api/settings/personalization' and res.request.method == 'PATCH') as pending:
                page.locator('#personalizationSave').click()
            assert pending.value.ok and pending.value.request.post_data_json == {'theme': 'classic'}

            # 云铃草稿独立切换、取消，再保存并从另一浏览器上下文读取。
            choose(page, 'theme', 'neo')
            attr(page, 'theme', 'neo')
            expect(frame.locator('html')).to_have_attribute('data-theme', 'neo')
            expect(block).not_to_have_css('color', classic_ink)
            expect(block).to_have_css('color', copy.evaluate('e => getComputedStyle(e).color'))
            expect(state).to_have_value('不应被重载')
            expect(frame.locator('#probe-count')).to_have_text('1')
            page.locator('#personalizationCancel').click()
            attr(page, 'theme', 'classic')
            expect(frame.locator('html')).to_have_attribute('data-theme', 'classic')
            choose(page, 'theme', 'neo')
            with page.expect_response(lambda res: res.url == origin + '/api/settings/personalization' and res.request.method == 'PATCH') as pending:
                page.locator('#personalizationSave').click()
            assert pending.value.ok and pending.value.request.post_data_json == {'theme': 'neo'}
            peer.reload()
            attr(peer, 'theme', 'neo')
            open_settings(peer)
            expect(peer.locator('input[name=theme][value=neo]')).to_be_checked()
            expect(peer.locator('#personalizationForm textarea[name=thinking_labels]')).to_have_value('\n'.join(custom_labels))
            expect(peer.locator('#personalizationSave')).to_be_in_viewport()
            assert peer.locator('.personalization-content').evaluate('e => e.scrollWidth <= e.clientWidth + 1')
            if screenshots:
                page.screenshot(path=info_file.parent / f'cloudbell-{engine_name}-settings.png')
                peer.screenshot(path=info_file.parent / f'cloudbell-{engine_name}-mobile.png')
            peer.get_by_role('button', name='关闭设置').click()
            # 新加载的沙箱继承已保存的云铃主题，已有沙箱则保持交互状态。
            loaded = first.new_page()
            loaded.goto(url)
            attr(loaded, 'theme', 'neo')
            expect(loaded.locator('#thread').get_by_text('卡片应保留交互状态。')).to_be_visible()
            loaded_frame = loaded.frame_locator(f'iframe[data-app-block-id="{BLOCK_ID}"]')
            expect(loaded_frame.locator('html')).to_have_attribute('data-theme', 'neo')
            expect(loaded_frame.locator('#app-block-main > section')).to_have_css('color', block.evaluate('e => getComputedStyle(e).color'))
            loaded.locator('#newChatBtn').click()
            picker = loaded.locator('#emptyState')
            expect(picker.locator('.pick-card').first).to_be_visible()
            expect(picker.locator('img')).to_have_count(0)
            assert picker.evaluate('e => getComputedStyle(e, "::before").backgroundImage') == 'none'
            keys = picker.locator('.pick-key')
            assert keys.count() > 0
            for key in keys.all():
                expect(key).to_be_visible()
            open_settings(loaded)
            for detail in ('standard', 'concise'):
                choose(loaded, 'detail', detail)
                for key in keys.all():
                    expect(key).to_be_hidden()
            choose(loaded, 'detail', 'detailed')
            for key in keys.all():
                expect(key).to_be_visible()
            expect(loaded.locator('#personalizationCancel')).to_be_disabled()
            loaded.get_by_role('button', name='关闭设置').click()
            if screenshots:
                loaded.screenshot(path=info_file.parent / f'cloudbell-{engine_name}-welcome.png')
            loaded.locator(f'.pick-card[data-key="{CWD_ROLE}"]').click()
            title = loaded.locator('#cwdPickerTitle')
            expect(title).to_be_visible()
            assert title.evaluate(CONTRAST, None) >= 4.5
            loaded.close()
            expect(state).to_have_value('不应被重载')
            expect(frame.locator('#probe-count')).to_have_text('1')
            page.get_by_role('button', name='关闭设置').click()
            expect(page.locator('#sourceDialog')).to_be_hidden()
            frame.locator('#probe-click').click()
            expect(frame.locator('#probe-count')).to_have_text('2')
            # 在实际页面上检查颜色对比度，并从工作台进入相应弹窗。
            def neo_contrast(element):
                expect(element).to_be_visible()
                ratio = element.evaluate(CONTRAST, None)
                assert ratio >= 4.5, f'{engine_name}: 云铃文本对比度 {ratio:.2f}'
            neo_contrast(page.locator('#thread').get_by_text('卡片应保留交互状态。'))
            neo_contrast(frame.locator('#probe-click'))
            if screenshots:
                page.screenshot(path=info_file.parent / f'cloudbell-{engine_name}-chat.png')
            page.locator('#ctxBlock').click()
            expect(page.locator('#tokenDialog')).to_be_visible()
            for small in page.locator('.token-ledger-row small').all():
                for bar in ('.token-ledger-bars .is-hit', '.token-ledger-bars .is-miss', '.token-ledger-bars .is-out'):
                    ratio = small.evaluate(CONTRAST, bar)
                    assert ratio >= 4.5, f'{engine_name}: 云铃 Token 对比度 {ratio:.2f}'
            page.locator('#tokenDialogClose').click()
            page.locator('#thread .tool-chip[data-call-id="visualize-probe"]').click()
            for selector in ('#toolDetailParams', '#toolDetailSummary', '#toolDetailJson'):
                neo_contrast(page.locator(selector))
            page.locator('#toolDetailClose').click()
            page.locator('#wbTabContext').click()
            expect(page.locator('#wbPanelContext')).to_be_visible()
            page.locator('#modelSelBtn').click()
            neo_contrast(page.locator('#modelDialogTitle'))
            page.locator('#modelDialog [data-model-close]').last.click()
            page.locator('#attachBtn').click()
            page.locator('#attachServerBtn').click()
            neo_contrast(page.locator('.file-picker .cwd-browser-title'))
            page.locator('.file-picker .cwd-picker-close').click()
            open_settings(page)
            # system 只随系统在经典和暗黑间切换，不能解析为 neo。
            choose(page, 'theme', 'system')
            page.emulate_media(color_scheme='light')
            attr(page, 'theme', 'classic')
            expect(frame.locator('html')).to_have_attribute('data-theme', 'classic')
            page.emulate_media(color_scheme='dark')
            attr(page, 'theme', 'dark')
            expect(frame.locator('html')).to_have_attribute('data-theme', 'dark')
            for name, value in [('font_size', 'large'), ('line_width', 'wide'),
                                ('density', 'spacious'), ('detail', 'concise')]:
                choose(page, name, value)
            expected_patch = {'theme': 'system', 'font_size': 'large', 'line_width': 'wide',
                              'density': 'spacious', 'detail': 'concise'}
            # 保存失败保留草稿，重试仍提交同一差量；不改变真实服务。
            def fail_patch(route):
                if route.request.method == 'PATCH':
                    route.fulfill(status=503, content_type='application/json', body='{"error":"保存暂不可用"}')
                else:
                    route.continue_()
            page.route(origin + '/api/settings/personalization', fail_patch)
            page.locator('#personalizationSave').click()
            expect(page.locator('#personalizationStatus')).to_contain_text('保存失败')
            expect(page.locator('#personalizationSave')).to_be_enabled()
            expect(page.locator('#personalizationForm select[name=detail]')).to_have_value('concise')
            page.unroute(origin + '/api/settings/personalization', fail_patch)
            with page.expect_response(lambda res: res.url == origin + '/api/settings/personalization' and res.request.method == 'PATCH') as pending:
                page.locator('#personalizationSave').click()
            result = pending.value
            assert result.ok and result.request.post_data_json == expected_patch
            expect(page.get_by_text('设置已保存。')).to_be_visible()
            expect(state).to_have_value('不应被重载')
            attr(peer, 'chat-detail', 'detailed')
            peer.reload()
            attr(peer, 'chat-detail', 'concise')
            attr(peer, 'theme', 'classic')
            open_settings(peer)
            expect(peer.locator('#personalizationSave')).to_be_in_viewport()
            assert peer.locator('.personalization-content').evaluate('(e) => e.scrollWidth <= e.clientWidth + 1'), '窄屏不得横向溢出'
            assert peer.locator('.personalization-options-list').evaluate('''e =>
                e.getBoundingClientRect().bottom <= document.querySelector('#personalizationPreview').getBoundingClientRect().top
            '''), '窄屏应先设置、后预览'
            peer.locator('.personalization-preview-card').last.scroll_into_view_if_needed()
            expect(peer.locator('#personalizationSave')).to_be_in_viewport()
            assert peer.locator('.personalization-preview-card').last.evaluate('''e =>
                e.getBoundingClientRect().bottom <= document.querySelector('.personalization-footer').getBoundingClientRect().top + 1
            '''), '预览末尾不能被固定保存区遮挡'
            if screenshots:
                peer.screenshot(path=info_file.parent / f'personalization-{engine_name}-mobile.png')
            for name, value in expected_patch.items():
                if name == 'theme':
                    expect(peer.locator(f'#personalizationForm input[name="{name}"][value="{value}"]')).to_be_checked()
                else:
                    expect(peer.locator(f'#personalizationForm select[name="{name}"]')).to_have_value(value)
            peer.locator('#personalizationDefaults').click()
            attr(peer, 'chat-detail', 'standard')
            expect(peer.locator('#personalizationForm textarea[name=thinking_labels]')).to_have_value(default_labels)
            expect(peer.locator('.personalization-preview-status')).to_have_text(DEFAULTS['thinking_labels'][0])
            expect(peer.locator('.brand-name-text')).to_have_text(DEFAULTS['brand_name'])
            expect(peer.locator('.brand-sub')).to_have_text(DEFAULTS['brand_subtitle'])
            peer.locator('#personalizationCancel').click()
            attr(peer, 'chat-detail', 'concise')
            expect(peer.locator('#personalizationForm textarea[name=thinking_labels]')).to_have_value('\n'.join(custom_labels))
            expect(peer.locator('.brand-name-text')).to_have_text(custom_name)
            expect(peer.locator('.brand-sub')).to_be_hidden()
            # 窄屏也必须能通过原生下拉框操作并保存单字段 PATCH。
            choose(peer, 'density', 'compact')
            with peer.expect_response(lambda res: res.url == origin + '/api/settings/personalization' and res.request.method == 'PATCH') as pending:
                peer.locator('#personalizationSave').click()
            assert pending.value.ok and pending.value.request.post_data_json == {'density': 'compact'}

            # 保存详细模式，避免关闭设置时丢弃草稿；system 在此页面解析为暗黑。
            choose(page, 'detail', 'detailed')
            with page.expect_response(lambda res: res.url == origin + '/api/settings/personalization' and res.request.method == 'PATCH') as pending:
                page.locator('#personalizationSave').click()
            assert pending.value.ok and pending.value.request.post_data_json == {'detail': 'detailed'}
            page.get_by_role('button', name='关闭设置').click()
            dark_token = token_snapshot()
            assert all(a != b for a, b in zip(classic_token, dark_token)), (engine_name, classic_token, dark_token)
            for small in page.locator('.token-ledger-row small').all():
                for bar in ('.token-ledger-bars .is-hit', '.token-ledger-bars .is-miss', '.token-ledger-bars .is-out'):
                    ratio = small.evaluate(CONTRAST, bar)
                    assert ratio >= 4.5, f'{engine_name}: token 小字与 {bar} 对比度 {ratio:.2f}'
            page.locator('#tokenDialogClose').click()
            page.locator('#thread .tool-chip[data-call-id="visualize-probe"]').click()
            expect(page.locator('#toolDetailDialog')).to_be_visible()
            for selector in ('#toolDetailParams', '#toolDetailSummary', '#toolDetailJson'):
                element = page.locator(selector)
                expect(element).to_be_visible()
                ratio = element.evaluate(CONTRAST, None)
                assert ratio >= 4.5, f'{engine_name}: {selector} 对比度 {ratio:.2f}'
            expect(page.locator('#toolDetailJson')).to_contain_text('rendered')
            page.locator('#toolDetailClose').click()
            page.locator('#thread .tool-chip[data-call-id="grep-probe"]').click()
            expect(page.locator('#toolDetailJson')).to_contain_text('example.py')
            expect(page.locator('#toolDetailJsonTitle')).to_have_text('结果源码')
            page.locator('#toolDetailViewToggle').click()
            expect(page.locator('#toolDetailJsonTitle')).to_have_text('结果原始 JSON')
            expect(page.locator('#toolDetailJson')).to_contain_text('matches')
            page.locator('#toolDetailClose').click()
            page.locator('#thread .reasoning-summary-head').first.click()
            thought = page.locator('#thread .reasoning-summary-text').first
            expect(thought).to_be_visible()
            expect(thought.locator('strong')).to_have_text('加粗思考文字')
            for element in (thought, thought.locator('strong')):
                ratio = element.evaluate(CONTRAST, None)
                assert ratio >= 4.5, f'{engine_name}: 思考文本对比度 {ratio:.2f}'
            expect(state).to_have_value('不应被重载')

            def dark_surface(selector, text_selector=None):
                element = page.locator(selector).first
                expect(element).to_be_visible()
                luminance = element.evaluate(BACKGROUND_LUMINANCE, None)
                assert luminance < .25, f'{engine_name}: {selector} 合成背景亮度 {luminance:.3f}'
                if text_selector:
                    text = element.locator(text_selector).first
                    expect(text).to_be_visible()
                    ratio = text.evaluate(CONTRAST, None)
                    assert ratio >= 4.5, f'{engine_name}: {selector} {text_selector} 对比度 {ratio:.2f}'

            # 实际会话中的工作台、命令浮层、附件入口和模型弹窗。
            dark_surface('#agentProgressCard')
            page.locator('#wbTabContext').click()
            dark_surface('#wbPanelContext')
            page.locator('#input').fill('/')
            dark_surface('#skillSlashMenu')
            page.locator('#input').fill('')
            page.locator('#attachBtn').click()
            dark_surface('#attachMenu', '#attachUploadBtn strong')
            page.locator('#attachServerBtn').click()
            dark_surface('.file-picker', '.cwd-browser-title')
            expect(page.locator('.file-picker .cwd-browser-address-input')).to_be_visible()
            page.locator('.file-picker .cwd-picker-close').click()
            expect(page.locator('.file-picker')).to_be_hidden()
            page.locator('#modelSelBtn').click()
            dark_surface('#modelDialog .model-dialog-panel', '#modelDialogTitle')
            expect(page.locator('#modelDialog .model-row')).to_have_count(2)
            page.locator('#modelDialog [data-model-close]').last.click()
            expect(page.locator('#modelDialog')).to_be_hidden()

            # 使用专门需要目录的离线角色，从真实按钮进入目录选择。
            roles = first.request.get(origin + '/api/roles')
            assert roles.ok and roles.json()['roles'][CWD_ROLE]['needs_cwd'] is True
            page.locator('#newChatBtn').click()
            role_card = f'.pick-card[data-key="{CWD_ROLE}"]'
            dark_surface(role_card, '.pick-name')
            page.locator(role_card).click()
            dark_surface('.cwd-picker', '.cwd-picker-title')
            dark_surface('.cwd-picker-selection', '.cwd-picker-selection-name')
            dark_surface('.cwd-picker-foot')
            if screenshots:
                page.screenshot(path=info_file.parent / f'personalization-{engine_name}-cwd.png')
            page.locator('.cwd-picker-open').click()
            expect(page.locator('.cwd-picker.is-browser')).to_be_visible()
            dark_surface('.cwd-picker.is-browser', '.cwd-browser-title')
            expect(page.locator('.cwd-picker.is-browser .cwd-browser-address-input')).to_be_visible()
            page.locator('.cwd-picker-close').click()
            expect(page.locator('.cwd-picker')).to_be_hidden()
            # 只有显式保存恢复默认才覆盖已保存的手填文案与顶栏。
            peer.locator('#personalizationDefaults').click()
            with peer.expect_response(lambda res: res.url == origin + '/api/settings/personalization' and res.request.method == 'PATCH') as pending:
                peer.locator('#personalizationSave').click()
            assert pending.value.ok and pending.value.json() == DEFAULTS
            peer.reload()
            expect(peer.locator('.brand-name-text')).to_have_text(DEFAULTS['brand_name'])
            expect(peer.locator('.brand-sub')).to_have_text(DEFAULTS['brand_subtitle'])
            open_settings(peer)
            expect(peer.locator('textarea[name=thinking_labels]')).to_have_value(default_labels)
            first.close()
            second.close()
            browser.close()
            print(f'PERSONALIZATION_BROWSER_{engine_name.upper()}_OK')
    print('PERSONALIZATION_BROWSER_OK')


if __name__ == '__main__':
    if sys.argv[1:2] == ['--serve']:
        base_seed = smoke.seed
        smoke.seed = lambda app, store, root: seed(base_seed, app, store, root)
        raise SystemExit(smoke.main(sys.argv[2:]))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--info-file', required=True, type=Path)
    parser.add_argument('--browser', choices=('chromium', 'firefox', 'webkit'), action='append')
    parser.add_argument('--screenshots', action='store_true', help='将桌面和窄屏截图写到 info 文件所在目录')
    args = parser.parse_args()
    browser_check(args.info_file, args.browser or ['chromium'], args.screenshots)
