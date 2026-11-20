"""历史图片回放的预算与分档（P1）。

背景
----
请求是无状态的：每轮都会把会话内全部历史图片重新编码进请求体。即使每张图已被
缩放到 ~0.4 MB，图片读得多了请求体仍会线性膨胀，上传变慢乃至被网关以 HTTP 500 拒绝。

核心约束：Prompt Cache 要求历史前缀逐字节稳定
----------------------------------------------
改动「旧图」的回放形态会让它之后的整段缓存失效。粗算一张旧图保留在缓存里每轮只
花约 0.1× 读价，而为它改前缀要重写其后全部 token（约 1.25×）——缓存是热的时候，
降级旧图几乎总是亏的。因此本模块只在两种情形下降级：

* **软触发（缓存已冷）**：距上一次成功模型请求超过 ``COLD_AFTER_SECONDS``，或本次
  换了模型（缓存按模型隔离），整段前缀本来就要重新计费，此时压缩旧图零额外代价；
* **硬触发（任何时候）**：回放总量超过 ``HARD_BYTES``，不处理请求就会失败。
  一次降到 ``HARD_BYTES * HARD_TARGET_RATIO``（滞回），之后很久不会再触发，
  缓存热时也只断这一次。

分档与状态
----------
每个「图片出现位置」（slot，键 ``<sha256>#<第几次出现>``）有三档：

* ``full``   默认档（不在状态里记录）：REPLAY_MAX_EDGE 的缩放副本；
* ``thumb``  缩略档：REPLAY_THUMB_EDGE 的缩放副本；
* ``text``   文本占位，提示模型可重新 ``read_image``。

档位**只降不升**，决策持久化到 ``conversation_state``（namespace ``image_replay``），
回放是「历史 + 持久化状态」的纯函数 —— 跨轮、跨重启逐字节稳定，不依赖请求时的时钟。
重读同一张图会产生新的 slot（``#1``），默认 ``full``，因此「重新 read_image」总能
把图片重新送回上下文。

本模块不依赖 Flask / 数据库实现：``store`` 只需提供 ``get_state`` / ``set_state``。
"""
from __future__ import annotations

import logging
import os
import time
from typing import Any, Callable

import artifacts

logger = logging.getLogger(__name__)

TIER_FULL = 'full'
TIER_THUMB = 'thumb'
TIER_TEXT = 'text'
KIND_DUP = 'dup'      # 同内容图片已在更早的 full 位置发送，本处降级为文本
KIND_DEAD = 'dead'    # 图片不可用（文件被删 / 损坏），本处降级为文本

STATE_NAMESPACE = 'image_replay'
STATE_KEY = 'state'

# ── 默认参数（可用环境变量覆盖，调用时读取，便于测试 monkeypatch）──────────────
COLD_AFTER_SECONDS = 600.0          # 距上次成功请求超过此值视为缓存已冷
SOFT_BYTES = 4 * 1024 * 1024        # 冷启动压缩：回放总量（Base64）上限
KEEP_FULL = 6                       # 冷启动压缩：最近 N 张图保持 full 档
HARD_BYTES = 10 * 1024 * 1024       # 硬上限：超过则无论冷热都必须压缩
HARD_TARGET_RATIO = 0.5             # 硬触发后压到 HARD_BYTES 的这个比例（滞回）

_ENV = {
    'COLD_AFTER_SECONDS': 'NYALIV3_IMAGE_COLD_AFTER',
    'SOFT_BYTES': 'NYALIV3_IMAGE_SOFT_BYTES',
    'KEEP_FULL': 'NYALIV3_IMAGE_KEEP_FULL',
    'HARD_BYTES': 'NYALIV3_IMAGE_HARD_BYTES',
    'HARD_TARGET_RATIO': 'NYALIV3_IMAGE_HARD_TARGET_RATIO',
}


def _limit(name: str) -> float:
    default = globals()[name]
    raw = os.environ.get(_ENV[name])
    if raw:
        try:
            value = float(raw)
        except ValueError:
            return default
        if value > 0:
            return value
    return default


# ── 持久化状态 ──────────────────────────────────────────────────────

class ReplayState:
    """会话级图片回放状态：各 slot 的降级档位 + 最近一次成功请求的时间 / 模型。

    ``tiers`` 是一个**原地修改**的 dict，``attach`` 会把同一个对象挂到 MessageSeq 上，
    ``client`` 读取它；因此任何地方都不得重新赋值 ``state.tiers``。
    """

    __slots__ = ('tiers', 'last_ts', 'last_model')

    def __init__(
        self,
        tiers: dict[str, str] | None = None,
        last_ts: float | None = None,
        last_model: str | None = None,
    ) -> None:
        self.tiers: dict[str, str] = tiers if tiers is not None else {}
        self.last_ts = last_ts
        self.last_model = last_model

    @classmethod
    def from_json(cls, raw: Any) -> 'ReplayState':
        if not isinstance(raw, dict):
            return cls()
        tiers = {
            str(key): tier
            for key, tier in (raw.get('tiers') or {}).items()
            if tier in (TIER_THUMB, TIER_TEXT)
        } if isinstance(raw.get('tiers'), dict) else {}
        last = raw.get('last') if isinstance(raw.get('last'), dict) else {}
        ts = last.get('ts')
        model = last.get('model')
        return cls(
            tiers,
            float(ts) if isinstance(ts, (int, float)) else None,
            model if isinstance(model, str) else None,
        )

    def to_json(self) -> dict[str, Any]:
        return {
            'tiers': dict(self.tiers),
            'last': {'ts': self.last_ts, 'model': self.last_model},
        }


def load_state(store: Any, conversation_id: str | None, key: str = STATE_KEY) -> ReplayState:
    """读取会话的回放状态；无存储 / 读取失败时返回空状态（不影响对话）。"""
    if store is None or not conversation_id:
        return ReplayState()
    try:
        return ReplayState.from_json(store.get_state(conversation_id, STATE_NAMESPACE, key))
    except Exception:
        logger.warning('读取图片回放状态失败，使用空状态', exc_info=True)
        return ReplayState()


def save_state(
    store: Any, conversation_id: str | None, state: ReplayState, key: str = STATE_KEY,
) -> None:
    """写回回放状态；失败只记日志（内存状态仍对本次运行生效）。"""
    if store is None or not conversation_id:
        return
    try:
        store.set_state(conversation_id, STATE_NAMESPACE, key, state.to_json())
    except Exception:
        logger.warning('保存图片回放状态失败', exc_info=True)


def attach(seq: Any, state: ReplayState) -> None:
    """把状态挂到 MessageSeq 上，供 client 回放时读取（沿用 _prompt_cache_key 的模式）。"""
    setattr(seq, '_image_replay_state', state)
    setattr(seq, '_image_demotions', state.tiers)


# ── 回放游标：client 与 plan 共用同一套判定，保证预算与实际发送一致 ────────────

class ReplayCursor:
    """按消息顺序逐个判定图片出现位置（slot）的回放形态。

    规则：
    * slot 键 = ``<sha256>#<该图第几次出现>``；状态里有降级档位则按档位；
    * 默认 full：同一内容已在更早的 **full** slot 发送过则为 ``dup``（文本），
      否则发送 full 图。更早的出现被降到 thumb / text 时，后来的重复读取会
      重新以 full 发送——这正是「重新 read_image」恢复图片的途径；
    * 没有 id 的图片无法去重 / 降级，始终 full。
    """

    def __init__(self, tiers: dict[str, str] | None = None) -> None:
        self.tiers = tiers if tiers is not None else {}
        self._ordinals: dict[str, int] = {}
        self._seen_full: set[str] = set()

    def decide(self, image: dict[str, Any]) -> tuple[str, str]:
        """返回 ``(slot 键, 形态)``，形态 ∈ full / thumb / text / dup。"""
        image_id = str(image.get('id') or '')
        if not image_id:
            return '', TIER_FULL
        ordinal = self._ordinals.get(image_id, 0)
        self._ordinals[image_id] = ordinal + 1
        key = f'{image_id}#{ordinal}'
        tier = self.tiers.get(key, TIER_FULL)
        if tier != TIER_FULL:
            return key, tier
        if image_id in self._seen_full:
            return key, KIND_DUP
        return key, TIER_FULL

    def mark_full(self, image: dict[str, Any]) -> None:
        """full 图片**成功**编码后登记，失效图片不得污染去重。"""
        image_id = str(image.get('id') or '')
        if image_id:
            self._seen_full.add(image_id)


# ── 预算规划 ────────────────────────────────────────────────────────

def collect_slots(seq: Any) -> list[dict[str, Any]]:
    """按消息顺序收集全部图片出现位置（与 client 回放口径一致，跳过 subagent 过程消息）。"""
    slots: list[dict[str, Any]] = []
    for message in getattr(seq, '_msgs', None) or []:
        if getattr(message, 'role', None) == 'subagent':
            continue
        for image in getattr(message, 'image_inputs', None) or []:
            if isinstance(image, dict):
                slots.append(image)
    return slots


class _Row:
    __slots__ = ('key', 'image', 'kind', 'cost')

    def __init__(self, key: str, image: dict[str, Any], kind: str, cost: int) -> None:
        self.key = key
        self.image = image
        self.kind = kind
        self.cost = cost


def _make_cost() -> Callable[[dict[str, Any], str], int | None]:
    memo: dict[tuple, int | None] = {}

    def cost(image: dict[str, Any], tier: str) -> int | None:
        token = (image.get('id'), image.get('path'), tier)
        if token not in memo:
            try:
                memo[token] = artifacts.replay_size(image, tier)
            except Exception:
                memo[token] = None  # 图片不可用：client 会降级为文本占位
        return memo[token]

    return cost


def _simulate(
    slots: list[dict[str, Any]],
    tiers: dict[str, str],
    cost: Callable[[dict[str, Any], str], int | None],
) -> list[_Row]:
    cursor = ReplayCursor(tiers)
    rows: list[_Row] = []
    for image in slots:
        key, kind = cursor.decide(image)
        size = 0
        if kind in (TIER_FULL, TIER_THUMB):
            estimate = cost(image, kind)
            if estimate is None:
                kind = KIND_DEAD
            else:
                size = estimate
                if kind == TIER_FULL:
                    cursor.mark_full(image)
        rows.append(_Row(key, image, kind, size))
    return rows


def _total(rows: list[_Row]) -> int:
    return sum(row.cost for row in rows)


MIN_THUMB_GAIN_RATIO = 0.8   # 缩略版须小于 full 版的该比例才值得降档


def _demote_oldest(
    rows: list[_Row],
    tiers: dict[str, str],
    from_tier: str,
    protect: int,
    cost: Callable[[dict[str, Any], str], int | None],
) -> bool:
    """把最旧的、处于 ``from_tier`` 的图片降一档；最新 ``protect`` 张受保护。

    full→thumb 只选缩略后确有收益的图：小图缩略版与原图几乎等大，降档只会
    白白改动提示词前缀而省不下字节。
    """
    rendered = [row for row in rows if row.kind in (TIER_FULL, TIER_THUMB)]
    for row in rendered[:max(0, len(rendered) - protect)]:
        if row.kind != from_tier or not row.key:
            continue
        if from_tier == TIER_FULL:
            thumb = cost(row.image, TIER_THUMB)
            if thumb is None or thumb >= row.cost * MIN_THUMB_GAIN_RATIO:
                continue
            tiers[row.key] = TIER_THUMB
        else:
            tiers[row.key] = TIER_TEXT
        return True
    return False


def is_cold(state: ReplayState, model: str, now: float) -> bool:
    """上游 Prompt Cache 是否大概率已冷：无记录 / 换了模型 / 闲置超过 TTL。"""
    if state.last_ts is None or state.last_model != model:
        return True
    return now - state.last_ts > _limit('COLD_AFTER_SECONDS')


def plan(
    seq: Any, state: ReplayState, *, model: str, now: float | None = None,
) -> bool:
    """按需降级旧图，返回 ``state.tiers`` 是否发生变化（调用方据此持久化）。

    每次模型请求前调用。没有触发条件时是纯读取（stat 已落盘的副本），不改任何状态。
    """
    slots = collect_slots(seq)
    if not slots:
        return False
    now = time.time() if now is None else now
    cost = _make_cost()
    tiers = state.tiers
    changed = False

    # 软触发：缓存已冷，压缩旧图不产生额外缓存代价
    if is_cold(state, model, now):
        keep = int(_limit('KEEP_FULL'))
        soft = _limit('SOFT_BYTES')
        while True:
            rows = _simulate(slots, tiers, cost)
            n_full = sum(1 for row in rows if row.kind == TIER_FULL)
            if n_full <= keep and _total(rows) <= soft:
                break
            if not _demote_oldest(rows, tiers, TIER_FULL, keep, cost):
                break
            changed = True
        while True:
            rows = _simulate(slots, tiers, cost)
            if _total(rows) <= soft:
                break
            if not _demote_oldest(rows, tiers, TIER_THUMB, keep, cost):
                break
            changed = True

    # 硬触发：不论冷热。滞回压到目标值，避免缓存热时每读一张图就断一次前缀
    hard = _limit('HARD_BYTES')
    rows = _simulate(slots, tiers, cost)
    if _total(rows) > hard:
        target = hard * _limit('HARD_TARGET_RATIO')
        for from_tier in (TIER_FULL, TIER_THUMB):
            while True:
                rows = _simulate(slots, tiers, cost)
                if _total(rows) <= target:
                    break
                if not _demote_oldest(rows, tiers, from_tier, 1, cost):
                    break
                changed = True
    return changed


def touch(seq: Any, state: ReplayState, model: str, now: float | None = None) -> bool:
    """登记一次成功的模型请求（缓存刚被写 / 读）。仅含图片的会话才记录，
    返回是否需要持久化。"""
    if not collect_slots(seq):
        return False
    state.last_ts = time.time() if now is None else now
    state.last_model = model
    return True
