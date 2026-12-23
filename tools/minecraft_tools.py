"""Nyaliv3 Minecraft Protocol API 工具。

通过本机 HTTP API 操作 Minecraft 主世界（Overworld）的方块，完整覆盖
``/block``、``/fill``、``/copy``、``/move``、``/circle`` 与 ``/draw``。
API 默认监听 ``localhost:25569``，区域类操作单次最多处理 32,768 个方块。
"""

from __future__ import annotations

import re
from typing import Any

import requests

from observability import network_call

from .base_tool import Tool, noop_consumer


DEFAULT_BASE_URL = "http://localhost:25569"
DEFAULT_TIMEOUT = 10
MAX_REGION_VOLUME = 32768
# 保留旧常量名，避免项目外部已有导入失效。
MAX_FILL_VOLUME = MAX_REGION_VOLUME
MAX_CIRCLE_RADIUS = 90
FILL_TYPES = ("实心", "空心", "棱框")
DRAW_AXES = ("+x", "-x", "+y", "-y", "+z", "-z")
_AXIS_PATTERN = re.compile(r"^[+-][xyz]$")


def _coordinate_schema(description: str) -> dict[str, Any]:
    return {
        "type": "object",
        "description": description,
        "properties": {
            "x": {"type": "integer"},
            "y": {"type": "integer"},
            "z": {"type": "integer"},
        },
        "required": ["x", "y", "z"],
        "additionalProperties": False,
    }


def _region_schema(description: str) -> dict[str, Any]:
    return {
        "type": "object",
        "description": description,
        "properties": {
            "from": _coordinate_schema("区域端点一（闭区间）"),
            "to": _coordinate_schema("区域端点二（闭区间）"),
        },
        "required": ["from", "to"],
        "additionalProperties": False,
    }


def _states_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "description": "可选 BlockState 属性；省略时使用方块默认状态",
    }


def _coordinate_error(position: Any, name: str) -> str | None:
    """校验一个只包含 x/y/z 整数坐标的位置对象。"""
    if not isinstance(position, dict):
        return f"{name} 必须是包含 x、y、z 的对象"
    for axis in ("x", "y", "z"):
        if axis not in position:
            return f"缺少参数：{name}.{axis}"
        value = position[axis]
        if isinstance(value, bool) or not isinstance(value, int):
            return f"{name}.{axis} 必须是整数"
    extras = set(position) - {"x", "y", "z"}
    if extras:
        return f"{name} 包含未知字段：{', '.join(sorted(map(str, extras)))}"
    return None


def _region_error(region: Any, name: str) -> str | None:
    if not isinstance(region, dict):
        return f"{name} 必须是包含 from、to 的区域对象"
    for endpoint in ("from", "to"):
        if endpoint not in region:
            return f"缺少参数：{name}.{endpoint}"
        error = _coordinate_error(region[endpoint], f"{name}.{endpoint}")
        if error:
            return error
    extras = set(region) - {"from", "to"}
    if extras:
        return f"{name} 包含未知字段：{', '.join(sorted(map(str, extras)))}"
    return None


def _block_error(block_id: Any, states: Any) -> str | None:
    """校验方块 ID 与可选 BlockState。具体 ID/属性合法性由服务端判定。"""
    if not isinstance(block_id, str) or not block_id.strip():
        return "id 必须是非空的 Block Registry ID"
    if states is not None and not isinstance(states, dict):
        return "states 必须是对象"
    return None


def _region_dimensions(region: dict[str, dict[str, int]]) -> tuple[int, int, int]:
    return tuple(
        abs(region["from"][axis] - region["to"][axis]) + 1
        for axis in ("x", "y", "z")
    )


def _volume(dimensions: tuple[int, ...]) -> int:
    result = 1
    for length in dimensions:
        result *= length
    return result


def _volume_error(volume: int, operation: str) -> str | None:
    if volume > MAX_REGION_VOLUME:
        return (
            f"{operation}区域包含 {volume} 个方块，超过单次上限 "
            f"{MAX_REGION_VOLUME}"
        )
    return None


def _matching_regions_error(source: Any, target: Any) -> tuple[str | None, int]:
    error = _region_error(source, "source") or _region_error(target, "target")
    if error:
        return error, 0
    source_dimensions = _region_dimensions(source)
    target_dimensions = _region_dimensions(target)
    if source_dimensions != target_dimensions:
        return (
            "source 与 target 的尺寸必须分别相同；"
            f"当前为 {source_dimensions} 和 {target_dimensions}",
            0,
        )
    volume = _volume(source_dimensions)
    return _volume_error(volume, "操作"), volume


def _draw_dimensions(content: Any) -> tuple[tuple[int, ...] | None, str | None]:
    """解析 draw 的 1D/2D/3D 规则内容，维度顺序与 axis 顺序一致。"""
    if isinstance(content, str):
        if not content:
            return None, "content 不能为空"
        return (len(content),), None

    if not isinstance(content, list) or not content:
        return None, "content 必须是非空字符串、字符串数组或二维字符串数组"

    if all(isinstance(row, str) for row in content):
        width = len(content[0])
        if width == 0:
            return None, "content 中的字符串不能为空"
        if any(len(row) != width for row in content):
            return None, "二维 content 的所有字符串长度必须一致"
        return (len(content), width), None

    if not all(isinstance(layer, list) for layer in content):
        return None, "content 的嵌套结构不规则"

    layer_height = len(content[0])
    if layer_height == 0:
        return None, "三维 content 的子数组不能为空"
    if any(len(layer) != layer_height for layer in content):
        return None, "三维 content 的所有子数组长度必须一致"
    if any(not isinstance(row, str) for layer in content for row in layer):
        return None, "三维 content 的最内层元素必须是字符串"

    width = len(content[0][0])
    if width == 0:
        return None, "content 中的字符串不能为空"
    if any(len(row) != width for layer in content for row in layer):
        return None, "三维 content 的所有字符串长度必须一致"
    return (len(content), layer_height, width), None


def _draw_characters(content: Any, dimensions: tuple[int, ...]):
    if len(dimensions) == 1:
        yield from content
    elif len(dimensions) == 2:
        for row in content:
            yield from row
    else:
        for layer in content:
            for row in layer:
                yield from row


class _MinecraftApiTool(Tool):
    """Minecraft 工具共用的 HTTP 请求与错误处理。"""

    additional_properties = False

    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    @staticmethod
    def _invalid(msg: str, result_consumer) -> dict[str, Any]:
        result_consumer(msg, False)
        return {"ok": False, "msg": msg}

    def _request(
        self,
        method: str,
        path: str,
        *,
        result_consumer,
        success_message: str,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        try:
            response = network_call(
                'tool.minecraft', requests.request, method, url,
                params=params,
                json=json_body,
                timeout=self.timeout,
            )
        except requests.Timeout:
            return self._invalid(
                f"Minecraft API 请求超时（{self.timeout}s）：{method} {url}",
                result_consumer,
            )
        except requests.RequestException as exc:
            return self._invalid(f"Minecraft API 请求失败：{exc}", result_consumer)

        try:
            payload = response.json()
        except ValueError:
            preview = response.text[:200].strip()
            detail = f"；响应内容：{preview}" if preview else ""
            return self._invalid(
                f"Minecraft API 返回了非 JSON 响应（HTTP {response.status_code}）{detail}",
                result_consumer,
            )

        if not isinstance(payload, dict):
            return self._invalid(
                f"Minecraft API 返回格式错误：应为 JSON 对象，实际为 {type(payload).__name__}",
                result_consumer,
            )

        # HTTP 状态和 payload.ok 必须同时成功，避免冲突响应被误报为成功。
        api_ok = response.ok and payload.get("ok") is True
        if not api_ok and payload.get("ok") is not False:
            payload = {**payload, "ok": False}
        if not api_ok and not payload.get("msg"):
            payload["msg"] = f"Minecraft API 请求失败（HTTP {response.status_code}）"

        message = payload.get("msg") or success_message
        result_consumer(str(message), api_ok)
        return payload


class MinecraftGetBlockTool(_MinecraftApiTool):
    """获取指定坐标处的 BlockState。"""

    _display_name = "获取 Minecraft 方块"
    read_only = True
    # 每次调用独立 HTTP GET；写类方块工具不并发，作为屏障保持原有先后顺序
    parallel_safe = True
    required_parameters = ("x", "y", "z")

    @property
    def name(self) -> str:
        return "minecraft_get_block"

    @property
    def description(self) -> str:
        return (
            "获取 Minecraft 主世界指定整数坐标处的方块，返回 Registry ID 和全部 "
            "BlockState 属性。"
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "x": {"type": "integer", "description": "X 坐标"},
            "y": {"type": "integer", "description": "Y 坐标"},
            "z": {"type": "integer", "description": "Z 坐标"},
        }

    def execute(self, x: int, y: int, z: int, result_consumer=None, **kwargs) -> dict[str, Any]:
        result_consumer = result_consumer or noop_consumer
        position = {"x": x, "y": y, "z": z}
        error = _coordinate_error(position, "坐标")
        if error:
            return self._invalid(error, result_consumer)
        return self._request(
            "GET", "/block", params=position, result_consumer=result_consumer,
            success_message=f"已获取方块 ({x}, {y}, {z})",
        )


class MinecraftSetBlockTool(_MinecraftApiTool):
    """在指定坐标设置方块。"""

    _display_name = "设置 Minecraft 方块"
    required_parameters = ("x", "y", "z", "id")

    @property
    def name(self) -> str:
        return "minecraft_set_block"

    @property
    def description(self) -> str:
        return (
            "在 Minecraft 主世界指定整数坐标放置或替换方块。id 使用 namespace:path；"
            "states 可选。连接、供能、形状等状态可能被游戏邻居更新重新计算，后续读取到的"
            "稳定状态才是权威结果。"
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "x": {"type": "integer", "description": "X 坐标"},
            "y": {"type": "integer", "description": "Y 坐标"},
            "z": {"type": "integer", "description": "Z 坐标"},
            "id": {"type": "string", "minLength": 1, "description": "方块 Registry ID"},
            "states": _states_schema(),
        }

    def execute(
        self, x: int, y: int, z: int, id: str,
        states: dict[str, Any] | None = None, result_consumer=None, **kwargs,
    ) -> dict[str, Any]:
        result_consumer = result_consumer or noop_consumer
        position = {"x": x, "y": y, "z": z}
        error = _coordinate_error(position, "坐标") or _block_error(id, states)
        if error:
            return self._invalid(error, result_consumer)
        body: dict[str, Any] = {**position, "id": id}
        if states is not None:
            body["states"] = states
        return self._request(
            "PUT", "/block", json_body=body, result_consumer=result_consumer,
            success_message=f"已设置方块 ({x}, {y}, {z})",
        )


class MinecraftDeleteBlockTool(_MinecraftApiTool):
    """删除指定坐标处的方块，不生成掉落物。"""

    _display_name = "删除 Minecraft 方块"
    required_parameters = ("x", "y", "z")

    @property
    def name(self) -> str:
        return "minecraft_delete_block"

    @property
    def description(self) -> str:
        return (
            "删除 Minecraft 主世界指定整数坐标处的方块，不生成掉落物。"
            "目标位置为空气时 API 返回失败。"
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "x": {"type": "integer", "description": "X 坐标"},
            "y": {"type": "integer", "description": "Y 坐标"},
            "z": {"type": "integer", "description": "Z 坐标"},
        }

    def execute(self, x: int, y: int, z: int, result_consumer=None, **kwargs) -> dict[str, Any]:
        result_consumer = result_consumer or noop_consumer
        position = {"x": x, "y": y, "z": z}
        error = _coordinate_error(position, "坐标")
        if error:
            return self._invalid(error, result_consumer)
        return self._request(
            "DELETE", "/block", params=position, result_consumer=result_consumer,
            success_message=f"已删除方块 ({x}, {y}, {z})",
        )


class MinecraftFillTool(_MinecraftApiTool):
    """使用指定 BlockState 填充长方体的实体、外壳或棱框。"""

    _display_name = "填充 Minecraft 区域"
    required_parameters = ("from", "to", "id", "destroy", "type")

    @property
    def name(self) -> str:
        return "minecraft_fill"

    @property
    def description(self) -> str:
        return (
            "使用指定方块填充 from 与 to（闭区间）之间的长方体。type 必须为实心、"
            "空心或棱框。destroy=true 会替换已有方块，且空心/棱框的非形状部分会被清空；"
            "false 时仅在空气处放置并保留其他位置。单次最多 32768 个方块。"
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "from": _coordinate_schema("区域端点一（闭区间，端点顺序不限）"),
            "to": _coordinate_schema("区域端点二（闭区间，端点顺序不限）"),
            "id": {"type": "string", "minLength": 1, "description": "填充方块 Registry ID"},
            "states": _states_schema(),
            "destroy": {
                "type": "boolean",
                "description": "是否替换已有方块；空心/棱框时也决定是否清空内部",
            },
            "type": {
                "type": "string", "enum": list(FILL_TYPES),
                "description": "填充类型：实心、空心或棱框",
            },
        }

    def execute(
        self, id: str, destroy: bool, type: str,
        to: dict[str, int] | None = None,
        states: dict[str, Any] | None = None,
        result_consumer=None,
        from_pos: dict[str, int] | None = None,
        **kwargs,
    ) -> dict[str, Any]:
        """``from`` 是 Python 关键字，因此从 kwargs 读取；from_pos 供代码直调。"""
        result_consumer = result_consumer or noop_consumer
        start = kwargs.get("from", from_pos)
        error = (
            _coordinate_error(start, "from")
            or _coordinate_error(to, "to")
            or _block_error(id, states)
        )
        if error:
            return self._invalid(error, result_consumer)
        if not isinstance(destroy, bool):
            return self._invalid("destroy 必须是布尔值", result_consumer)
        if type not in FILL_TYPES:
            return self._invalid(
                f"type 必须是以下值之一：{', '.join(FILL_TYPES)}", result_consumer,
            )

        dimensions = tuple(abs(start[a] - to[a]) + 1 for a in ("x", "y", "z"))
        volume = _volume(dimensions)
        error = _volume_error(volume, "填充")
        if error:
            return self._invalid(error, result_consumer)

        body: dict[str, Any] = {
            "from": start, "to": to, "id": id, "destroy": destroy, "type": type,
        }
        if states is not None:
            body["states"] = states
        return self._request(
            "PUT", "/fill", json_body=body, result_consumer=result_consumer,
            success_message=f"已填充区域（体积 {volume}）",
        )


class _MinecraftTransferTool(_MinecraftApiTool):
    """复制与移动工具的共用实现。"""

    required_parameters = ("source", "target")
    operation_name = ""
    endpoint = ""

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "source": _region_schema("源区域（闭区间，端点顺序不限）"),
            "target": _region_schema("目标区域（闭区间，端点顺序不限）"),
        }

    def execute(
        self, source: dict[str, Any], target: dict[str, Any],
        result_consumer=None, **kwargs,
    ) -> dict[str, Any]:
        result_consumer = result_consumer or noop_consumer
        error, volume = _matching_regions_error(source, target)
        if error:
            return self._invalid(error, result_consumer)
        return self._request(
            "PUT", self.endpoint, json_body={"source": source, "target": target},
            result_consumer=result_consumer,
            success_message=f"已{self.operation_name} {volume} 个方块",
        )


class MinecraftCopyTool(_MinecraftTransferTool):
    """复制同尺寸区域（包含空气，不包含方块实体 NBT）。"""

    _display_name = "复制 Minecraft 区域"
    operation_name = "复制"
    endpoint = "/copy"

    @property
    def name(self) -> str:
        return "minecraft_copy"

    @property
    def description(self) -> str:
        return (
            "把 source 区域的全部方块状态（包含空气）复制到同尺寸 target 区域。"
            "各区域均按最小坐标到最大坐标对应；不复制箱子内容等方块实体 NBT。"
            "单次最多 32768 个方块。"
        )


class MinecraftMoveTool(_MinecraftTransferTool):
    """移动同尺寸区域（支持源和目标重叠）。"""

    _display_name = "移动 Minecraft 区域"
    operation_name = "移动"
    endpoint = "/move"

    @property
    def name(self) -> str:
        return "minecraft_move"

    @property
    def description(self) -> str:
        return (
            "把 source 区域的全部方块状态移动到同尺寸 target 区域。支持区域重叠；"
            "服务端会先保存源状态，再清空源区域并写入目标。不移动箱子内容等方块实体 NBT。"
            "单次最多 32768 个方块。"
        )


class MinecraftCircleTool(_MinecraftApiTool):
    """在指定轴的垂直平面绘制实心圆或圆周。"""

    _display_name = "绘制 Minecraft 圆形"
    required_parameters = ("center", "axis", "radius", "hollow", "id")

    @property
    def name(self) -> str:
        return "minecraft_circle"

    @property
    def description(self) -> str:
        return (
            "以 center 为圆心，在 axis 法向轴对应的平面绘制圆。axis=x/y/z 分别表示 "
            "YZ/XZ/XY 平面；hollow=true 绘制圆周，否则绘制实心圆。半径为 0 到 90。"
            "返回 changed 和 ASCII shape（# 为填充位置）。ASCII 方向：axis=x 时向右 +z、"
            "向上 +y；axis=y 时向右 +x、向上 -z；axis=z 时向右 +x、向上 +y。"
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "center": _coordinate_schema("圆心坐标"),
            "axis": {
                "type": "string", "enum": ["x", "y", "z"],
                "description": "圆所在平面的法向轴：x、y 或 z",
            },
            "radius": {
                "type": "integer", "minimum": 0, "maximum": MAX_CIRCLE_RADIUS,
                "description": "圆半径（0 到 90）",
            },
            "hollow": {"type": "boolean", "description": "true 画圆周，false 画实心圆"},
            "id": {"type": "string", "minLength": 1, "description": "填充方块 Registry ID"},
            "states": _states_schema(),
        }

    def execute(
        self, center: dict[str, int], axis: str, radius: int, hollow: bool, id: str,
        states: dict[str, Any] | None = None, result_consumer=None, **kwargs,
    ) -> dict[str, Any]:
        result_consumer = result_consumer or noop_consumer
        error = _coordinate_error(center, "center") or _block_error(id, states)
        if error:
            return self._invalid(error, result_consumer)
        if axis not in ("x", "y", "z"):
            return self._invalid("axis 必须是 x、y 或 z", result_consumer)
        if isinstance(radius, bool) or not isinstance(radius, int):
            return self._invalid("radius 必须是整数", result_consumer)
        if radius < 0 or radius > MAX_CIRCLE_RADIUS:
            return self._invalid(
                f"radius 必须在 0 到 {MAX_CIRCLE_RADIUS} 之间", result_consumer,
            )
        area = (2 * radius + 1) ** 2
        if area > MAX_REGION_VOLUME:
            return self._invalid(
                f"圆形边界框包含 {area} 个位置，超过单次上限 {MAX_REGION_VOLUME}",
                result_consumer,
            )
        if not isinstance(hollow, bool):
            return self._invalid("hollow 必须是布尔值", result_consumer)

        body: dict[str, Any] = {
            "center": center, "axis": axis, "radius": radius,
            "hollow": hollow, "id": id,
        }
        if states is not None:
            body["states"] = states
        return self._request(
            "PUT", "/circle", json_body=body, result_consumer=result_consumer,
            success_message=f"已绘制半径 {radius} 的圆形",
        )


class MinecraftDrawTool(_MinecraftApiTool):
    """根据单字符调色板绘制一至三维规则内容。"""

    _display_name = "调色板绘制 Minecraft 内容"
    required_parameters = ("mapping", "content", "axis", "from", "to")

    @property
    def name(self) -> str:
        return "minecraft_draw"

    @property
    def description(self) -> str:
        return (
            "把 mapping 中的单字符映射为方块，并按 axis 从外层到内层绘制 1D、2D 或 3D "
            "content。轴格式为 [+-][xyz] 且坐标轴不可重复；from 是全零索引起点，to 必须与"
            "内容尺寸和方向精确一致。内容必须非空、规则，单次最多 32768 个方块。"
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "mapping": {
                "type": "object",
                "description": "单字符到方块 Registry ID 的映射",
                "minProperties": 1,
                "additionalProperties": {"type": "string", "minLength": 1},
            },
            "content": {
                "description": "1D 字符串、2D 字符串数组或 3D 二维字符串数组",
                "anyOf": [
                    {"type": "string", "minLength": 1},
                    {
                        "type": "array", "minItems": 1,
                        "items": {"type": "string", "minLength": 1},
                    },
                    {
                        "type": "array", "minItems": 1,
                        "items": {
                            "type": "array", "minItems": 1,
                            "items": {"type": "string", "minLength": 1},
                        },
                    },
                ],
            },
            "axis": {
                "type": "array", "minItems": 1, "maxItems": 3, "uniqueItems": True,
                "items": {"type": "string", "enum": list(DRAW_AXES)},
                "description": "各内容维度从外到内对应的有向坐标轴",
            },
            "from": _coordinate_schema("内容索引全为 0 时的起点"),
            "to": _coordinate_schema("按内容尺寸和轴方向计算出的终点"),
        }

    def execute(
        self, mapping: dict[str, str], content: Any, axis: list[str],
        to: dict[str, int] | None = None, result_consumer=None,
        from_pos: dict[str, int] | None = None, **kwargs,
    ) -> dict[str, Any]:
        """``from`` 从 kwargs 读取；from_pos 供 Python 代码直调。"""
        result_consumer = result_consumer or noop_consumer
        start = kwargs.get("from", from_pos)
        error = _coordinate_error(start, "from") or _coordinate_error(to, "to")
        if error:
            return self._invalid(error, result_consumer)

        if not isinstance(mapping, dict) or not mapping:
            return self._invalid("mapping 必须是非空对象", result_consumer)
        for char, block_id in mapping.items():
            if not isinstance(char, str) or len(char) != 1:
                return self._invalid("mapping 的每个键必须是单个字符", result_consumer)
            error = _block_error(block_id, None)
            if error:
                return self._invalid(f"mapping[{char!r}]：{error}", result_consumer)

        dimensions, error = _draw_dimensions(content)
        if error:
            return self._invalid(error, result_consumer)
        assert dimensions is not None

        if not isinstance(axis, list) or len(axis) != len(dimensions):
            return self._invalid(
                f"axis 长度必须等于 content 维数 {len(dimensions)}", result_consumer,
            )
        seen_axes: set[str] = set()
        for item in axis:
            if not isinstance(item, str) or not _AXIS_PATTERN.fullmatch(item):
                return self._invalid("axis 每项必须符合 [+-][xyz]", result_consumer)
            coordinate_axis = item[1]
            if coordinate_axis in seen_axes:
                return self._invalid("axis 中同一个坐标轴不可重复出现", result_consumer)
            seen_axes.add(coordinate_axis)

        volume = _volume(dimensions)
        error = _volume_error(volume, "绘制")
        if error:
            return self._invalid(error, result_consumer)

        unknown = sorted(set(_draw_characters(content, dimensions)) - set(mapping))
        if unknown:
            return self._invalid(
                "content 包含 mapping 中不存在的字符："
                + ", ".join(repr(char) for char in unknown),
                result_consumer,
            )

        expected_to = dict(start)
        for directed_axis, length in zip(axis, dimensions):
            direction = 1 if directed_axis[0] == "+" else -1
            expected_to[directed_axis[1]] += direction * (length - 1)
        if to != expected_to:
            return self._invalid(
                f"to 与 content/axis 不一致，应为 {expected_to}，实际为 {to}",
                result_consumer,
            )

        body = {
            "mapping": mapping, "content": content, "axis": axis,
            "from": start, "to": to,
        }
        return self._request(
            "PUT", "/draw", json_body=body, result_consumer=result_consumer,
            success_message=f"已绘制 {volume} 个方块",
        )


__all__ = [
    "DEFAULT_BASE_URL",
    "DEFAULT_TIMEOUT",
    "MAX_REGION_VOLUME",
    "MAX_FILL_VOLUME",
    "MAX_CIRCLE_RADIUS",
    "FILL_TYPES",
    "DRAW_AXES",
    "MinecraftGetBlockTool",
    "MinecraftSetBlockTool",
    "MinecraftDeleteBlockTool",
    "MinecraftFillTool",
    "MinecraftCopyTool",
    "MinecraftMoveTool",
    "MinecraftCircleTool",
    "MinecraftDrawTool",
]
