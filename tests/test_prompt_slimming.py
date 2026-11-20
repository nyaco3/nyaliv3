"""提示词瘦身契约：system 只承载 schema 无法表达的信息，不复述工具描述。

覆盖两类改动：
* A 档——工具段降级为能力索引、Skill 索引去掉 frontmatter repr 噪声、
  工作目录只由 environment 段单一承载（角色 self_identity 不再冻结进程 cwd）；
* B 档——GenUI 引导按角色开关、可视化指引只讲选型而不复述卡片规范。

全部使用 tmp_path 隔离，不读真实用户 Skill 目录、不启动服务、不访问网络。
"""
import html
import re

import pytest

from prompt.base_prompt import (
    ENV_INFO,
    ScenarioPrompt,
    build_env_info,
    build_tools_block,
)
from prompt.genui_guide import GENUI_SYSTEM_GUIDE
from server.registry import default_registry
from server.skills.catalog import SkillCatalog
from tools.visualize_tools import VISUALIZATION_SYSTEM_GUIDE, VISUALIZE_TOOL


def _section(system: str, name: str) -> str:
    """取出某个 section 的原文（system_xml 会转义 < > &，需还原后比对）。"""
    match = re.search(
        r'<section name="' + name + r'">(.*?)</section>', system, re.S)
    assert match, f'system 中缺少 {name} 段'
    return html.unescape(match.group(1))


# ── A1b：工具段是索引，不是描述副本 ──────────────────────────

def test_tools_block_is_index_not_description_copy():
    prompt = ScenarioPrompt()
    prompt.tools = [VISUALIZE_TOOL]
    block = build_tools_block(prompt.tools)
    assert block.startswith('# 可用工具')
    assert '- visualize' in block and VISUALIZE_TOOL.display_name in block
    assert VISUALIZE_TOOL.description not in block
    assert build_tools_block([]) == ''


@pytest.mark.parametrize('key', sorted(default_registry().keys()))
def test_no_role_duplicates_tool_descriptions_in_system(key):
    prompt = default_registry().get(key)
    tools = prompt._effective_tools()
    block = build_tools_block(tools)
    listed = set(re.findall(r'^- ([A-Za-z0-9_]+)', block, re.M))
    assert listed == {t.name for t in tools}
    for tool in tools:
        assert tool.description not in block, f'{key}/{tool.name} 描述被复述进 system'
    # 索引与 schema 的工具集合一致，且 schema 仍携带完整描述
    schema = {t['function']['name']: t['function']['description']
              for t in prompt.build_tools()}
    assert set(schema) == listed
    assert all(schema[t.name] == t.description for t in tools)


# ── A2：Skill 索引只留 name + description + 关键标注 ──────────

def test_skill_catalog_block_drops_repr_noise(tmp_path):
    root = tmp_path / 'skills'
    skill = root / 'demo-skill'
    skill.mkdir(parents=True)
    (skill / 'SKILL.md').write_text(
        '---\n'
        'name: demo-skill\n'
        'description: 演示用技能说明\n'
        'license: Complete terms in LICENSE.txt\n'
        'disable-model-invocation: true\n'
        'argument-hint: 想学什么？\n'
        '---\n\n# 正文\n不应进入索引\n',
        encoding='utf-8',
    )
    block = SkillCatalog(root).catalog_block()
    assert '- `demo-skill`：演示用技能说明' in block
    assert '仅用户手动触发' in block and '参数提示：想学什么？' in block
    assert 'load_skill(name)' in block
    for noise in ("{'name'", "'description':", 'license', 'LICENSE.txt', '不应进入索引'):
        assert noise not in block
    # 完整 frontmatter 仍可从公开接口取得，不因索引瘦身而丢失
    public = SkillCatalog(root).list_public()[0]
    assert public['frontmatter']['license'] == 'Complete terms in LICENSE.txt'
    assert SkillCatalog(tmp_path / 'empty').catalog_block() == ''


# ── A3：工作目录单一来源，且跟随会话 cwd ──────────────────────

@pytest.mark.parametrize('key', sorted(default_registry().keys()))
def test_role_identity_has_no_frozen_process_cwd(key):
    assert '当前工作目录' not in default_registry().get(key).self_identity


def test_env_workdir_follows_session_cwd_and_appears_once(tmp_path):
    prompt = default_registry().get('backend_designer')
    prompt.cwd = str(tmp_path)
    system = prompt.build()
    assert '当前工作目录' not in system
    assert _section(system, 'environment').count(f'- 工作目录：{tmp_path}') == 1
    assert str(tmp_path) not in _section(system, 'role')


# ── B1：所有注册角色默认不注入 GenUI 引导 ──────────────────

def test_genui_switch_controls_injection_exactly_once():
    prompt = ScenarioPrompt()
    prompt.enable_genui = True
    assert _section(prompt.build(), 'environment').count(GENUI_SYSTEM_GUIDE) == 1
    prompt.enable_genui = False
    env = _section(prompt.build(), 'environment')
    assert GENUI_SYSTEM_GUIDE not in env
    assert '# 环境信息' in env and '- 知识截止：' in env
    assert not env.endswith('\n\n')


@pytest.mark.parametrize('key', sorted(default_registry().keys()))
def test_registered_role_does_not_inject_genui_by_default(key):
    prompt = default_registry().get(key)
    assert prompt.enable_genui is False
    assert GENUI_SYSTEM_GUIDE.splitlines()[0] not in prompt.build()


def test_genui_environment_defaults_to_off():
    assert ScenarioPrompt.enable_genui is False
    assert GENUI_SYSTEM_GUIDE not in build_env_info()
    assert GENUI_SYSTEM_GUIDE in build_env_info(genui=True)
    assert ENV_INFO == build_env_info()


def test_genui_switch_does_not_change_tools_or_other_sections():
    prompt = default_registry().get('backend_designer')
    schema_off, system_off = prompt.build_tools(), prompt.build()
    prompt.enable_genui = True
    assert prompt.build_tools() == schema_off
    system_on = prompt.build()
    for name in ('role', 'capability', 'behavior', 'chat_rules', 'tools',
                 'boundaries', 'output_format'):
        assert _section(system_on, name) == _section(system_off, name)
    assert len(system_on) > len(system_off)


# ── B2：可视化指引讲选型，卡片规范只在工具描述 ────────────────

def test_visualization_guide_keeps_selection_not_card_spec():
    guide = VISUALIZATION_SYSTEM_GUIDE
    for token in ('条形图', '折线图', '热力图', '状态机', '架构图', '散点图'):
        assert token in guide
    assert '不要在正文中完整重复' in guide
    for spec in ('min-width: 0', 'aria-pressed', 'dataset.ready', '--viz-card', 'viewBox'):
        assert spec not in guide
        assert spec in VISUALIZE_TOOL.description
