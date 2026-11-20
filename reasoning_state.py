"""纯函数推理来源快照与兼容判断；不访问模型库，也不保存凭据。

来源必须在生成响应时捕获，并与响应一起保存。比较时只使用该历史快照，
不得使用源模型的当前配置重新生成来源。target 同样使用 origin_for() 的输出。
"""
from __future__ import annotations

import unicodedata
from typing import Any


_ORIGIN_VERSION = 1


def origin_for(cfg: dict) -> dict:
    """从内部 model_config / require() 配置提取独立、无凭据的来源快照。

    不完整或未知配置仍可记录，但 compatible() 会保守拒绝不完整的快照。
    不推断连接身份，不读库补全字段，也不保存/散列 API Key。
    """
    cfg = cfg if isinstance(cfg, dict) else {}
    # 只允许标量进入快照，避免无效配置中的可变对象使历史随外部变动。
    def scalar(key: str, default: Any = None) -> Any:
        value = cfg.get(key, default)
        return value if type(value) in (str, int) else None

    return {
        'v': _ORIGIN_VERSION,
        'source_id': scalar('source_id'),
        'revision': scalar('reasoning_revision'),
        'model_id': scalar('id'),
        'api_model': scalar('api_model'),
        'group': scalar('reasoning_compatibility_group', ''),
    }


def _known(snapshot: dict | None) -> bool:
    if not isinstance(snapshot, dict):
        return False
    if type(snapshot.get('v')) is not int or snapshot['v'] != _ORIGIN_VERSION:
        return False
    if type(snapshot.get('source_id')) is not int or snapshot['source_id'] <= 0:
        return False
    for key in ('revision', 'model_id', 'api_model'):
        value = snapshot.get(key)
        if not isinstance(value, str) or not value.strip():
            return False
    group = snapshot.get('group')
    return (
        isinstance(group, str)
        and len(group) <= 64
        and group == group.strip()
        and not any(unicodedata.category(ch) in ('Cc', 'Cf') for ch in group)
    )


def compatible(origin: dict | None, target: dict | None) -> bool:
    """连接 ID 和 revision 相同才可能兼容；未知来源一律拒绝。

    双方空组：本地模型 ID 与 api_model 必须同时相同。
    双方显式非空组：同名组允许跨模型，但绝不跨连接/凭据版本。
    一方空组或组名不同：不兼容。函数不会修改任何输入或回写历史。
    """
    if not _known(origin) or not _known(target):
        return False
    if origin['source_id'] != target['source_id'] or origin['revision'] != target['revision']:
        return False
    if origin['group'] or target['group']:
        return bool(origin['group']) and origin['group'] == target['group']
    return origin['model_id'] == target['model_id'] and origin['api_model'] == target['api_model']
