"""Offline Chromium regression: python -B tests/personalization_browser.py [--screenshots DIR]

Requires Jinja2, Playwright and locally installed Chromium for Playwright.
No Flask import, real profile, instance configuration or external requests.
"""

import argparse
import re
from pathlib import Path
from urllib.parse import urlsplit

from jinja2 import Environment, StrictUndefined
from playwright.sync_api import expect, sync_playwright


SERVER = Path(__file__).resolve().parents[1] / 'server'
STATIC = SERVER / 'static'
ORIGIN = 'https://preferences.invalid/'
PAGES = {'appearance': '外观与顶栏', 'type': '字体与排版', 'chat': '对话展示', 'data': '数据目录'}
TABS = '.ny-pref-tabs [role=tab]'
PANELS = 'section.ny-pref-page'
DEFAULTS = dict(theme='classic', font_size='medium', line_width='medium', density='medium',
                detail='standard', brand_name='离线默认', brand_subtitle='示例',
                thinking_labels=['正在思考'], data_dir='.offline')
SAVED = dict(DEFAULTS, brand_name='离线工作台', thinking_labels=['正在梳理'], data_dir='.fixture')


def document():
    template = (SERVER / 'templates/index.html').read_text(encoding='utf-8')
    html = Environment(autoescape=True, undefined=StrictUndefined).from_string(template).render(
        personalization_defaults=DEFAULTS, url_for=lambda endpoint, filename: '/static/' + filename)
    # Keep the real stylesheet order and DOM, but never boot auth, app or the service worker.
    return re.sub(r'<script\b[^>]*>.*?</script>', '', html, flags=re.S | re.I)


def serve(route, html):
    url = route.request.url
    if url == ORIGIN:
        return route.fulfill(content_type='text/html; charset=utf-8', body=html)
    if url.startswith(ORIGIN + 'static/'):
        path = (STATIC / urlsplit(url).path[len('/static/'):]).resolve()
        if STATIC in path.parents and path.suffix in {'.css', '.woff2', '.woff', '.ttf', '.svg', '.png'} and path.is_file():
            return route.fulfill(path=path)
    route.abort()


BOOT = '''saved => {
  const dialog = document.getElementById('sourceDialog');
  dialog.hidden = false;
  dialog.classList.add('show');
  for (const tab of dialog.querySelectorAll('[data-settings-tab]')) {
    const active = tab.dataset.settingsTab === 'personalization';
    tab.classList.toggle('is-active', active);
    tab.setAttribute('aria-selected', String(active));
    tab.tabIndex = active ? 0 : -1;
    document.getElementById(tab.getAttribute('aria-controls')).hidden = !active;
  }
  window.requests = [];
  window.NyaliAuth = {async fetch(url, opts = {}) {
    const method = opts.method || 'GET';
    requests.push([method, url, opts.body ?? null]);
    if (url !== '/api/settings/personalization' || !['GET', 'PATCH'].includes(method))
      throw Error(`Unexpected ${method} ${url}`);
    if (method === 'PATCH') Object.assign(saved, JSON.parse(opts.body));
    return Response.json(saved);
  }};
}'''


def check_layout(page, key):
    # Check before any click can auto-scroll a clipped footer back into view.
    foot = page.locator('.personalization-footer')
    expect(foot).to_be_in_viewport(ratio=0.99)
    height = page.locator('.ny-pref-scroll').bounding_box()['height']
    assert height >= 260, (key, 'content collapsed', height)
    before = foot.bounding_box()['y']
    for bottom in (True, False):
        issues = page.evaluate('''async bottom => {
          const containers = document.querySelectorAll(
            'html,body,#sourceDialog,.source-dialog-panel,#settingsPersonalizationPanel,' +
            '#personalizationForm,#personalizationForm div,#personalizationForm section,' +
            '#personalizationForm fieldset,.ny-pref-tabs,.personalization-footer');
          const issues = [];
          for (const n of containers) {
            if (!n.clientWidth) continue;
            if (n.scrollWidth > n.clientWidth + 1 && !n.closest('.ny-pref-tabs'))
              issues.push([n.id || n.className || n.tagName, n.clientWidth, n.scrollWidth]);
            if (n.scrollHeight > n.clientHeight && /auto|scroll/.test(getComputedStyle(n).overflowY))
              n.scrollTop = bottom ? n.scrollHeight : 0;
          }
          await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
          for (const id of ['personalizationDefaults','personalizationCancel','personalizationSave']) {
            const btn = document.getElementById(id), r = btn.getBoundingClientRect();
            if (r.left < -1 || r.right > innerWidth+1 || r.top < -1 || r.bottom > innerHeight+1 ||
                !btn.contains(document.elementFromPoint(r.x+r.width/2, r.y+r.height/2)))
              issues.push(['footer clipped or covered', id]);
          }
          return issues;
        }''', bottom)
        assert not issues, (page.viewport_size, key, issues)
        assert abs(foot.bounding_box()['y'] - before) <= 1, (key, 'footer moved')


def exercise(page, screenshots):
    loc = page.locator
    root = loc('html')
    tabs = loc(TABS)
    save = loc('#personalizationSave')
    name = loc('input[name=brand_name]')
    labels = loc('textarea[name=thinking_labels]')
    directory = loc('input[name=data_dir]')
    endpoint = '/api/settings/personalization'
    initial = [['GET', endpoint, None]]
    expect(tabs).to_have_count(4)
    expect(loc(PANELS)).to_have_count(4)
    expect(name).to_have_value(SAVED['brand_name'])
    expect(save).to_be_disabled()

    def active(key):
        expect(loc(TABS + '[aria-selected=true]')).to_have_count(1)
        expect(tabs.filter(has_text=PAGES[key])).to_have_attribute('aria-selected', 'true')
        expect(loc(PANELS + ':visible')).to_have_count(1)
        expect(loc(f'{PANELS}[data-page={key}]')).to_be_visible()

    def switch(key):
        tabs.filter(has_text=PAGES[key]).click()
        active(key)

    active('appearance')
    for key in PAGES:
        switch(key)
        check_layout(page, key)
        if screenshots:
            size = page.viewport_size
            page.screenshot(path=screenshots / f"{size['width']}x{size['height']}-{key}.png",
                            animations='disabled')

    def choose(field, value):
        select = loc(f'select[name={field}]')
        if select.count():
            select.select_option(value)
        else:
            radio = loc(f'input[name={field}][value={value}]')
            radio.locator('xpath=ancestor::label').click()
            expect(radio).to_be_checked()

    switch('appearance')
    name.fill('临时标题')
    expect(loc('.brand-name-text')).to_have_text('临时标题')
    choose('theme', 'dark')
    expect(root).to_have_attribute('data-theme', 'dark')
    switch('type')
    copy = loc('.personalization-preview-copy:visible').first
    expect(copy).to_be_visible()
    font_size = 'node => parseFloat(getComputedStyle(node).fontSize)'
    medium = copy.evaluate(font_size)
    choose('font_size', 'large')
    expect(root).to_have_attribute('data-font-size', 'large')
    page.wait_for_function('size => [...document.querySelectorAll(".personalization-preview-copy")]'
                           '.some(n => n.offsetWidth && parseFloat(getComputedStyle(n).fontSize) > size)', arg=medium)
    switch('chat')
    labels.fill('初步分析\n复核中')
    for detail in ('standard', 'concise', 'detailed'):
        choose('detail', detail)
        expect(root).to_have_attribute('data-chat-detail', detail)
        for part, visible in [('trace', detail == 'detailed'), ('stats', detail == 'detailed'),
                              ('tool', detail != 'concise'), ('status', detail != 'detailed')]:
            node = loc('.personalization-preview-' + part).first
            expect(node).to_be_attached()
            if visible:
                expect(node).to_be_visible()
            else:
                expect(node).to_be_hidden()
        expect(loc('.personalization-preview-status').first).to_have_text('初步分析')
    switch('data')
    directory.fill('.draft')
    check_layout(page, 'dirty')
    switch('appearance')
    page.evaluate('NyaliPersonalization.load()')
    expect(name).to_have_value('临时标题')
    expect(directory).to_have_value('.draft')
    expect(labels).to_have_value('初步分析\n复核中')
    assert page.evaluate('NyaliPersonalization.isDirty()')
    loc('#personalizationCancel').click()
    expect(name).to_have_value(SAVED['brand_name'])
    expect(directory).to_have_value(SAVED['data_dir'])
    expect(labels).to_have_value('正在梳理')
    for attr in ('theme', 'font-size', 'chat-detail'):
        expect(root).to_have_attribute('data-' + attr, {'theme': 'classic', 'font-size': 'medium',
                                                       'chat-detail': 'standard'}[attr])
    expect(save).to_be_disabled()
    assert not page.evaluate('NyaliPersonalization.isDirty()')

    # Each invalid control must bring its own page back when saving elsewhere.
    for key, field, bad, good, other in [
        ('appearance', name, '   ', '新标题', 'chat'),
        ('chat', labels, '  \n ', '分析中\n\n复核中', 'data'),
        ('data', directory, '.git', '.shared', 'type'),
    ]:
        switch(key)
        field.fill(bad)
        switch(other)
        save.click()
        active(key)
        expect(field).to_be_visible()
        assert not field.evaluate('n => n.validity.valid')
        assert page.evaluate('requests') == initial
        field.fill(good)

    switch('type')
    # Mix device-only changes with shared changes; the exact PATCH below must exclude both.
    for field, value in [('body', 'serif'), ('height', '1.8')]:
        control = loc(f'section[data-page=type] select[data-font={field}]')
        expect(control).to_be_enabled()
        control.select_option(value)
        expect(control).to_have_value(value)
    choose('font_size', 'large')
    switch('chat')
    choose('detail', 'detailed')
    switch('appearance')
    choose('theme', 'dark')
    check_layout(page, 'save')
    save.click()
    expect(loc('#personalizationStatus')).to_contain_text('已保存')
    expect(save).to_be_disabled()
    assert not page.evaluate('NyaliPersonalization.isDirty()')
    calls = page.evaluate('requests.map(([m,u,b]) => [m,u,b && JSON.parse(b)])')
    patch = dict(theme='dark', font_size='large', detail='detailed', brand_name='新标题',
                 thinking_labels=['分析中', '复核中'], data_dir='.shared')
    assert calls == initial + [['PATCH', endpoint, patch]], calls
    switch('type')
    loc('[data-font=height]').select_option('')
    save.click()
    expect(save).to_be_disabled()
    expect(loc('#personalizationStatus')).to_contain_text('已保存')
    assert page.evaluate('requests.length') == len(calls)
    tabs.nth(1).press('ArrowRight')
    expect(tabs.nth(2)).to_have_attribute('aria-selected', 'true')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--screenshots', type=Path, metavar='DIR')
    args = parser.parse_args()
    if args.screenshots:
        args.screenshots.mkdir(parents=True, exist_ok=True)
    html = document()
    scripts = [(STATIC / 'js' / file).read_text(encoding='utf-8')
               for file in ('fonts.js', 'personalization.js')]
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        for width, height in [(1270, 920), (390, 844)]:
            context = browser.new_context(viewport={'width': width, 'height': height},
                                          is_mobile=width < 600, has_touch=width < 600,
                                          offline=True, service_workers='block', reduced_motion='reduce')
            context.route('**/*', lambda route: serve(route, html))
            page = context.new_page()
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.set_default_timeout(5000)
            page.goto(ORIGIN)
            page.evaluate(BOOT, SAVED)
            for script in scripts:
                page.add_script_tag(content=script)
            page.evaluate('NyaliPersonalization.load()')
            page.evaluate('document.fonts.ready.then(() => true)')
            exercise(page, args.screenshots)
            assert not errors, errors
            context.close()
            print(f'PASS personalization {width}x{height}')
        browser.close()


if __name__ == '__main__':
    main()
