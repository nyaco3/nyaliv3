"""只通过当前会话的授权附件调用独立的托管视频请求。"""
from client import analyze_video, model_config
from media_files import video_enabled
from .base_tool import Tool


class ReadVideoTool(Tool):
    name = 'read_video'
    _display_name = '分析视频'
    main_scope_only = True
    description = ('按用户消息中的 attachment_id 分析视频附件及音轨，返回文字与时间戳。'
                   '请用 prompt 明确观察目标或时间范围。仅接受本会话附件 ID，不接受路径或 URL。')
    parameters = {
        'attachment_id': {'type': 'string', 'description': '视频附件 ID'},
        'prompt': {'type': 'string', 'description': '视频分析要求或问题'},
    }
    required_parameters = ('attachment_id', 'prompt')
    additional_properties = False

    def execute(self, attachment_id, prompt, result_consumer=None, __model__=None,
                __conversation_id__=None, __state_store__=None, **kwargs):
        from server.attachments import read_media
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError('请提供视频分析要求')
        cfg = model_config(__model__)
        if not video_enabled(cfg):
            raise ValueError('视频分析需要 Responses、视频输入和 File API')
        item, data = read_media(__state_store__, __conversation_id__, attachment_id, 'video')
        text = analyze_video(cfg, item, data, prompt.strip())
        if result_consumer:
            result_consumer('已分析视频：' + item['name'])
        return {'ok': True, 'attachment_id': attachment_id, 'analysis': text}


READ_VIDEO_TOOL = ReadVideoTool()
