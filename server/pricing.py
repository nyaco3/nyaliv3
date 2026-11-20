"""模型开销计算（元 / 百万 tokens）。

模型单价存于 model_sources.db 的 ``models`` 表；endpoint、协议、provider 与凭据存于
``model_connections``，模型通过 ``connection_id`` 关联连接源。代码不维护预设价格。

**未定价 ≠ 免费。**模型没有登记单价（或模型已被删除）时，本模块的
``compute_cost_known`` 返回 ``None``，调用方必须把该次调用记为「费用未知」
（``cost_complete=false`` + ``unknown_cost_attempts``），不得按 0 元计入。
``compute_cost`` 保留旧签名与旧语义（未定价按 0 计算），仅用于兼容既有调用点。
"""

from __future__ import annotations

from model_sources import ZERO_PRICE, get_default_model_source_store


def price_for(model: str | None) -> dict[str, float]:
    """读取模型源单价；未定价或模型不存在时返回零费率。"""
    if not model:
        return dict(ZERO_PRICE)
    source = get_default_model_source_store().get(model)
    if source is None or source.get('price') is None:
        return dict(ZERO_PRICE)
    return dict(source['price'])


def price_known(model: str | None) -> bool:
    """该模型是否登记了可用于计费的单价。

    True  —— 有明确单价（可能全为 0，即用户登记的免费模型）；
    False —— 没登记单价 / 模型不存在，费用**未知**，不能当免费。
    """
    if not model:
        return False
    try:
        source = get_default_model_source_store().get(model)
    except Exception:
        # 模型库不可读时同样按「未知」处理，绝不静默当免费
        return False
    return bool(source is not None and source.get('price') is not None)


def _raw_cost(hit: int, miss: int, completion: int, model: str | None, write: int) -> float:
    p = price_for(model)
    cost = (
        int(hit) * p['hit']
        + int(miss) * p['miss']
        + int(completion) * p['out']
        + int(write) * p['write']
    ) / 1_000_000.0
    return round(cost, 6)


def compute_cost(
    hit: int,
    miss: int,
    completion: int,
    model: str | None = None,
    *,
    write: int = 0,
) -> float:
    """按模型源中登记的 hit/miss/out/write 单价计算人民币开销（旧签名）。

    未定价模型返回 0.0——该语义只适用于「无法区分未知与免费」的旧调用点；
    新代码请改用 ``compute_cost_known``。
    """
    return _raw_cost(hit, miss, completion, model, write)


def compute_cost_known(
    hit: int,
    miss: int,
    completion: int,
    model: str | None = None,
    *,
    write: int = 0,
) -> float | None:
    """同 ``compute_cost``，但未定价模型返回 ``None``（费用未知）。

    调用方据此区分「本轮 0 元」与「本轮费用无法计算」，后者必须计入
    ``unknown_cost_attempts`` 并把会话计量标记为不完整。
    """
    if not price_known(model):
        return None
    return _raw_cost(hit, miss, completion, model, write)
