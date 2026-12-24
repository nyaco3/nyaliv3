"""Production entry point with an explicit, fail-closed deployment mode."""
from __future__ import annotations

import argparse
import ipaddress
import os

from .auth import AuthConfig


def parse_options(argv=None):
    parser = argparse.ArgumentParser(description="nyaliv3: local-only or authenticated HTTP service")
    parser.add_argument('--mode', choices=('local', 'authenticated'), default='local')
    parser.add_argument('--host', help='local mode requires 127.0.0.1; authenticated defaults to 0.0.0.0')
    parser.add_argument('--port', type=int, default=os.environ.get('PORT', '5002'))
    parser.add_argument('--origin', action='append', dest='origins', help='exact public origin; repeatable; remote requires HTTPS')
    parser.add_argument('--rp-id', help='WebAuthn RP DNS name, without scheme or port')
    parser.add_argument('--auth-keys', default='.nyaliv3/authorized_keys.json')
    parser.add_argument('--auth-state', default='.nyaliv3/auth.sqlite3')
    options = parser.parse_args(argv)
    if not 1 <= options.port <= 65535:
        parser.error('--port must be 1..65535')
    if options.mode == 'local':
        if options.host not in (None, '127.0.0.1'):
            parser.error('local mode can only bind 127.0.0.1; choose authenticated mode for remote access')
        options.host = '127.0.0.1'
    else:
        options.host = options.host or '0.0.0.0'
        if options.host != 'localhost':
            try:
                ipaddress.ip_address(options.host)
            except ValueError:
                parser.error('--host must be an IP address or localhost')
    try:
        options.auth_config = AuthConfig.normalize({
            'mode': options.mode,
            'origins': options.origins or (f'http://127.0.0.1:{options.port}', f'http://localhost:{options.port}'),
            'rp_id': options.rp_id,
            'key_file': options.auth_keys,
            'state_file': options.auth_state,
        })
    except (TypeError, ValueError) as exc:
        parser.error(str(exc))
    return options


def main(argv=None):
    options = parse_options(argv)
    if options.mode == 'local':
        print('\n' + '=' * 68, flush=True)
        print('警告：本地免认证模式 / LOCAL MODE — NO AUTHENTICATION', flush=True)
        print(f'监听：http://127.0.0.1:{options.port}', flush=True)
        print('任何能访问此端口的程序均拥有完整 API 权限。', flush=True)
        print('禁止通过 frp、反向代理、端口转发等向其他设备或公网暴露。', flush=True)
        print('远程访问请使用 --mode authenticated，并配置 HTTPS 入口和 --origin。', flush=True)
        print('=' * 68 + '\n', flush=True)
    else:
        print('认证模式：包括回环访问在内的全部业务 API 均要求登录。', flush=True)
        print('允许的 Origin：' + ', '.join(options.auth_config.origins), flush=True)
        if options.host == '0.0.0.0' and not options.origins:
            print('注意：尚未配置远程 --origin；只接受已列出的回环 Host。', flush=True)
    # Validate all flags before constructing persistent stores/background services.
    from observability import configure, emit, shutdown
    configure()
    emit('service.starting', mode=options.mode)
    try:
        from .app import create_app
        from .migrate_assets import DATABASE, ROOT, prepare_assets
        from .settings import SettingsStore
        report = prepare_assets(DATABASE, ROOT)
        activity = '迁移并校验' if report['migrated'] else '加载并校验'
        print(f"用户资产已{activity}：{report['configs']} 组配置，{report['roles']} 个角色。", flush=True)
        settings = SettingsStore(DATABASE, asset_root=ROOT)
        app = create_app(settings_store=settings, auth_config=options.auth_config, runtime_v1_enabled=True,
                         start_runtime=True, bind_process_defaults=True)
        emit('service.initialized', mode=options.mode)
        app.run(host=options.host, port=options.port, threaded=True, use_reloader=False)
    except (Exception, SystemExit) as exc:
        emit('service.failed', level='CRITICAL', exc=exc)
        raise
    finally:
        emit('service.stopping')
        shutdown()


if __name__ == '__main__':
    main()
