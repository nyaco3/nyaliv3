"""App Block 工具：把一个或多个自包含 HTML 卡片交给 Web 宿主流式渲染。"""
from __future__ import annotations

import re
import uuid
from typing import Any

from .base_tool import Tool, noop_consumer


VISUALIZATION_CONTENT_MAX = 200_000
VISUALIZATION_TOTAL_CONTENT_MAX = 400_000
APP_BLOCKS_MAX = 12
APP_BLOCK_ID_MAX = 128
APP_BLOCK_LANGUAGE = 'html'
APP_BLOCK_ENTRYPOINT = 'index.html'
APP_BLOCK_BUNDLE_VERSION = 1

_APP_BLOCK_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$')

# 指引只讲「何时可视化 + 如何选型」；卡片结构、布局与交互规范由
# VisualizeTool.description 单一承载，此处不复述。
VISUALIZATION_SYSTEM_GUIDE = """# 可视化

先判断信息是否具有值得视觉表达的空间、结构、时间、数量或关系特征。只有当可视化能明显降低理解成本、揭示纯文本不易呈现的模式，或帮助用户比较与探索时，才调用 `visualize`；简短文字、列表或表格更准确直接时，不要仅仅因为“可以画成图”就调用。

按信息特征选型，不要机械套用固定图表：

- 数量比较：条形图、点图
- 时间变化：折线图、面积图、时间线
- 构成关系：堆叠图、条形图；类别很少时可考虑饼图
- 相关性：散点图
- 层级关系：树状图
- 依赖和网络：有向图、网络图
- 系统架构：架构图
- 事件顺序：时间线、序列图
- 状态与转换：状态机
- 多维特征：雷达图、平行坐标图
- 矩阵关系：热力图
- 处理过程：流程图
- 动态机制：交互式模拟或解释器

调用后可以补充简短结论，但不要在正文中完整重复 App Block 已表达的结构和数据。卡片结构、布局与交互规范以 `visualize` 函数定义为准。"""


_VISUALIZE_DESCRIPTION = """在聊天界面中创建或更新一组可交互的 App Block 卡片。

一个 App Block 就是一张自包含的 HTML fragment 卡片，不是完整网页、React component 或 JSON 图表 Schema。宿主把每个 `blocks[]` 项分别放入独立 sandbox 的 `<main>`，再将这些卡片直接、流式地排列在聊天内容中。

调用方式：
- `blocks` 可包含 1～12 个项目；一次调用可同时创建多张卡片。
- 新建卡片时只传 `content`，工具结果会按数组顺序返回 `app_block_id`。
- 更新卡片时在对应项目中复用 `app_block_id`，同时提交完整 `content`；不要发送 DOM patch。
- 同一次调用可以混合创建与更新。

每个 `content` 的唯一根元素就是最终可见卡片本身：它应自行拥有所需的背景、边框、圆角、内边距和内部布局。宿主不会再添加标题栏、白色外壳、展开按钮或全屏组件。如果卡片需要标题，把标题作为卡片内容的一部分。

推荐骨架：
```html
<section id="metric-48291" class="w-full min-w-0 rounded-xl border bg-viz-card p-4">
  ...一张立即可见的卡片...
  <script>
  (() => {
    const root = document.getElementById('metric-48291');
    if (!root || root.dataset.ready === '1') return;
    root.dataset.ready = '1';
    // 所有查询、监听器和状态都限制在 root 内。
  })();
  </script>
</section>
```

布局与图形约定：
- 根卡片流式占满宿主分配给它的宽度；不要写死 736px、100vw、100vh 或固定页面高度。
- 多张同级卡片必须拆成多个 `blocks[]` 项，让宿主排列；卡片内部布局仍可使用响应式 Grid/Flex。
- 所有子项允许 `min-width: 0`；避免横向溢出和任何滚动区域。
- SVG 必须有 viewBox，并通过 `w-full` 或等价局部样式随容器缩放。
- 宿主提供常用 Tailwind utility；复杂视觉可在 fragment 内放置作用域限定到根卡片的 `<style>`。
- 使用自然高度，不制造空白占位。

控件与交互约定：
- 使用真正的 button/input/select；按钮设置 `type="button"`，触摸目标建议至少 44×44 CSS px。
- toggle 或模式按钮用 `aria-pressed` 表达状态。
- 监听器和 DOM 查询从唯一 root 开始；表单提交需 preventDefault()，数值需解析、验证并限制范围。
- Hover 只能增强交互；触摸点击也必须可选择，已选详情应持续显示。
- JavaScript 最多使用一个最终 `<script>`，位于完整 markup 后，立即初始化并用 dataset guard 保证只执行一次。

主题变量：
- `--viz-text`：主要文本
- `--viz-muted`：次要文本
- `--viz-border`：边框
- `--viz-card`：卡片表面
- `--viz-panel`：局部分组表面
- `--viz-accent` / `--viz-accent-bg`：强调色与选中状态背景
- 兼容变量：`--viz-bg`、`--viz-surface`、`--viz-accent-soft`、`--viz-warm`、`--viz-danger`

不要生成：
- 完整 `<html>`、`<head>` 或页面级 `<body>`
- 外层 App Block 集合容器、标题栏、展开按钮、全屏组件
- Tailwind loader、外部 script、iframe

安全边界：
- 不发起 fetch() 或任何网络请求，不依赖外部资源
- 不使用 localStorage、sessionStorage、Cookie、剪贴板、通知、全屏、摄像头、麦克风或地理位置
- 不修改 root 之外的内容，不注册全局事件处理器
- 元素 ID 必须唯一，计算工作必须有明确上限，所有可见控件都必须有效

请直接在 `blocks` 中提交完整、自包含的卡片 fragment，不要返回构建说明。"""


class VisualizeTool(Tool):
    """接收一组 App Block 卡片；实际 sandbox 与流式排版由 Web 宿主提供。"""

    _display_name = '可视化'
    required_parameters = ('blocks',)
    additional_properties = False

    @property
    def name(self) -> str:
        return 'visualize'

    @property
    def description(self) -> str:
        return _VISUALIZE_DESCRIPTION

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            'blocks': {
                'type': 'array',
                'minItems': 1,
                'maxItems': APP_BLOCKS_MAX,
                'description': '本次要创建或更新的 App Block 卡片，按期望展示顺序排列。',
                'items': {
                    'type': 'object',
                    'additionalProperties': False,
                    'required': ['content'],
                    'properties': {
                        'app_block_id': {
                            'type': 'string',
                            'minLength': 1,
                            'maxLength': APP_BLOCK_ID_MAX,
                            'pattern': r'^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$',
                            'description': '更新既有卡片时复用其 ID；新建时省略。',
                        },
                        'content': {
                            'type': 'string',
                            'minLength': 1,
                            'maxLength': VISUALIZATION_CONTENT_MAX,
                            'description': '一张卡片的完整 HTML fragment；唯一根元素就是可见卡片。',
                        },
                    },
                },
            },
            'language': {
                'type': 'string',
                'enum': [APP_BLOCK_LANGUAGE],
                'default': APP_BLOCK_LANGUAGE,
                'description': '内容源码语言；Bundle v1 固定为 html。',
            },
            'entrypoint': {
                'type': 'string',
                'enum': [APP_BLOCK_ENTRYPOINT],
                'default': APP_BLOCK_ENTRYPOINT,
                'description': 'Bundle 入口路径；Bundle v1 固定为 index.html。',
            },
            'bundle_version': {
                'type': 'integer',
                'enum': [APP_BLOCK_BUNDLE_VERSION],
                'default': APP_BLOCK_BUNDLE_VERSION,
                'description': 'App Block Bundle 元数据版本。',
            },
        }

    def execute(
        self,
        blocks: list[dict[str, Any]],
        language: str = APP_BLOCK_LANGUAGE,
        entrypoint: str = APP_BLOCK_ENTRYPOINT,
        bundle_version: int = APP_BLOCK_BUNDLE_VERSION,
        result_consumer=None,
        **kwargs,
    ) -> dict[str, Any]:
        consumer = result_consumer or noop_consumer
        unexpected = sorted(key for key in kwargs if not key.startswith('__'))
        if unexpected:
            names = '、'.join(unexpected)
            raise ValueError(f'包含未知参数：{names}')
        if language != APP_BLOCK_LANGUAGE:
            raise ValueError(f'language 必须是 {APP_BLOCK_LANGUAGE!r}')
        if entrypoint != APP_BLOCK_ENTRYPOINT:
            raise ValueError(f'entrypoint 必须是 {APP_BLOCK_ENTRYPOINT!r}')
        if isinstance(bundle_version, bool) or bundle_version != APP_BLOCK_BUNDLE_VERSION:
            raise ValueError(f'bundle_version 必须是 {APP_BLOCK_BUNDLE_VERSION}')
        if not isinstance(blocks, list) or not blocks:
            raise ValueError('blocks 必须是非空数组')
        if len(blocks) > APP_BLOCKS_MAX:
            raise ValueError(f'blocks 不能超过 {APP_BLOCKS_MAX} 项')

        normalized: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        total_content_length = 0
        created = 0
        updated = 0

        for index, block in enumerate(blocks):
            if not isinstance(block, dict):
                raise ValueError(f'blocks[{index}] 必须是对象')
            unknown = set(block) - {'app_block_id', 'content'}
            if unknown:
                names = '、'.join(sorted(unknown))
                raise ValueError(f'blocks[{index}] 包含未知字段：{names}')

            content = block.get('content')
            if not isinstance(content, str) or not content.strip():
                raise ValueError(f'blocks[{index}].content 必须是非空字符串')
            if len(content) > VISUALIZATION_CONTENT_MAX:
                raise ValueError(
                    f'blocks[{index}].content 不能超过 {VISUALIZATION_CONTENT_MAX} 个字符'
                )
            total_content_length += len(content)

            raw_id = block.get('app_block_id')
            if raw_id is None:
                app_block_id = f'app-block-{uuid.uuid4().hex}'
                operation = 'created'
                created += 1
            else:
                if not isinstance(raw_id, str):
                    raise ValueError(f'blocks[{index}].app_block_id 必须是字符串')
                app_block_id = raw_id.strip()
                if not _APP_BLOCK_ID_RE.fullmatch(app_block_id):
                    raise ValueError(f'blocks[{index}].app_block_id 格式无效')
                operation = 'updated'
                updated += 1

            if app_block_id in seen_ids:
                raise ValueError(f'blocks[{index}].app_block_id 在同一次调用中重复')
            seen_ids.add(app_block_id)
            normalized.append({
                'index': index,
                'app_block_id': app_block_id,
                'operation': operation,
            })

        if total_content_length > VISUALIZATION_TOTAL_CONTENT_MAX:
            raise ValueError(
                f'blocks content 总长度不能超过 {VISUALIZATION_TOTAL_CONTENT_MAX} 个字符'
            )

        consumer(
            f'已展示 {len(normalized)} 个 App Block（新建 {created}，更新 {updated}）'
        )
        return {
            'ok': True,
            'rendered': True,
            'kind': 'app_block_bundle',
            'block_count': len(normalized),
            'blocks': normalized,
            'language': APP_BLOCK_LANGUAGE,
            'entrypoint': APP_BLOCK_ENTRYPOINT,
            'bundle_version': APP_BLOCK_BUNDLE_VERSION,
        }


VISUALIZE_TOOL = VisualizeTool()
