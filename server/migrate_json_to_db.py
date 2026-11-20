"""迁移脚本：把旧版单文件 JSON 历史会话导入 SQLite。

旧版存储：`server/conversations.json`（一个文件装全部会话）
新版存储：`server/conversations.db`（SQLite，WAL 模式）

用法：
    python -m server.migrate_json_to_db                      # 默认 json → db
    python -m server.migrate_json_to_db <json路径> <db路径>  # 指定文件
    python -m server.migrate_json_to_db --force              # 目标库非空时清空重导

说明：
    - 目标库已存在且非空时默认跳过（避免误覆盖），--force 可强制重导；
    - 导入完成后建议确认数据完整，再手动删除旧 JSON 文件。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from sqlalchemy import create_engine, delete, func, select, text
from sqlalchemy.event import listens_for
from sqlalchemy.orm import sessionmaker

from .db import Conversation, Message, db

DEFAULT_JSON = Path(__file__).resolve().parent / 'conversations.json'
DEFAULT_DB = Path(__file__).resolve().parent / 'conversations.db'


def _open_store(db_path: Path):
    engine = create_engine(
        f'sqlite:///{db_path}',
        connect_args={'check_same_thread': False},
    )

    @listens_for(engine, 'connect')
    def _set_sqlite_pragma(dbapi_conn, _record):  # noqa: ANN001
        cur = dbapi_conn.cursor()
        try:
            cur.execute('PRAGMA foreign_keys=ON')
            cur.execute('PRAGMA busy_timeout=5000')
        finally:
            cur.close()

    with engine.begin() as conn:
        conn.execute(text('PRAGMA journal_mode=WAL'))
    db.metadata.create_all(engine)
    return engine, sessionmaker(bind=engine, expire_on_commit=False)


def migrate(json_path: Path, db_path: Path, force: bool = False) -> int:
    """执行迁移，返回导入的会话数量。"""
    if not json_path.exists():
        raise FileNotFoundError(f'旧版 JSON 文件不存在：{json_path}')

    with open(json_path, encoding='utf-8') as f:
        raw = json.load(f)
    if not isinstance(raw, dict) or not raw:
        print(f'JSON 中没有会话记录（{json_path}），无需迁移。')
        return 0

    engine, Session = _open_store(db_path)
    with Session() as s:
        existing = s.execute(select(func.count(Conversation.id))).scalar_one()
        if existing:
            if not force:
                print(
                    f'目标库 {db_path} 已有 {existing} 个会话；'
                    f'跳过迁移（如需清空重导请加 --force）。'
                )
                return 0
            print(f'--force：清空目标库 {db_path}（{existing} 个会话）…')
            s.execute(delete(Message))
            s.execute(delete(Conversation))
            s.commit()

        count = 0
        msg_count = 0
        for cid, conv in raw.items():
            if not isinstance(conv, dict):
                continue
            s.add(Conversation(
                id=conv.get('id') or cid,
                title=conv.get('title') or '',
                role=conv.get('role') or '',
                model=conv.get('model') or '',
                effort=conv.get('effort') or 'high',
                thinking=bool(conv.get('thinking', True)),
                created_at=float(conv.get('created_at') or 0),
                updated_at=float(conv.get('updated_at') or 0),
            ))
            for i, m in enumerate(conv.get('messages') or []):
                if not isinstance(m, dict):
                    continue
                s.add(Message(
                    conversation_id=conv.get('id') or cid,
                    seq=i,
                    role=m.get('role', 'user'),
                    content=m.get('content') or '',
                    reasoning_content=m.get('reasoning_content'),
                    reasoning_summary=json.dumps(m['reasoning_summary'], ensure_ascii=False)
                    if m.get('reasoning_summary') is not None else None,
                    tool_calls=json.dumps(m['tool_calls'], ensure_ascii=False)
                    if m.get('tool_calls') is not None else None,
                    tool_call_id=m.get('tool_call_id'),
                    tool_results=json.dumps(m['tool_results'], ensure_ascii=False)
                    if m.get('tool_results') is not None else None,
                    image_inputs=json.dumps(m['image_inputs'], ensure_ascii=False)
                    if m.get('image_inputs') is not None else None,
                    response_items=json.dumps(m['response_items'], ensure_ascii=False)
                    if m.get('response_items') is not None else None,
                ))
                msg_count += 1
            count += 1
        s.commit()

    print(f'✅ 迁移完成：{count} 个会话、{msg_count} 条消息已导入 {db_path}')
    return count


def main() -> None:
    args = sys.argv[1:]
    force = '--force' in args
    positional = [a for a in args if a != '--force']
    json_path = Path(positional[0]) if len(positional) > 0 else DEFAULT_JSON
    db_path = Path(positional[1]) if len(positional) > 1 else DEFAULT_DB
    try:
        migrate(json_path, db_path, force=force)
    except Exception as e:  # noqa: BLE001
        print(f'迁移失败：{type(e).__name__}: {e}')
        sys.exit(1)


if __name__ == '__main__':
    main()
