"""强度控件的离线浏览器验收；仅连接 personalization_browser_checks.py --serve 启动的隔离实例。"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import urlopen

from playwright.sync_api import expect, sync_playwright

import workbench_smoke_server as smoke


NAMES = {
    'classic': ['飘絮', '微澜', '流云', '浮光', '星野', '银河', '极光', '星穹'],
    'neo': ['飘絮', '微澜', '流云', '浮光', '星野', '银河', '极光', '星穹'],
    'dark': ['Non', 'Min', 'Low', 'Med', 'Hi', 'Ex', 'Max', 'Ultra'],
    'prism': ['Easy', 'Basic', 'Advanced', 'Expert', 'Master', 'Re: Master', 'Strong', 'UTAGE'],
}
KEYS = ['none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra']
SUFFIXES = [' · none 不思考', ' · minimal', ' · low', ' · medium', ' · high',
            ' · xhigh', ' · max', ' · 深度推理']


def check(info_file: Path, engines: list[str], screenshots: bool = False):
    info = json.loads(info_file.read_text(encoding='utf-8'))
    url = info['url']
    parts = urlsplit(url)
    if parts.scheme != 'http' or parts.hostname != '127.0.0.1' or parts.path != '/' or parts.username:
        raise ValueError('仅允许连接离线回环服务')
    with urlopen(url + '__workbench_smoke__', timeout=3) as response:
        identity = json.load(response)
    cid = identity.get('conversations', {}).get('personalization')
    if identity.get('nonce') != info['nonce'] or identity.get('service') != smoke.SERVICE or not cid:
        raise ValueError('离线验收实例标识不符')
    origin = url.rstrip('/')
    conversation_url = f'{origin}/api/conversations/{cid}'

    with sync_playwright() as playwright:
        for engine in engines:
            browser = getattr(playwright, engine).launch()
            context = browser.new_context(viewport={'width': 1400, 'height': 900},
                                          color_scheme='light', reduced_motion='reduce', service_workers='block')
            context.route('**/*', lambda route: route.continue_() if route.request.url.startswith(origin + '/') else route.abort())
            auth = context.request.get(origin + '/api/auth/status')
            assert auth.ok and auth.json()['mode'] == 'local'
            headers = {'Origin': origin, 'X-CSRF-Token': auth.json()['csrf_token']}
            assert context.request.patch(origin + '/api/settings/personalization', data={'theme': 'classic'}, headers=headers).ok
            assert context.request.patch(conversation_url, data={'effort': 'high', 'thinking': True, 'service_tier': None}, headers=headers).ok
            page = context.new_page()
            page.goto(url)
            expect(page.locator('#thread').get_by_text('卡片应保留交互状态。')).to_be_visible()
            button, slider = page.locator('#effortBtn'), page.locator('#effortSlider')
            expect(button).to_be_enabled()
            page.locator('#effortBtn').click()
            expect(slider).to_be_visible()
            patch = lambda response: response.url == conversation_url and response.request.method == 'PATCH'

            # 每个界面档位都仍向会话发送原有 key / thinking，末档警告只在末档显示。
            for index, (name, key, suffix) in enumerate(zip(NAMES['classic'], KEYS, SUFFIXES), 1):
                with page.expect_response(patch) as pending:
                    slider.fill(str(index))
                body = pending.value.request.post_data_json
                assert pending.value.ok and body['effort'] == key and body['thinking'] is (index != 1), body
                expect(page.locator('#effortName')).to_have_text(name)
                expect(page.locator('#effortPopName')).to_have_text(name + suffix)
                expect(slider).to_have_attribute('aria-valuetext', name + suffix)
                expect(button).to_have_attribute('aria-label', '思考强度：' + name + suffix)
                if index == 8:
                    expect(page.locator('#effortWarn')).to_be_visible()
                    expect(page.locator('#effortWarn')).to_contain_text('可能增加响应时间和费用')
                else:
                    expect(page.locator('#effortWarn')).to_be_hidden()
            with page.expect_response(patch) as pending:
                page.locator('#fastToggle').click()
            assert pending.value.request.post_data_json['service_tier'] == 'priority'
            page.keyboard.press('Escape')
            page.locator('#settingsBtn').click()
            page.locator('#settingsTabPersonalization').click()
            expect(page.locator('#personalizationForm input[name=theme][value=classic]')).to_be_enabled()
            writes = []
            page.on('request', lambda request: writes.append(request.post_data_json)
                    if request.url == conversation_url and request.method == 'PATCH' else None)

            def choose(theme):
                radio = page.locator(f'#personalizationForm input[name=theme][value={theme}]')
                radio.locator('..').click()
                expect(radio).to_be_checked()

            def presentation(theme):
                names = NAMES[theme]
                expect(page.locator('html')).to_have_attribute('data-theme', theme)
                assert page.locator('#effortPop .effort-stops > span').all_text_contents() == names
                expect(page.locator('#effortName')).to_have_text(names[-1])
                expect(page.locator('#effortPopName')).to_have_text(names[-1] + SUFFIXES[-1])
                expect(slider).to_have_value('8')
                expect(slider).to_have_attribute('aria-valuetext', names[-1] + SUFFIXES[-1])
                expect(slider).to_have_attribute('aria-label', f'思考强度：{names[0]}最浅，{names[-1]}最深')
                expect(button).to_have_attribute('aria-label', '思考强度：' + names[-1] + SUFFIXES[-1] + '，GPT Fast 已开启')
                expect(page.locator('#effortWarn')).to_have_text(names[-1] + ' 适合需要更深入推理的复杂任务，可能增加响应时间和费用。')

            presentation('classic')
            for theme in ('dark', 'neo', 'prism'):
                choose(theme)
                presentation(theme)
            choose('system')
            presentation('classic')
            page.emulate_media(color_scheme='dark')
            presentation('dark')
            page.emulate_media(color_scheme='light')
            presentation('classic')
            page.locator('#personalizationCancel').click()
            presentation('classic')
            # 草稿、跟随系统及取消只是重绘，不能触发会话设置写入。
            page.wait_for_timeout(450)
            assert not writes, writes

            choose('prism')
            presentation('prism')
            with page.expect_response(lambda r: r.url == origin + '/api/settings/personalization' and r.request.method == 'PATCH') as pending:
                page.locator('#personalizationSave').click()
            assert pending.value.ok and pending.value.request.post_data_json == {'theme': 'prism'}
            presentation('prism')
            page.get_by_role('button', name='关闭设置').click()
            page.wait_for_timeout(450)
            assert not writes, writes
            page.reload()
            expect(page.locator('#thread').get_by_text('卡片应保留交互状态。')).to_be_visible()
            presentation('prism')

            # PRiSM 八色、白底紫框和 UTAGE 彩色，同时检查 320px 及以上手机不溢出。
            for width in (1400, 390, 360, 320):
                page.set_viewport_size({'width': width, 'height': 900})
                button.click()
                popup = page.locator('#effortPop')
                expect(popup).to_be_visible()
                geometry = popup.evaluate('''pop => {
                    const rect = pop.getBoundingClientRect();
                    const stops = [...pop.querySelectorAll('.effort-stops > span')];
                    const boxes = stops.map(e => e.getBoundingClientRect());
                    return {left: rect.left, right: rect.right, screen: innerWidth,
                      inside: stops.every(e => {const r = e.getBoundingClientRect();
                        return r.left >= rect.left && r.right <= rect.right && e.scrollWidth <= e.clientWidth + 1;}),
                      separate: boxes.every((a, i) => boxes.slice(i + 1).every(b =>
                        a.right <= b.left + 1 || b.right <= a.left + 1 || a.bottom <= b.top + 1 || b.bottom <= a.top + 1))};
                }''')
                assert geometry['left'] >= 0 and geometry['right'] <= width and geometry['inside'] and geometry['separate'], geometry
                styles = popup.locator('.effort-stops > span').evaluate_all('''items => items.map(e => {
                    const s = getComputedStyle(e); return [s.backgroundColor, s.borderTopColor, s.backgroundImage];
                })''')
                assert [s[0] for s in styles[:7]] == [
                    'rgb(9, 88, 169)', 'rgb(18, 112, 65)', 'rgb(255, 222, 56)', 'rgb(189, 36, 60)',
                    'rgb(126, 56, 170)', 'rgb(255, 255, 255)', 'rgb(243, 152, 32)'], styles
                assert styles[5][1] == 'rgb(126, 56, 170)' and 'gradient' in styles[7][2], styles
                if width == 320:
                    for index, name in enumerate(NAMES['prism'], 1):
                        slider.fill(str(index))
                        label = page.locator('#effortName')
                        expect(label).to_have_text(name)
                        expect(slider).to_have_attribute('aria-valuetext', name + SUFFIXES[index - 1])
                        if index < 8:
                            expect(label).to_have_css('background-color', styles[index - 1][0])
                        else:
                            expect(label).to_have_css('background-image', styles[7][2])
                        if index == 6:
                            expect(label).to_have_css('border-top-color', 'rgb(126, 56, 170)')
                        top = button.bounding_box()
                        assert top['x'] >= 0 and top['x'] + top['width'] <= width, top
                if screenshots and width in (1400, 320):
                    page.screenshot(path=info_file.parent / f'effort-{engine}-{width}.png')
                page.keyboard.press('Escape')

            # 命令既支持主题名称，又仍发送原始 key；正文请求也保持原协议。
            page.set_viewport_size({'width': 1400, 'height': 900})
            for name, key in [('Advanced', 'low'), ('Re: Master', 'xhigh'), ('UTAGE', 'ultra')]:
                with page.expect_response(patch) as pending:
                    page.locator('#input').fill('/effort ' + name)
                    page.locator('#input').press('Enter')
                assert pending.value.request.post_data_json['effort'] == key
                expect(page.locator('#effortName')).to_have_text(name)
            with page.expect_request(lambda r: r.url == origin + '/api/chat' and r.method == 'POST') as pending:
                page.locator('#input').fill('强度协议检查')
                page.locator('#input').press('Enter')
            body = pending.value.post_data_json
            assert body['effort'] == 'ultra' and body['thinking'] is True and body['service_tier'] == 'priority', body
            context.close()
            browser.close()
            print(f'EFFORT_BROWSER_{engine.upper()}_OK')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--info-file', required=True, type=Path)
    parser.add_argument('--browser', choices=('chromium', 'firefox', 'webkit'), action='append')
    parser.add_argument('--screenshots', action='store_true')
    args = parser.parse_args()
    check(args.info_file, args.browser or ['chromium'], args.screenshots)
