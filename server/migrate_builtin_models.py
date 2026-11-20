"""一次性迁移：把旧 client.py / pricing.py 中的六个模型预设写入 SQLite。

用法：
    python server/migrate_builtin_models.py

脚本幂等：已存在的模型 ID 会跳过，不覆盖用户数据或 API Key。迁移数据只在本脚本
中保留，不参与运行时注册；迁移后所有模型与用户新增模型同权，可通过 API 删除。
"""

from __future__ import annotations

import sys
from pathlib import Path

# 支持文档中的 `python server/migrate_builtin_models.py` 直接执行方式。
if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from model_sources import ModelSourceStore


# 内置模型迁移的历史定价基准，避免运行时依赖私密 config.py。
USD_CNY_RATE = 6.7413


def _cny(usd: float) -> float:
    return round(usd * USD_CNY_RATE, 6)


LEGACY_SOURCES = [
    {
        'id': 'deepseek-v4-flash', 'api_model': 'deepseek-v4-flash',
        'display_name': 'DeepSeek V4 Flash', 'provider': 'deepseek',
        'endpoint': 'https://api.deepseek.com/responses', 'api_type': 'responses',
        'api_key': '', 'context': 1_000_000,
        'supports_vision': False, 'supports_image_generation': False,
        'reasoning_profile': 'deepseek',
        'price': {'hit': 0.05, 'miss': 1.5, 'out': 4.5, 'write': 0.0},
    },
    {
        'id': 'deepseek-v4-pro', 'api_model': 'deepseek-v4-pro',
        'display_name': 'DeepSeek V4 Pro', 'provider': 'deepseek',
        'endpoint': 'https://api.deepseek.com/responses', 'api_type': 'responses',
        'api_key': '', 'context': 1_000_000,
        'supports_vision': False, 'supports_image_generation': False,
        'reasoning_profile': 'deepseek',
        'price': {'hit': 0.15, 'miss': 4.5, 'out': 13.5, 'write': 0.0},
    },
    {
        'id': 'deepseek-v4-flash-free', 'api_model': 'deepseek-v4-flash-free',
        'display_name': 'DeepSeek V4 Flash · 免费', 'provider': 'zen',
        'endpoint': 'https://opencode.ai/zen/v1/chat/completions',
        'api_type': 'completion', 'api_key': '', 'context': 200_000,
        'supports_vision': False, 'supports_image_generation': False,
        'reasoning_profile': 'none',
        'price': {'hit': 0.0, 'miss': 0.0, 'out': 0.0, 'write': 0.0},
    },
    {
        'id': 'gpt-5.6-sol', 'api_model': 'gpt-5.6-sol',
        'display_name': 'GPT-5.6 Sol · 本地', 'provider': 'local',
        'endpoint': 'http://127.0.0.1:18080/v1/responses', 'api_type': 'responses',
        'api_key': '', 'context': 272_000, 'supports_vision': True, 'supports_image_generation': False,
        'reasoning_profile': 'openai',
        'price': {
            'hit': _cny(0.50), 'miss': _cny(5.00),
            'out': _cny(30.00), 'write': _cny(6.25),
        },
    },
    {
        'id': 'gpt-5.6-terra', 'api_model': 'gpt-5.6-terra',
        'display_name': 'GPT-5.6 Terra · 本地', 'provider': 'local',
        'endpoint': 'http://127.0.0.1:18080/v1/responses', 'api_type': 'responses',
        'api_key': '', 'context': 272_000, 'supports_vision': True, 'supports_image_generation': False,
        'reasoning_profile': 'openai',
        'price': {
            'hit': _cny(0.20), 'miss': _cny(2.00),
            'out': _cny(12.00), 'write': _cny(2.50),
        },
    },
    {
        'id': 'gpt-5.6-luna', 'api_model': 'gpt-5.6-luna',
        'display_name': 'GPT-5.6 Luna · 本地', 'provider': 'local',
        'endpoint': 'http://127.0.0.1:18080/v1/responses', 'api_type': 'responses',
        'api_key': '', 'context': 272_000, 'supports_vision': True,
        'supports_image_generation': True,
        'reasoning_profile': 'openai',
        'price': {
            'hit': _cny(0.02), 'miss': _cny(0.20),
            'out': _cny(1.20), 'write': _cny(0.25),
        },
    },
]


def migrate(store: ModelSourceStore | None = None) -> tuple[int, int]:
    store = store or ModelSourceStore()
    created = 0
    skipped = 0
    for source in LEGACY_SOURCES:
        if store.contains(source['id']):
            skipped += 1
            continue
        store.create(source, migration=True)
        created += 1
    return created, skipped


if __name__ == '__main__':
    added, existed = migrate()
    print(f'模型源迁移完成：新增 {added}，已存在跳过 {existed}。')
