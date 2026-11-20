"""工具详情真实页面验收：复用受限 Workbench 冒烟服务，只追加临时历史。

python tests/tool_output_smoke_server.py --port 0 --seconds 600
网络/数据库/命令边界与 workbench_smoke_server 完全相同；到期仅回收本进程。
"""
import json
import workbench_smoke_server as smoke


_original_seed = smoke.seed


def seed_tool_history(app, store, root):
    ids = _original_seed(app, store, root)
    values = [
        ('grep-source-probe', 'grep', {'pattern': 'value', 'path': '/offline'},
         json.dumps({'ok': True, 'matches': [
             {'path': '/offline/example.py', 'content':
                 '1 class Example:\n2     value = 1\n3 \n...\n12     return value'},
             {'path': '/offline/other.py', 'content': '5 <b>源码不是 HTML</b>'},
         ], 'count': 3, 'returned': 2, 'truncated': False}, ensure_ascii=False)),
        ('grep-legacy-probe', 'grep', {'pattern': 'hit', 'path': '/offline'},
         json.dumps({'ok': True, 'matches': [
             {'path': '/offline/legacy.py', 'content': '4-    before\n5:    hit\n6-\n'},
             {'path': '/offline/legacy.py', 'content': '5-    hit\n6:\n7-    after\n'},
         ], 'count': 2, 'truncated': False})),
        ('read-source-probe', 'read_file', {'path': '/offline/example.py'},
         '/offline/example.py\nrevision: sha256:' + '1' * 64
         + '\n\n1 class Example:\n2     value = 1\n3\n'),
    ]
    calls = [{'type': 'function', 'id': ident,
              'function': {'name': name, 'arguments': json.dumps(args)}}
             for ident, name, args, _ in values]
    messages = [
        {'role': 'user', 'content': '工具展示离线核验：新旧 grep 与 read_file。'},
        {'role': 'assistant', 'content': '', 'tool_calls': calls},
    ]
    for ident, name, _, raw in values:
        messages.append({'role': 'tool', 'tool_call_id': ident, 'content': raw,
                         'tool_results': [{'content': name + ' 离线结果', 'ok': True}]})
    messages.append({'role': 'assistant', 'content':
        '这是预置离线工具历史。请打开两个 grep 调用详情，检查源码与原始 JSON 切换；'
        'read_file 应保持原文本。没有调用真实模型或执行文件修改。'})
    store.save_messages(ids['main'], messages)
    return ids


smoke.seed = seed_tool_history

if __name__ == '__main__':
    raise SystemExit(smoke.main())
