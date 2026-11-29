"""Reproducible, offline Chromium checks of the real authentication UI.

Run from D project root: python tests/auth_browser_checks.py
Requires Playwright + its Chromium. Uses temporary stores and ephemeral ports;
never connects to an existing service. WebAuthn uses a virtual authenticator,
NOT a physical biometric/security key or a synchronized Passkey test.
Screenshots are saved under this project's tests/artifacts, never the host cwd.
"""
from __future__ import annotations

from contextlib import ExitStack, redirect_stdout
from io import StringIO
import gc
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import auth_smoke_server as smoke
from playwright.sync_api import sync_playwright, expect, TimeoutError as PlaywrightTimeout
from server.auth_keys import main as auth_keys_main
from werkzeug.serving import make_server, WSGIRequestHandler


class QuietHandler(WSGIRequestHandler):
    def log_request(self, *args, **kwargs):
        pass


def spare_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def trust_candidate(page, env, scratch):
    box = page.locator('#auth-root textarea[aria-label="仅含公钥的登记包"]')
    expect(box).to_be_visible(timeout=20000)
    package = json.loads(box.input_value())
    assert package['credential']['public_key']
    assert 'token' not in package
    target = scratch / ('package-' + package['credential']['id'] + '.json')
    target.write_text(json.dumps(package), encoding='utf-8')
    with redirect_stdout(StringIO()):
        result = auth_keys_main(['--file', str(env.auth_config.key_file), '--state', str(env.auth_config.state_file),
                                 'add', '--package', str(target)])
    assert result == 0
    return package


def open_candidate_controls(page, gate=True):
    owner = page.locator('#auth-root' if gate else '#auth-security-panel')
    if gate:
        owner.get_by_role('button', name='这是新设备？', exact=True).click()
    else:
        owner.get_by_role('button', name='添加新凭据', exact=True).click()
    owner.get_by_label('凭据名称，如「随身手机」', exact=True).fill('浏览器验收临时凭据')
    # Browser-key / key-file creation lives under the small "more ways" disclosure.
    owner.locator('summary').filter(has_text='更多方式').click()
    return owner


def main():
    assert ROOT.drive.upper() != 'Y:', 'This check must run from the D project, not Y:'
    artifacts = ROOT / 'tests' / 'artifacts'
    artifacts.mkdir(exist_ok=True)
    console_errors = []
    with tempfile.TemporaryDirectory(prefix='nyaliv3-ui-check-') as folder, ExitStack() as stack:
        scratch = Path(folder)
        # Legacy model-source connections can be cyclic; collect after all test
        # request threads/stores close, before Windows removes the temp directory.
        stack.callback(gc.collect)
        # Patch only this test process, never a running application's globals.
        stack.enter_context(patch.object(smoke.api, 'run_agent', smoke.fake_run_agent))
        stack.enter_context(patch.object(smoke.api, 'resume_agent', smoke.fake_resume_agent))
        stack.enter_context(patch.object(smoke.api, 'pending_store', smoke.AppPendingProxy()))
        stack.enter_context(patch.object(smoke.requests.sessions.Session, 'request', smoke.deny_outbound))
        local_port, auth_port = spare_port(), spare_port()
        while local_port == auth_port:
            auth_port = spare_port()
        local = smoke.make_smoke_app(scratch / 'local', 'local', local_port)
        secured = smoke.make_smoke_app(scratch / 'secured', 'authenticated', auth_port)
        for env, port in ((local, local_port), (secured, auth_port)):
            stack.callback(env.close)
            server = make_server('127.0.0.1', port, env.app, threaded=True, request_handler=QuietHandler)
            stack.callback(server.server_close)
            thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
            thread.start()
            stack.callback(smoke._stop_owned_server, server, thread)
        local_origin, auth_origin = f'http://127.0.0.1:{local_port}', f'http://localhost:{auth_port}'
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            context = browser.new_context(viewport={'width': 1440, 'height': 1000}, accept_downloads=False)
            # All browser requests are constrained to these newly-created apps.
            context.route('**/*', lambda route: route.continue_() if route.request.url.startswith((local_origin + '/', auth_origin + '/', 'data:', 'blob:')) else route.abort())
            page = context.new_page()
            page.on('pageerror', lambda error: console_errors.append(str(error)))
            page.goto(local_origin + '/')
            expect(page.locator('#auth-mode-badge')).to_have_text('本地模式 · 未启用认证')
            expect(page.get_by_role('heading', name='想和谁开始一段新对话？')).to_be_visible()
            csrf = context.request.get(local_origin + '/api/auth/status').json()['csrf_token']
            created = context.request.post(local_origin + '/api/conversations',
                headers={'Origin': local_origin, 'X-CSRF-Token': csrf},
                data={'role': smoke.ROLE, 'model': smoke.MODEL, 'cwd': str(local.root),
                      'title': '离线 Markdown 冒烟', 'thinking': False, 'effort': 'none'})
            assert created.status in (200, 201), created.text()
            page.reload()
            # Let the app finish its initial load; an early send is silently ignored.
            page.wait_for_load_state('networkidle')
            page.locator('#input').fill('验证离线流式展示\n# Markdown 标题')
            page.locator('#sendBtn').click()
            expect(page.locator('#thread h1.hd')).to_have_text('Markdown 标题', timeout=20000)
            page.wait_for_load_state('networkidle')
            print('PASS offline chat: authenticated transport wrapper, NDJSON and self-hosted Markdown rendering')
            page.locator('#auth-mode-badge').click()
            panel = page.locator('#auth-security-panel')
            expect(panel).to_be_visible()
            expect(panel.get_by_text('本地免认证模式不创建登录会话。')).to_be_visible()
            owner = open_candidate_controls(page, gate=False)
            owner.get_by_role('button', name='创建 A · 浏览器密钥', exact=True).click()
            expect(panel.locator('textarea[aria-label="仅含公钥的登记包"]')).to_be_visible()
            qr_png = panel.locator('img.auth-qr').screenshot()
            panel.locator('summary').filter(has_text='批准其他设备 · 扫码 / 图片 / 登记包').click()
            panel.get_by_label('本地识别二维码图片', exact=True).set_input_files({
                'name': 'temporary-qr.png', 'mimeType': 'image/png', 'buffer': qr_png})
            panel.get_by_label('已通过可信渠道核对指纹', exact=True).check()
            panel.get_by_role('button', name='批准此公钥', exact=True).click()
            expect(panel.locator('[data-credential-list] .auth-record')).to_have_count(1)
            panel.evaluate('element => { element.scrollTop = 0; }')
            page.screenshot(path=str(artifacts / 'auth-local-security.png'), full_page=False)
            page.set_viewport_size({'width': 390, 'height': 844})
            panel.evaluate('element => { element.scrollTop = 0; }')
            page.screenshot(path=str(artifacts / 'auth-local-mobile.png'), full_page=False)
            print('PASS local mode: no login, browser key/IndexedDB, proof, approval and security panel')

            page.set_viewport_size({'width': 1280, 'height': 960})
            page.goto(auth_origin + '/')
            gate = page.locator('#auth-root')
            expect(gate).to_be_visible()
            expect(gate.get_by_role('button', name='使用 Passkey 登录', exact=True)).to_be_visible()
            # Passkey is the single prominent action; other entries are small corner links.
            expect(gate.get_by_role('button', name='其他登录方式', exact=True)).to_be_visible()
            expect(gate.get_by_role('button', name='使用选中的浏览器密钥', exact=True)).to_be_hidden()
            page.screenshot(path=str(artifacts / 'auth-login.png'), full_page=False)
            # No trusted keys: a generated candidate is never automatically trusted.
            owner = open_candidate_controls(page)
            owner.get_by_role('button', name='创建 A · 浏览器密钥', exact=True).click()
            first = trust_candidate(page, secured, scratch)
            assert first['credential']['type'] == 'p256'
            gate.get_by_role('button', name='其他登录方式', exact=True).click()
            gate.locator('summary').filter(has_text='A · 本浏览器独立密钥').click()
            gate.get_by_role('button', name='刷新本浏览器密钥', exact=True).click()
            gate.get_by_role('button', name='使用选中的浏览器密钥', exact=True).click()
            expect(gate).to_be_hidden()
            expect(page.locator('#auth-mode-badge')).to_have_text('认证模式 · 已登录')
            expect(page.get_by_role('heading', name='想和谁开始一段新对话？')).to_be_visible()
            print('PASS authenticated mode: candidate is not trusted, manual first grant, A login and HttpOnly session')

            # Standard WebAuthn browser serialization + verification, simulated hardware.
            cdp = context.new_cdp_session(page)
            cdp.send('WebAuthn.enable')
            cdp.send('WebAuthn.addVirtualAuthenticator', {'options': {
                'protocol': 'ctap2', 'transport': 'internal', 'hasResidentKey': True,
                'hasUserVerification': True, 'isUserVerified': True,
                'automaticPresenceSimulation': True}})
            page.locator('#auth-mode-badge').click()
            panel = page.locator('#auth-security-panel')
            expect(panel).to_be_visible()
            owner = open_candidate_controls(page, gate=False)
            owner.get_by_role('button', name='创建 Passkey', exact=True).click()
            expect(panel.locator('textarea[aria-label="仅含公钥的登记包"]')).to_be_visible(timeout=20000)
            panel.get_by_role('button', name='在本机打开审批', exact=True).click()
            panel.get_by_label('已通过可信渠道核对指纹', exact=True).check()
            panel.get_by_role('button', name='批准此公钥', exact=True).click()
            expect(panel.locator('[data-credential-list] .auth-record')).to_have_count(2)
            panel.get_by_role('button', name='退出当前登录', exact=True).click()
            expect(gate).to_be_visible()
            gate.get_by_role('button', name='使用 Passkey 登录', exact=True).click()
            expect(gate).to_be_hidden(timeout=20000)
            expect(page.locator('#auth-mode-badge')).to_have_text('认证模式 · 已登录')
            print('PASS virtual WebAuthn: create + independent assertion, approve, logout, discoverable C login')
            page.wait_for_load_state('networkidle')
            # Reauthentication preserves the already-open settings dialog.
            expect(panel).to_be_visible()
            panel.get_by_role('button', name='退出当前登录', exact=True).click()
            expect(gate).to_be_visible()

            # B: private fixture stays in memory; file-input handler performs local
            # decrypt/sign only. Node generation is test-only, never a server API.
            password = 'temporary-browser-only-password'
            code = "global.window={isSecureContext:true,crypto:global.crypto};require('./server/static/js/auth-keys.js');window.NyaliAuthKeys.createFile('" + password + "').then(r=>process.stdout.write(r.pem));"
            private_pem = subprocess.run(['node', '-e', code], cwd=ROOT, check=True,
                                         capture_output=True, timeout=30).stdout
            file_payload = {'name': 'temporary-encrypted.pem', 'mimeType': 'application/x-pem-file', 'buffer': private_pem}
            leaked = []
            def check_private_leak(request):
                data = request.post_data or ''
                if 'PRIVATE KEY' in data or password in data:
                    leaked.append(request.url)
            page.on('request', check_private_leak)
            owner = open_candidate_controls(page)
            owner.locator('summary').filter(has_text='导入 B · 已有加密私钥并登记').click()
            owner.get_by_label('本地加密私钥', exact=True).set_input_files(file_payload)
            owner.get_by_label('私钥解锁口令', exact=True).fill(password)
            import_button = owner.get_by_role('button', name='导入并登记公钥', exact=True)
            import_button.click()
            expect(import_button).to_be_enabled(timeout=20000)
            second = trust_candidate(page, secured, scratch)
            assert second['credential']['type'] == 'p256'
            gate.get_by_role('button', name='其他登录方式', exact=True).click()
            gate.locator('summary').filter(has_text='B · 本地加密私钥文件').click()
            gate.get_by_label('本地加密私钥文件', exact=True).set_input_files(file_payload)
            gate.get_by_label('文件解锁口令', exact=True).fill(password)
            gate.get_by_role('button', name='解锁并登录', exact=True).click()
            expect(gate).to_be_hidden()
            page.wait_for_load_state('networkidle')
            assert not leaked, leaked
            print('PASS B browser file: local decrypt, proof/manual grant/login; private PEM and password not in HTTP bodies')

            # Revocation locks UI and retains unsent draft; no operation is replayed.
            page.keyboard.press('Escape')
            page.locator('#input').fill('仅保留草稿，认证恢复不能自动提交')
            page.locator('#auth-mode-badge').click()
            expect(panel).to_be_visible()
            page.wait_for_load_state('networkidle')
            response = context.request.get(auth_origin + '/api/auth/status')
            session = response.json()['session_id']
            assert session
            secured.app.extensions['nyaliv3_auth'].state.revoke(session)
            # Focus/status refresh may lock before the safe GET button receives
            # mouse-up. Do not retry a timed-out action; verify the lock instead.
            if not gate.is_visible():
                try:
                    panel.get_by_role('button', name='刷新安全信息', exact=True).click(timeout=1500)
                except PlaywrightTimeout:
                    expect(gate).to_be_visible()
            expect(gate).to_be_visible()
            assert page.locator('#input').input_value() == '仅保留草稿，认证恢复不能自动提交'
            gate.get_by_role('button', name='使用 Passkey 登录', exact=True).click()
            expect(gate).to_be_hidden()
            assert page.locator('#input').input_value() == '仅保留草稿，认证恢复不能自动提交'
            assert secured.app.config['CONVERSATION_STORE'].list()[0] == []
            print('PASS revocation: business access blocked, unsent draft retained, no automatic message replay')
            assert not console_errors, console_errors
            context.close()
            browser.close()
    print('PASS browser checks (Chromium, temporary stores, virtual WebAuthn only); screenshots:', artifacts)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
