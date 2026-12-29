"""Offline Chromium regression: python -B tests/subagent_browser.py [--screenshots DIR]

Requires Jinja2, Playwright and a locally installed Playwright Chromium.
"""

import argparse
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

from personalization_browser import ORIGIN, STATIC, document, serve


# Replace only startup in the in-memory copy. Keep the real stream writer, replay and rail.
FIXTURE = '''
  const agents = [
    {id: 'a', agent_type: 'read', task: '核对窄屏下的布局', model: 'Demo A', effort: 'high'},
    {id: 'b', agent_type: 'work', task: '验证回放时的待办', model: 'Demo B', effort: 'medium'}
  ].map(a => ({...a, group_id: 'g', group_size: 2}));
  const todos = (title, status = 'completed') => [{key: 't1', value: {title, status}}];
  const titles = ['检查卡片宽度', '检查历史快照'];
  const results = ['窄屏布局检查通过。'.repeat(32) + '复核完毕。', '两份快照均可恢复。'];
  const emit = event => dispatchRunEvent(state.activeTurn, event);
  railTabs.select('todo', {user: true});
  window.fixture = {
    open(id) {
      if (state.convId) leaveConversationState();
      state.convId = id;
      state.conv = {id, title: '子代理并行检查'};
      state.role = 'demo';
      state.roles.demo = {display_name: '离线助手'};
      renderAgentRail();
      replayHistory([]);
    },
    begin() {
      detachRun();
      state.controller = new AbortController();
      addUserMsg('请并行检查布局与历史回放。');
      bindTurn(makeTurn(), state.convId);
      emit({type: 'run_start', run_id: 'offline-run'});
    },
    start() {
      emit({type: 'state', namespace: 'todo', data: todos('汇总检查结果', 'in_progress')});
      for (const agent of agents) emit({type: 'subagent', state: 'start', ...agent});
      agents.forEach(({id}, i) => emit({type: 'subagent', id,
        sub: {type: 'state', namespace: 'todo', data: todos(titles[i], 'in_progress')}}));
      return state.activeTurn.writer.drain();
    },
    stream() {
      for (const {id} of agents) {
        const text = id === 'a' ? '检查工作台的容器宽度和卡片边距。' : '比对回放前后的待办、模型和进度。';
        emit({type: 'subagent', id, sub: {type: 'content', content:
          Array.from({length: 28}, (_, i) => `${i + 1}. ${text}`).join('\\n') + '\\n'}});
      }
      state.activeTurn.writer.flush();
    },
    wide() {
      replayHistory(['a', 'b', 'c', 'd'].map(id => ({role: 'subagent', content: JSON.stringify({
        id, group_id: 'wide', group_size: 4, task: '检查 ' + id, events: [], result: '完成'
      })})));
    },
    ask() {
      emit({type: 'question', scope: 'subagent', subagent_id: 'a', id: 'q', question: '继续检查吗？'});
      return state.activeTurn.writer.drain();
    },
    answer() {
      emit({type: 'question_answered', scope: 'subagent', subagent_id: 'a', id: 'q', answer: '继续'});
      agents.forEach(({id}, i) => emit({type: 'subagent', id,
        sub: {type: 'state', namespace: 'todo', data: todos(titles[i])}}));
      return state.activeTurn.writer.drain();
    },
    async finish() {
      agents.forEach((agent, i) => emit({type: 'subagent', state: 'done', ...agent, result: results[i]}));
      emit({type: 'run_end', status: 'done'});
      endTurn(state.activeTurn);
      await state.activeTurn.writer.drain();
      setBusyUI(false);
    },
    replay() {
      state.messages = agents.map((agent, i) => ({role: 'subagent', content: JSON.stringify({
        ...agent, events: [], todos: todos('回放：' + titles[i]), result: results[i]
      })}));
      replayHistory(state.messages);
    },
    legacy() {
      replayHistory([{role: 'subagent', content: JSON.stringify({id: 'old', task: '旧版单任务',
        events: [{type: 'state', namespace: 'todo', data: todos('旧版待办')}], result: '旧版结果'})}]);
    },
    async interrupt() {
      for (const agent of agents) emit({type: 'subagent', state: 'start', ...agent});
      emit({type: 'subagent', state: 'done', ...agents[0], aborted: true, result: '任务中断'});
      endTurn(state.activeTurn);
      await state.activeTurn.writer.drain();
    }
  };
})();'''


def exercise(page, mobile, screenshot):
    loc = page.locator
    group = loc('#thread .subagent-group')
    cards = group.locator('.subagent-card')
    sidebar = loc('#wbTodoBody .wb-subagent')
    badge = loc('#wbBadgeTodo')

    def check_group():
        expect(group).to_have_count(1)
        expect(cards).to_have_count(2)
        expect(group.locator('.subagent-card.collapsed:visible')).to_have_count(2)
        expect(group.locator('.subagent-task')).to_have_count(2)
        expect(group.locator('.subagent-task:visible')).to_have_count(0)

    def check_todos(prefix=''):
        expect(sidebar).to_have_count(2)
        for title in ('检查卡片宽度', '检查历史快照'):
            item = sidebar.filter(has_text=prefix + title).locator('.todo-item')
            expect(item).to_have_count(1)
            expect(item).to_contain_text(prefix + title)
        expect(badge).to_have_text('' if prefix else '0/1')

    page.evaluate("fixture.open('live'); fixture.begin(); fixture.start()")
    check_group()
    check_todos()
    if screenshot:
        page.screenshot(path=screenshot.with_name('active-' + screenshot.name), animations='disabled')
    page.evaluate('fixture.ask()')
    expect(group.locator('.question-card')).to_be_visible()
    expect(sidebar.first).to_contain_text('等待操作')
    page.evaluate('fixture.answer()')
    expect(sidebar.first.locator('.todo-completed')).to_have_count(1)
    page.evaluate('fixture.finish()')
    check_group()
    check_todos()
    if screenshot:
        page.screenshot(path=screenshot, animations='disabled')

    card = cards.filter(has_text='核对窄屏下的布局')
    toggle = card.locator('.subagent-toggle')
    task = card.locator('.subagent-task')
    result = card.locator('.subagent-result')
    collapsed = result.bounding_box() if result.is_visible() else None
    toggle.click()
    expect(task).to_be_visible()
    expect(result).to_be_visible()
    expect(result).to_contain_text('复核完毕。')
    assert not collapsed or collapsed['height'] < result.bounding_box()['height'], 'long result not clipped'
    expect(group.locator('.subagent-card.collapsed')).to_have_count(1)
    toggle.press('Enter')
    expect(task).to_be_hidden()

    if mobile:
        loc('#mAgentBtn').click()
    expect(sidebar.first).to_be_in_viewport()
    overflow = loc('#thread, .subagent-group, .subagent-card, #wbTodoBody, .wb-subagent').evaluate_all('''
        nodes => nodes.filter(n => n.clientWidth && n.scrollWidth > n.clientWidth + 1)
                      .map(n => [n.id || n.className, n.clientWidth, n.scrollWidth])''')
    assert not overflow, (page.viewport_size, overflow)
    if mobile:
        expect(loc('#mAgentBtn')).to_have_attribute('aria-expanded', 'true')
    page.evaluate("document.documentElement.dataset.chatDetail = 'concise'")
    expect(toggle).to_be_hidden()
    sidebar.first.locator('.wb-child-toggle').click()
    expect(sidebar.first.locator('.todo-item')).to_be_visible()
    sidebar.first.locator('.wb-child-jump').click()
    expect(task).to_be_visible()
    expect(toggle).to_be_focused()
    toggle.click()
    expect(task).to_be_hidden()
    page.evaluate("document.documentElement.dataset.chatDetail = 'detailed'")

    page.evaluate("fixture.open('history')")
    expect(sidebar).to_have_count(0)
    page.evaluate('fixture.replay()')
    check_group()
    check_todos('回放：')
    page.evaluate('fixture.legacy()')
    expect(group).to_have_count(0)
    expect(loc('#thread .subagent-card.collapsed')).to_have_count(1)
    expect(sidebar).to_contain_text('旧版待办')
    page.evaluate('fixture.begin()')
    expect(sidebar).to_have_count(0)
    page.evaluate('fixture.interrupt()')
    expect(group.locator('.subagent-card.error')).to_have_count(2)
    expect(group.locator('.subagent-group-count')).to_contain_text('2 未完成')
    expect(loc('#wbTodoBody .wb-subagent.is-error')).to_have_count(2)


def monitor(page, mobile, screenshot):
    page.evaluate("fixture.open('monitor'); fixture.begin(); fixture.start()")
    group = page.locator('#thread .subagent-group')
    all_btn = group.locator('.subagent-all')
    cards = group.locator('.subagent-card')
    panes = group.locator('.subagent-scroll')
    all_btn.click()
    expect(all_btn).to_have_text('全部收起')
    expect(group.locator('.subagent-task[open]')).to_have_count(0)
    page.evaluate('fixture.stream()')
    bottom = '''() => [...document.querySelectorAll('.subagent-scroll')].every(n =>
        n.scrollTop > 20 && n.scrollHeight - n.scrollTop - n.clientHeight < 5)'''
    page.wait_for_function(bottom)
    first, second = [c.bounding_box() for c in (cards.first, cards.last)]
    assert (first['y'] == second['y']) != mobile, (first, second)
    assert abs(first['height'] - second['height']) < 1
    assert panes.first.bounding_box()['height'] <= 421
    if screenshot:
        page.screenshot(path=screenshot.with_name('monitor-' + screenshot.name), animations='disabled')
    panes.first.evaluate('n => n.scrollTop = 15')
    latest = cards.first.locator('.subagent-latest')
    expect(latest).to_be_visible()
    page.evaluate('fixture.stream()')
    page.wait_for_function('''() => {
      const n = document.querySelectorAll('.subagent-scroll')[1];
      return n.scrollHeight - n.scrollTop - n.clientHeight < 5;
    }''')
    assert panes.first.evaluate('n => n.scrollTop') == 15
    latest.click()
    page.wait_for_function(bottom)
    focus = cards.last.locator('.subagent-focus')
    focus.click()
    expect(cards.first).to_be_hidden()
    assert cards.last.bounding_box()['width'] > group.bounding_box()['width'] * .9
    focus.press('Escape')
    expect(cards.first).to_be_visible()
    focus.click()
    page.evaluate('fixture.ask()')
    expect(cards.first.locator('.question-card')).to_be_in_viewport()
    expect(focus).to_have_attribute('aria-pressed', 'false')
    all_btn.click()
    expect(cards.first.locator('.question-card')).to_be_visible()
    page.evaluate('fixture.answer()')
    expect(group.locator('.subagent-card.collapsed')).to_have_count(2)
    all_btn.click()
    page.evaluate('fixture.finish()')
    expect(group.locator('.subagent-card.collapsed')).to_have_count(0)
    page.evaluate('fixture.wide()')
    all_btn.click()
    expect(group.locator('.subagent-card:not(.collapsed)')).to_have_count(4)
    if not mobile:
        seen = set()
        for width in (600, 1540, 1920, 2320):
            page.set_viewport_size({'width': width, 'height': 960})
            page.wait_for_function('''() => document.getAnimations().every(a =>
                a.effect.getTiming().iterations === Infinity || a.playState !== 'running')''')
            available = group.locator('.subagent-grid').bounding_box()['width']
            columns = 1 + sum(available >= limit for limit in (640, 1050, 1400))
            positions = cards.evaluate_all('nodes => nodes.map(n => n.getBoundingClientRect().left)')
            assert len(set(positions)) == columns, (width, available, positions)
            seen.add(columns)
        assert seen == {1, 2, 3, 4}, seen
        page.set_viewport_size({'width': 1440, 'height': 960})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--screenshots', type=Path, metavar='DIR')
    args = parser.parse_args()
    if args.screenshots:
        args.screenshots.mkdir(parents=True, exist_ok=True)
    html = document()
    js = STATIC / 'js'
    app = (js / 'app.js').read_text(encoding='utf-8')
    app = app[:app.index('  window.NyaliAuth.onPreserveDraft(')] + FIXTURE
    scripts = [(js / 'wb' / f'{name}.js').read_text(encoding='utf-8')
               for name in ('usage', 'slash', 'edit', 'files', 'attachments', 'rail', 'subagent', 'tool-output')]
    scripts.extend([app, (js / 'mobile.js').read_text(encoding='utf-8')])
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        for theme in ('classic', 'neo', 'dark', 'prism'):
            mobile = theme in ('dark', 'prism')
            width, height = (390, 844) if mobile else (1440, 960)
            context = browser.new_context(viewport={'width': width, 'height': height}, is_mobile=mobile,
                                          has_touch=mobile, reduced_motion='reduce', offline=True, service_workers='block')
            context.route('**/*', lambda route: serve(route, html))
            page = context.new_page()
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.set_default_timeout(5000)
            page.goto(ORIGIN)
            page.evaluate('''theme => {
              document.documentElement.dataset.theme = theme;
              window.NyaliAuth = {blocked: () => false, handleStreamEvent: () => false};
            }''', theme)
            for script in scripts:
                page.add_script_tag(content=script)
            assert not errors, errors
            page.evaluate('document.fonts.ready.then(() => true)')
            screenshot = None
            if args.screenshots and theme in ('classic', 'dark'):
                screenshot = args.screenshots / f'subagent-{width}x{height}.png'
            exercise(page, mobile, screenshot)
            monitor(page, mobile, screenshot)
            assert not errors, errors
            context.close()
            print(f'PASS subagent {theme} {width}x{height}')
        browser.close()


if __name__ == '__main__':
    main()
