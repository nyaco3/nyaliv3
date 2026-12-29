"""Offline Persistent scene regression: python -B tests/persistent_browser.py [--screenshots DIR]."""

import argparse
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

from personalization_browser import DEFAULTS, ORIGIN, STATIC, document, serve


# Keep the real effort control and run dispatcher; replace only startup in memory.
FIXTURE = '''
  state.convId = 'sample';
  state.conv = {id: state.convId, title: '观星手册'};
  state.conversations = [state.conv];
  state.role = 'demo';
  state.roles.demo = {display_name: '离线助手'};
  renderAgentRail();
  replayHistory([{role: 'user', content: '把观星手册整理成离线版。'},
                 {role: 'assistant', content: '我会保留原来的目录和星图，把外链图片换成本地文件。'}]);
  window.restoreEffort = key => { els.effortSel.value = key; };
  window.runEvent = type => {
    if (!state.activeTurn) {
      state.controller = new AbortController();
      bindTurn(makeTurn(), state.convId);
    }
    dispatchRunEvent(state.activeTurn, {type, run_id: 'offline', status: 'done'});
  };
  window.connection = message => showConnectionState(state.activeTurn, message);
  window.cancelSample = cancelCurrentRun;
  window.leaveRun = () => { detachRun(); setBusyUI(false); };
})();'''


def exercise(page, mobile, shots):
    loc = page.locator
    page.clock.set_fixed_time('2026-05-01T18:30:00Z')
    page.goto(ORIGIN)
    page.evaluate('''defaults => {
      window.NyaliAuth = {blocked: () => false, handleStreamEvent: () => false,
                          fetch: async () => Response.json({...defaults, theme:'system'})};
    }''', DEFAULTS)
    for name in ('marked.umd.js', 'purify.min.js'):
        page.add_script_tag(path=STATIC / 'vendor' / name)
    js = STATIC / 'js'
    for name in ('usage', 'slash', 'edit', 'files', 'attachments', 'rail', 'subagent', 'tool-output'):
        page.add_script_tag(path=js / 'wb' / f'{name}.js')
    page.add_script_tag(path=js / 'fonts.js')
    page.add_script_tag(path=js / 'personalization.js')
    app = (js / 'app.js').read_text(encoding='utf-8')
    page.add_script_tag(content=app[:app.index('  window.NyaliAuth.onPreserveDraft(')] + FIXTURE)
    page.add_script_tag(path=js / 'mobile.js')
    page.evaluate('NyaliPersonalization.load()')
    root = loc('html')
    slider = loc('#effortSlider')
    live = loc('html[data-persistent-live]')
    sky = loc('.persistent-sky')
    expect(sky).to_be_hidden()
    loc('#mParamsBtn' if mobile else '#effortBtn').click()
    expect(slider).to_be_visible()
    if mobile:
        expect(loc('#topControls')).to_be_focused()
        slider.focus()
    expect(slider).to_be_focused()
    page.keyboard.press('End')
    expect(slider).to_have_value('8')
    expect(loc('#reasoningDeadline')).to_be_visible()
    expect(sky).to_be_visible()
    expect(live).to_have_count(0)
    assert page.evaluate('document.documentElement.hasAttribute("data-sky-entry")')
    if shots:
        page.wait_for_timeout(560)
        page.screenshot(path=shots / f'slider-{page.viewport_size["width"]}.png')
    slider.press('ArrowLeft')
    expect(sky).to_be_hidden()
    page.evaluate("restoreEffort('persistent')")
    assert not page.evaluate('document.documentElement.hasAttribute("data-sky-entry")')
    if mobile:
        loc('#mParamsClose').click()
    else:
        slider.press('Escape')
    page.emulate_media(color_scheme='dark')
    expect(root).to_have_attribute('data-theme', 'dark')
    page.emulate_media(color_scheme='light')
    expect(root).to_have_attribute('data-theme', 'classic')
    colors = set()
    for hour in ('06:30', '12:00', '18:30', '23:00'):
        page.clock.set_fixed_time(f'2026-05-01T{hour}:00Z')
        page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        colors.add(sky.evaluate('s => getComputedStyle(s).backgroundImage'))
    assert len(colors) == 4, colors
    page.evaluate("runEvent('run_start')")
    expect(live).to_have_count(1)
    expect(slider).to_be_disabled()
    for theme in ('classic', 'dark', 'neo', 'prism'):
        page.evaluate('''t => {
          document.documentElement.dataset.theme = t;
          dispatchEvent(new CustomEvent('nyali:personalization', {detail:{theme:t}}));
        }''', theme)
        expect(loc('.sky-' + theme)).to_be_visible()
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        assert sky.evaluate('s => getComputedStyle(s).backgroundImage') != 'none'
        dot = loc('#mParamsBtn .effort-dot' if mobile else '#effortBtn .effort-dot')
        assert dot.evaluate('s => getComputedStyle(s,"::before").backgroundImage') != 'none'
        assert loc('#effortPop .effort-track-fill').evaluate('s => getComputedStyle(s).backgroundImage') != 'none'
        expect(loc('.composer .persistent-glint')).to_be_visible()
        assert page.evaluate('document.getAnimations().some(a => a.animationName === "sky-sweep")')
        if shots:
            page.wait_for_timeout(250)
            page.screenshot(path=shots / f'{theme}-{page.viewport_size["width"]}.png')
        print('PASS', theme, page.viewport_size)
    page.evaluate('''() => {
        Object.defineProperty(document, 'hidden', {value:true, configurable:true});
        document.dispatchEvent(new Event('visibilitychange'));
    }''')
    assert loc('.sky-glints').evaluate('g => getComputedStyle(g).animationPlayState') == 'paused'
    page.evaluate("delete document.hidden; document.dispatchEvent(new Event('visibilitychange'))")
    expect(loc('.sky-glints')).to_have_css('animation-play-state', 'running')
    page.evaluate("connection('正在重连')")
    expect(live).to_have_count(0)
    page.evaluate("connection('')")
    expect(live).to_have_count(1)
    page.evaluate("runEvent('run_wait')")
    expect(live).to_have_count(0)
    expect(loc('.composer .persistent-glint')).to_be_hidden()
    page.evaluate("runEvent('run_start')")
    expect(live).to_have_count(1)
    page.emulate_media(reduced_motion='reduce')
    assert not page.evaluate('document.getAnimations().some(a => a.animationName?.startsWith("sky-"))')
    page.evaluate("runEvent('run_end')")
    expect(live).to_have_count(0)
    page.evaluate("leaveRun(); runEvent('run_start'); cancelSample()")
    expect(live).to_have_count(0)
    expect(slider).to_be_disabled()
    page.evaluate("leaveRun(); runEvent('run_start'); leaveRun()")
    expect(live).to_have_count(0)
    expect(sky).to_be_visible()
    page.evaluate("restoreEffort('max')")
    expect(sky).to_be_hidden()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--screenshots', type=Path)
    shots = parser.parse_args().screenshots
    if shots:
        shots.mkdir(exist_ok=True, parents=True)
    html = document()
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        for width, height in ((1440, 920), (1024, 720), (390, 844)):
            mobile = width < 760
            context = browser.new_context(offline=True, service_workers='block', timezone_id='UTC',
                                          viewport={'width': width, 'height': height}, is_mobile=mobile, has_touch=mobile)
            context.route('**/*', lambda route: serve(route, html))
            page = context.new_page()
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.set_default_timeout(5000)
            exercise(page, mobile, shots)
            assert not errors, errors
            context.close()
        browser.close()


if __name__ == '__main__':
    main()
