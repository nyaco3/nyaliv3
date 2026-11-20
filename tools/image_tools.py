"""图片视觉工具：把图片持久化为 Artifact 并注入主模型上下文。"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from artifacts import save_generated_image, store_image_artifact
from client import generate_image, model_config
from .base_tool import Tool, noop_consumer


class ReadImageTool(Tool):
    """把图片保存到会话工作目录，并交给当前会话模型直接查看。"""

    _display_name = '读取图片'
    # 只读语义：落盘到 <数据目录>/pics 只是供回放引用的缓存副本，不改动源文件
    read_only = True
    # 图片经 __message_seq__ 暂存、由紧随的 tool 消息接收；并发时引擎给每个调用
    # 私有暂存 seq，图片不会挂错工具消息。Artifact 落盘为「临时文件 + os.replace」。
    parallel_safe = True

    @property
    def name(self) -> str:
        return 'read_image'

    @property
    def description(self) -> str:
        return (
            '读取一张本地或网络图片，持久化到当前会话 cwd 下的数据目录（默认 .nyaliv3）的 pics 中，'
            '并注入主对话上下文供当前模型直接查看。'
            'url 可传 HTTP(S) 图片地址、本地绝对路径、相对当前会话工作目录的路径或 data URL；'
            '图片最大 20 MB。不会启动独立的图片总结请求。'
            '仅在当前模型声明支持图片视觉时可用。'
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            'url': {
                'type': 'string',
                'description': '图片 URL 或本地图片路径（必填）',
            },
        }

    def execute(
        self,
        url: str,
        result_consumer=None,
        __model__: str | None = None,
        __cwd__: str | None = None,
        __message_seq__=None,
        **kwargs,
    ) -> str:
        consumer = result_consumer or noop_consumer
        if not __model__:
            raise RuntimeError('read_image 未收到当前模型配置')
        if not model_config(__model__).get('supports_vision', True):
            raise RuntimeError(f'当前模型 {__model__} 不支持图片视觉')
        if __message_seq__ is None:
            raise RuntimeError('read_image 未收到当前对话上下文')

        artifact = store_image_artifact(url, __cwd__)
        __message_seq__.add_image_input(artifact)
        consumer(f'查看图片：{artifact["label"]}')
        return (
            f'图片已读取'
        )


class GenerateImageTool(Tool):
    """调用当前模型的原生图片生成，并直接写入模型指定的项目路径。"""

    _display_name = '生成图片'

    @property
    def name(self) -> str:
        return 'generate_image'

    @property
    def description(self) -> str:
        return (
            '根据 prompt 生成图片并保存到当前工作目录内的指定 path。'
            'path 可使用相对当前工作目录的路径或工作目录内的绝对路径，'
            '扩展名支持 .png、.jpg、.jpeg、.webp；父目录不存在时会自动创建。'
            '工具结果会返回最终绝对路径，适合直接生成并应用项目图片资源。'
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            'path': {
                'type': 'string',
                'description': '图片输出路径，必须位于当前工作目录内。（必填）',
            },
            'prompt': {
                'type': 'string',
                'description': '用于生成图片的详细提示词。（必填）',
            },
            'overwrite': {
                'type': 'boolean',
                'description': '是否允许覆盖已存在的图片，默认为 false。',
            },
        }

    def execute(
        self,
        path: str,
        prompt: str,
        overwrite: bool = False,
        result_consumer=None,
        __model__: str | None = None,
        __cwd__: str | None = None,
        __message_seq__=None,
        **kwargs,
    ) -> dict:
        consumer = result_consumer or noop_consumer
        if not __model__:
            raise RuntimeError('generate_image 未收到当前模型配置')
        if not model_config(__model__).get('supports_image_generation', False):
            raise RuntimeError(f'当前模型 {__model__} 不支持图片生成')
        if __message_seq__ is None:
            raise RuntimeError('generate_image 未收到当前对话上下文')
        if not isinstance(path, str) or not path.strip():
            raise ValueError('path 必须是非空字符串')
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError('prompt 必须是非空字符串')
        suffix = Path(path.strip()).suffix.lower()
        output_format = {
            '.png': 'png', '.jpg': 'jpeg', '.jpeg': 'jpeg', '.webp': 'webp',
        }.get(suffix)
        if output_format is None:
            raise ValueError('path 扩展名只支持 .png、.jpg、.jpeg 或 .webp')

        generated = generate_image(__model__, prompt.strip(), output_format)
        artifact = save_generated_image(
            generated, path.strip(), __cwd__, overwrite=bool(overwrite),
        )
        __message_seq__.add_image_output(artifact)
        consumer(f'图片已生成：{artifact["path"]}')
        return {
            'ok': True,
            'path': artifact['path'],
            'mime_type': artifact['mime_type'],
            'size': artifact['size'],
            'dimensions': artifact['dimensions'],
            'revised_prompt': artifact['revised_prompt'],
        }


READ_IMAGE_TOOL = ReadImageTool()
GENERATE_IMAGE_TOOL = GenerateImageTool()
