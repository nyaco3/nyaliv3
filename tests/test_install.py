import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

import build_deploy
import install


def test_arrow_keys_and_required_component(monkeypatch):
    monkeypatch.setattr(install, 'interactive', lambda: True)
    monkeypatch.setattr(install.shutil, 'get_terminal_size', lambda: os.terminal_size((80, 25)))
    keys = iter(['up', ' ', 'down', ' ', 'down', ' ', '\r', '\x1b'])
    monkeypatch.setattr(install, 'read_key', lambda: next(keys))
    checked = {0, 1}
    assert install.menu('test', ['core', 'browser', 'rg'], checked) == 2
    assert checked == {0, 2}
    assert install.menu('test', ['back']) is None


def test_numeric_menu_back_before_confirmation(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(install, 'ROOT', tmp_path)
    monkeypatch.setattr(install, 'LOCAL', tmp_path / '.venv')
    monkeypatch.setattr(install, 'interactive', lambda: False)
    monkeypatch.setattr(install, 'install', lambda *_: pytest.fail('premature install'))
    keys = iter(['2', '2', '', 'b', 'b', 'b'])
    monkeypatch.setattr('builtins.input', lambda _: next(keys))
    install.main()
    output = capsys.readouterr().out
    assert '确认安装计划' in output and '开发与测试依赖' not in output
    assert not install.LOCAL.exists()


def test_local_env_creation_reuse_and_foreign_directory(tmp_path, monkeypatch):
    local = tmp_path / 'test env' / '.venv'
    monkeypatch.setattr(install, 'LOCAL', local)
    uv = install.local_env(True)
    assert uv.create[:4] == ['uv', 'venv', '--python', '3.12']
    assert uv.packages('requirements.txt')[:5] == ['uv', 'pip', 'install', '--python', uv.python[0]]
    venv = install.local_env(False)
    assert venv.create == [sys.executable, '-m', 'venv', str(local)]
    local.mkdir(parents=True)
    with pytest.raises(ValueError, match='不会覆盖'):
        install.local_env(True)
    exe = Path(venv.python[0])
    exe.parent.mkdir()
    exe.touch()
    (local / 'pyvenv.cfg').touch()
    assert install.local_env(False).create is None
    assert install.local_env(True).create is None


def test_conda_new_and_existing(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    monkeypatch.setattr(install, 'menu', lambda *_: 0)
    prefix = tmp_path / 'envs' / 'nyaliv3'
    monkeypatch.setattr(subprocess, 'check_output', lambda *a, **kw: json.dumps({'envs': [str(prefix)]}))
    new = install.conda_env('conda')
    assert new.create[:2] == ['conda', 'create'] and 'python=3.12' in new.create
    binary = prefix / ('python.exe' if install.WINDOWS else 'bin/python')
    binary.parent.mkdir(parents=True)
    (prefix / 'conda-meta').mkdir()
    binary.touch()
    existing = install.conda_env('conda')
    assert existing.create is None and existing.shared
    assert existing.python == ['conda', 'run', '--no-capture-output', '-p', str(prefix), str(binary)]


@pytest.mark.parametrize('platform,tool', [('win32', 'winget'), ('darwin', 'brew'),
                                           ('linux', 'apt-get'), ('linux', 'pacman')])
def test_rg_requires_permission(monkeypatch, platform, tool):
    monkeypatch.setattr(install, 'WINDOWS', platform == 'win32')
    monkeypatch.setattr(sys, 'platform', platform)
    monkeypatch.setattr(os, 'geteuid', lambda: 1000, raising=False)
    monkeypatch.setattr(install.shutil, 'which', lambda name: name if name == tool else None)
    monkeypatch.setattr(install, 'run', lambda cmd: pytest.fail(str(cmd)))
    monkeypatch.setattr(install, 'confirm', lambda _: False)
    command = install.rg_command()
    assert tool in command and ('sudo' in command) == (platform == 'linux')
    assert not install.step('rg', install.ripgrep, optional=True)


def test_selected_steps_and_existing_rg(monkeypatch):
    calls = []
    monkeypatch.setattr(install, 'run', calls.append)
    monkeypatch.setattr(install, 'write_launcher', lambda env: calls.append(['launch']))
    monkeypatch.setattr(install.shutil, 'which', lambda name: name)
    env = install.Environment('custom', ['chosen python'])
    install.install(env, {0, 1, 2, 3})
    assert calls[1:4] == [env.packages(f'requirements{suffix}.txt') for suffix in ('', '-test', '-browser')]
    assert calls[4] == ['chosen python', '-m', 'playwright', 'install', 'chromium']
    assert 'chromium.launch' in calls[5][-1]
    assert calls[6] == ['rg', '--version'] and calls[-1] == ['launch']


def test_retry_skip_and_required_failure(monkeypatch):
    answers = iter([True, False, True, False])
    monkeypatch.setattr(install, 'confirm', lambda _: next(answers))
    attempts = []

    def fail():
        attempts.append(1)
        raise subprocess.CalledProcessError(1, ['failed'])

    assert not install.step('optional', fail, optional=True)
    assert len(attempts) == 2
    with pytest.raises(SystemExit, match='1'):
        install.step('required', fail)


def test_generated_launcher_runs_only_local_stub(tmp_path, monkeypatch):
    root = tmp_path / '中文 & demo'
    root.mkdir()
    launcher = root / install.LAUNCHER.name
    monkeypatch.setattr(install, 'LAUNCHER', launcher)
    (root / 'server.py').write_text(
        'import sys\nassert sys.argv[1:] == ["--mode", "local", "--port", "5002"]\nprint("stub ok")\n',
        encoding='utf-8')
    env = install.Environment('test', [sys.executable])
    install.write_launcher(env)
    install.write_launcher(env)
    command = ['cmd', '/d', '/c', launcher.name] if install.WINDOWS else [str(launcher)]
    result = subprocess.check_output(command, cwd=root, timeout=10)
    assert b'stub ok' in result
    launcher.write_text('user file', encoding='utf-8')
    with pytest.raises(ValueError, match='不会覆盖'):
        install.write_launcher(env)
    assert launcher.read_text('utf-8') == 'user file'


def test_deploy_includes_installer_not_local_launchers():
    for name in ('install.py', 'install.sh', 'install.bat', 'requirements-browser.txt'):
        assert not build_deploy.is_excluded(name, build_deploy.DEFAULT_EXCLUDES)
    for name in ('start-local.bat', 'start-local.sh'):
        assert build_deploy.is_excluded(name, build_deploy.DEFAULT_EXCLUDES)
