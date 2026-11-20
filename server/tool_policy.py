"""实时会话工具策略。只拦执行，不改 system/schema；子代理共享根策略。"""
from __future__ import annotations

NAMESPACE = 'tool_policy'
KEY = 'disabled'
INTERNAL = frozenset({'__model_retry__'})


def root_store(store):
    from .subagent import SubagentStateStore
    while isinstance(store, SubagentStateStore):
        store = store._store
    return store


def disabled_tools(store, cid):
    store = root_store(store)
    if store is None or not cid:
        return set()
    value = store.get_state(cid, NAMESPACE, KEY)
    return {name for name in (value or []) if isinstance(name, str)} if isinstance(value, list) else set()


def is_disabled(store, cid, name):
    return name not in INTERNAL and name in disabled_tools(store, cid)


def policy_payload(prompt, store, cid):
    disabled = disabled_tools(store, cid)
    seen, tools = set(), []
    for tool in prompt._effective_tools():
        name = tool.name
        if name in seen or name in INTERNAL or name.startswith('__'):
            continue
        seen.add(name)
        tools.append({'name': name, 'display_name': tool.display_name or name,
                      'description': tool.description, 'enabled': name not in disabled})
    return {'tools': tools, 'disabled': sorted(disabled)}


def blocked_result(seq, call):
    import json
    name = call['function']['name']
    note = f'工具 {name} 已被用户在本会话中禁用，本次未执行。'
    raw = json.dumps({'ok': False, 'error': note, 'code': 'tool_disabled'}, ensure_ascii=False)
    seq.tool(raw, call['id'], tool_results=[{'content': note, 'ok': False}])
    return {'type': 'tool_result', 'tool_call_id': call['id'], 'content': note,
            'ok': False, 'raw_json': raw}
