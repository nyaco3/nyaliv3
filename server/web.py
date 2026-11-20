"""Web 蓝图：前端页面（与 API 后端蓝图分离）。

本蓝图拥有自己的 templates/ 与 static/ 目录，前端资源全部由它自己提供：
    GET  /            —— Nyaliv3：Agent 对话控制台
    GET  /static/*    —— 前端样式与脚本（css/style.css、js/app.js）

后端（api 蓝图）只负责数据接口，不参与页面渲染。
"""

from flask import Blueprint, render_template

from .settings import DEFAULT_PERSONALIZATION

bp = Blueprint(
    'web',
    __name__,
    template_folder='templates',
    static_folder='static',
    static_url_path='/static',
)


@bp.get('/')
def index():
    """Nyaliv3：Agent 对话控制台。"""
    return render_template('index.html', personalization_defaults=DEFAULT_PERSONALIZATION)
