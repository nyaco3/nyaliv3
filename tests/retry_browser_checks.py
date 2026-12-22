"""仅操作 tests/retry_smoke_server.py 的离线页面，无 JS 注入或真实模型。

先启动独立冒烟服务，再运行 python tests/retry_browser_checks.py。
所有点击只在固定回环端口的临时资源上发生。
"""
from pathlib import Path
from playwright.sync_api import sync_playwright, expect

URL = 'http://127.0.0.1:15024/'
ARTIFACTS = Path(__file__).parent / 'artifacts'


def main():
    ARTIFACTS.mkdir(exist_ok=True)
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={'width': 1280, 'height': 850})
        page.set_default_timeout(15000)
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        try:
            response = page.goto(URL, wait_until='domcontentloaded')
            assert response.status == 200 and page.url == URL
            # DOMContentLoaded 时输入框已存在，但会话/模型配置仍在异步恢复。
            expect(page.locator('#modelSelBtn')).to_contain_text('离线 Claude')
            expect(page.locator('#thread')).to_contain_text('离线重试冒烟（无工具）')
            expect(page.locator('#input')).to_be_enabled()
            page.locator('#input').fill('离线检查模型挂起恢复')
            page.locator('#sendBtn').click()
            cards = page.locator('.question-card')
            expect(cards.last).to_contain_text('模型请求暂停')
            expect(cards.last.get_by_role('button', name='继续重试', exact=True)).to_be_enabled()
            expect(cards.last.get_by_role('button', name='跳过断点前的推理状态后重试', exact=True)).to_be_enabled()
            page.screenshot(path=str(ARTIFACTS / 'retry-pending.png'), full_page=True)
            page.reload(wait_until='domcontentloaded')
            expect(cards.last.get_by_role('button', name='跳过断点前的推理状态后重试', exact=True)).to_be_enabled()
            cards.last.get_by_role('button', name='跳过断点前的推理状态后重试', exact=True).click()
            expect(page.locator('#thread')).to_contain_text('离线续写成功')
            expect(page.locator('#input')).to_be_enabled()
            print('PASS pending -> reload -> explicit reasoning replay downgrade -> continuation', flush=True)

            page.locator('#input').fill('再次触发离线失败')
            page.locator('#sendBtn').click()
            expect(cards.last.get_by_role('button', name='继续重试', exact=True)).to_be_enabled()
            previous_count = cards.count()
            cards.last.get_by_role('button', name='继续重试', exact=True).click()
            expect(cards).to_have_count(previous_count + 1)
            expect(cards.last.get_by_role('button', name='停止本轮任务', exact=True)).to_be_enabled()
            for old in cards.all()[:-1]:
                for button in old.get_by_role('button').all():
                    expect(button).to_be_disabled()
            cards.last.get_by_role('button', name='停止本轮任务', exact=True).click()
            expect(page.locator('#input')).to_be_enabled()
            expect(cards.last.get_by_role('button', name='停止本轮任务', exact=True)).to_be_disabled()
            print('PASS retry -> pending again -> old cards disabled -> stop root', flush=True)

            page.locator('#settingsBtn').click()
            page.get_by_role('button', name='编辑模型 离线 Claude', exact=True).click()
            group = page.locator('[data-field="reasoning_compatibility_group"]')
            if group.input_value():
                group.fill('')
                page.get_by_role('button', name='保存模型', exact=True).click()
                expect(page.locator('#sourceFormStatus')).to_contain_text('已保存')
                page.get_by_role('button', name='编辑模型 离线 Claude', exact=True).click()
            expect(group).to_have_value('')
            assert group.get_attribute('maxlength') == '64'
            group.fill('离线兼容组')
            page.get_by_role('button', name='保存模型', exact=True).click()
            expect(page.locator('#sourceFormStatus')).to_contain_text('已保存')
            page.get_by_role('button', name='编辑模型 离线 Claude', exact=True).click()
            expect(group).to_have_value('离线兼容组')
            page.screenshot(path=str(ARTIFACTS / 'retry-group-settings.png'), full_page=True)
            group.fill('')
            page.get_by_role('button', name='保存模型', exact=True).click()
            expect(page.locator('#sourceFormStatus')).to_contain_text('已保存')
            page.get_by_role('button', name='编辑模型 离线 Claude', exact=True).click()
            expect(group).to_have_value('')
            print('PASS compatibility group: initial empty -> save Chinese -> edit -> clear', flush=True)
            assert not errors, errors
            print('PASS no uncaught browser errors', flush=True)
        finally:
            browser.close()


if __name__ == '__main__':
    main()
