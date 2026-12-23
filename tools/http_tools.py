"""HTTP 请求工具（http_request）。

通过 requests 库发送 HTTP 请求，支持 GET / POST / PUT / DELETE / PATCH / HEAD。

**所有请求均需用户确认**（与 shell_exec 一致）：
- Web 端：弹出「允许 / 拒绝」确认卡片（confirm_interactive=True）；
  写操作（POST/PUT/DELETE/PATCH）会在卡片上标记 danger 特别提示。
- CLI 端：阻塞询问用户（y/N）。

body 参数分层（应对非纯文本请求体）：
- `json_body`：dict → 自动 JSON 序列化，Content-Type: application/json
- `form`：dict → application/x-www-form-urlencoded
- `data`：str → 纯文本 body 原样发送（XML / 自定义文本，Content-Type 由 headers 控制）
- `files`：dict[字段名 → 本地文件路径] → multipart/form-data 文件上传
- `body_b64`：str → base64 解码后原样发送（仅当二进制**十分少**时使用；
  大文件请用 `files` 上传本地路径，避免把大段 base64 写进对话历史）

响应处理：
- 传 `save_path`：响应体**完整保存到该文件**，工具只返回路径与大小（目录自动创建）。
- 未传 `save_path`：可读文本且 ≤ 64KB 直接返回正文；超长文本或二进制响应
  自动落盘到 `<cwd>/<数据目录>/temp/` 并返回文件路径（附头部预览）。
"""

from __future__ import annotations

import base64
import json
import os
import time
from typing import Any

import requests

from data_dir import data_dir_name
from observability import emit, network_call

from .base_tool import Tool, noop_consumer

# 支持的请求方法
HTTP_METHODS = ("GET", "POST", "PUT", "DELETE", "PATCH", "HEAD")
# 写操作（可能对远端产生副作用）→ confirm 卡片 danger 标记
WRITE_METHODS = ("POST", "PUT", "DELETE", "PATCH")

# ── 输出限制（结果会写回对话历史，避免撑爆上下文）──
MAX_BODY_CHARS = 65536           # 响应体最大保留字符数
MAX_BODY_KEEP_HEAD = 49152       # 截断时保留头部字符数
MAX_BODY_KEEP_TAIL = 8192        # 截断时保留尾部字符数
MAX_HEADERS_RETURN = 32          # 返回的响应头条数上限
MAX_FILES_SIZE = 10 * 1024 * 1024  # files 单文件大小上限（10MB）

# ── 自动落盘（save_path 主动落盘 / 超长或二进制响应兜底落盘）──
SAVE_PREVIEW_CHARS = 2048        # 落盘后返回的头部预览字符数


def _temp_dir(cwd: str | None = None) -> str:
    """按本次工具执行的会话 cwd 解析自动落盘目录。"""
    root = os.path.abspath(cwd or os.getcwd())
    return os.path.join(root, data_dir_name(), 'temp')


def _truncate_body(text: str) -> str:
    """响应体截断：保留头部与尾部，中间省略。"""
    if len(text) <= MAX_BODY_CHARS:
        return text
    head = text[:MAX_BODY_KEEP_HEAD]
    tail = text[-MAX_BODY_KEEP_TAIL:]
    omitted = len(text) - MAX_BODY_KEEP_HEAD - MAX_BODY_KEEP_TAIL
    return f"{head}\n\n... [响应体共 {len(text)} 字符，中间 {omitted} 字符已省略] ...\n\n{tail}"


def _is_text_response(resp: requests.Response) -> bool:
    """按 Content-Type 判断响应是否为可读文本。"""
    ctype = (resp.headers.get("Content-Type") or "").lower()
    text_markers = (
        "json", "text", "xml", "html", "javascript", "x-www-form-urlencoded",
        "graphql", "yaml", "csv",
    )
    return any(m in ctype for m in text_markers)


def _infer_ext(ctype: str) -> str:
    """按 Content-Type 推断文件扩展名（不含参数部分）；无法识别返回 .bin。"""
    ctype = (ctype or "").split(";")[0].strip().lower()
    mapping = {
        "application/json": ".json",
        "text/json": ".json",
        "application/xml": ".xml",
        "text/xml": ".xml",
        "text/html": ".html",
        "text/plain": ".txt",
        "text/csv": ".csv",
        "application/javascript": ".js",
        "text/javascript": ".js",
        "application/x-yaml": ".yaml",
        "text/yaml": ".yaml",
    }
    return mapping.get(ctype, ".bin")


def _write_response_to_file(path: str, resp: requests.Response, is_text: bool) -> tuple[int, str]:
    """把响应体写入文件；目录不存在自动创建。

    文本响应保存解码文本（UTF-8），二进制响应保存原始字节。
    返回 (文件大小字节数, 描述文本)，写失败抛 OSError（由调用方兜底）。
    """
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    if is_text:
        data = resp.text
        with open(path, "w", encoding="utf-8") as f:
            f.write(data)
        return len(data.encode("utf-8")), f"{len(data)} 字符"
    data = resp.content
    with open(path, "wb") as f:
        f.write(data)
    return len(data), f"{len(data)} 字节"


def _auto_filename(method: str, resp: requests.Response) -> str:
    """生成自动落盘文件名：http_{method}_{status}_{时间戳}{ext}。"""
    ctype = resp.headers.get("Content-Type", "")
    ts = time.strftime("%Y%m%d_%H%M%S")
    return f"http_{method.lower()}_{resp.status_code}_{ts}{_infer_ext(ctype)}"


def _hexdump(data: bytes, max_bytes: int = 128, bytes_per_line: int = 16) -> str:
    """二进制 hexdump（hexdump -C 风格）；超出 max_bytes 截断并提示。"""
    total = len(data)
    truncated = total > max_bytes
    if truncated:
        data = data[:max_bytes]
    lines = []
    for offset in range(0, len(data), bytes_per_line):
        chunk = data[offset:offset + bytes_per_line]
        hex_part = " ".join(f"{b:02x}" for b in chunk)
        hex_part = hex_part.ljust(bytes_per_line * 3 - 1)
        ascii_part = "".join(chr(b) if 32 <= b < 127 else "." for b in chunk)
        lines.append(f"{offset:08x}  {hex_part}  |{ascii_part}|")
    text = "\n".join(lines)
    if truncated:
        text += f"\n... (共 {total} 字节，仅显示前 {max_bytes} 字节)"
    return text


def _format_body_display(t_args: dict[str, Any]) -> str | None:
    """把请求体参数格式化为确认卡片展示文本；无 body 返回 None。

    - json_body：JSON 格式化（缩进 2，保留中文）
    - form：键值对逐行（`key = value`）
    - data：纯文本原样
    - body_b64：解码后 hexdump（短二进制）
    - files：multipart 文件列表（可附带 form 字段）
    """
    files = t_args.get("files")
    form = t_args.get("form")
    body_b64 = t_args.get("body_b64")
    json_body = t_args.get("json_body")
    data = t_args.get("data")

    if files:
        lines = []
        for field, path in (files or {}).items():
            if isinstance(path, str) and os.path.isfile(path):
                try:
                    size = os.path.getsize(path)
                    lines.append(f"{field} → {path} ({size} bytes)")
                except OSError:
                    lines.append(f"{field} → {path}")
            else:
                lines.append(f"{field} → {path}")
        if form:
            lines.append("")
            lines.append("# 表单字段")
            lines.extend(f"{k} = {v}" for k, v in form.items())
        return "\n".join(lines)

    if body_b64 is not None:
        try:
            raw = base64.b64decode(body_b64, validate=True)
        except Exception:
            return f"（body_b64 解码失败：{str(body_b64)[:64]}…）"
        return _hexdump(raw)

    if json_body is not None:
        if isinstance(json_body, (dict, list)):
            try:
                return json.dumps(json_body, ensure_ascii=False, indent=2)
            except (TypeError, ValueError):
                pass
        return str(json_body)

    if form is not None:
        if isinstance(form, dict):
            return "\n".join(f"{k} = {v}" for k, v in form.items())
        return str(form)

    if data is not None:
        return data

    return None


class HttpRequestTool(Tool):
    """发送 HTTP 请求（**所有请求均需用户确认**）。

    Web 环境（web_interactive=True + confirm_interactive=True）：不直接执行
    execute()，引擎产出 `confirm` 流段，前端渲染「允许 / 拒绝」确认卡片；
    写操作（POST/PUT/DELETE/PATCH）经 confirm_payload 标记 danger 特别提示，
    用户点击「允许」后由 resume_execute 真正发送。

    CLI 环境：execute() 阻塞询问用户（y/N），确认后才发送。
    """

    web_interactive: bool = True
    confirm_interactive: bool = True

    # 自带体积控制（响应体上限 MAX_BODY_CHARS，超长 / 二进制自动落盘），
    # 通用落盘阈值放到其上限之外，避免 ≤64KB 的正文被二次落盘。
    spill_threshold = 100_000

    _display_name = '发送HTTP请求'

    @property
    def name(self) -> str:
        return "http_request"

    @property
    def description(self) -> str:
        return (
            "发送一个 HTTP 请求并返回状态码、响应头与响应体。"
            "（写操作 POST/PUT/DELETE/PATCH 会特别提示风险），CLI 端阻塞询问。"
            "支持 GET / POST / PUT / DELETE / PATCH / HEAD。\n"
            "请求体参数按需选择（互斥，同时传多个会报错）：\n"
            "- `json_body`（dict）：JSON 请求体，自动带 Content-Type: application/json\n"
            "- `form`（dict）：表单请求体（application/x-www-form-urlencoded）\n"
            "- `data`（str）：纯文本请求体（XML / 自定义文本，Content-Type 由 headers 指定）\n"
            "- `files`（dict：字段名 → 本地文件路径）：multipart/form-data 文件上传\n"
            "- `body_b64`（str）：原始二进制 body 的 base64 编码，**仅当二进制十分少时使用**；"
            "大文件请用 `files` 上传本地路径，避免把大段 base64 写进对话历史\n"
            "可指定 params（URL 查询参数）、headers、timeout（默认 30s）、"
            "verify_ssl（默认 True，自签名/内网证书可设 False，谨慎）。\n"
            "响应处理：\n"
            "- 可传 `save_path`（本地文件路径）让响应体**完整保存到文件**而非返回正文；"
            "目录不存在会自动创建，适合保存大文件/二进制/需要落盘的响应。\n"
            "- 未传 `save_path` 时：可读文本且 ≤ 64KB 直接返回正文；"
            "**超长文本或二进制响应会自动落盘**到当前 cwd 的数据目录（默认 `.nyaliv3`）的 `temp/` 并返回文件路径（附头部预览）。\n"
            "请务必把 `question` 参数写成确认卡片上的问题文本，"
            "说明请求目标（URL/方法/用途）与影响，供用户判断是否放行。"
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "url": {
                "type": "string",
                "description": "请求 URL（必填）",
            },
            "method": {
                "type": "string",
                "enum": list(HTTP_METHODS),
                "description": "请求方法，默认 GET",
            },
            "params": {
                "type": "object",
                "description": "URL 查询参数（dict，如 {\"page\": 1, \"q\": \"foo\"}）",
            },
            "headers": {
                "type": "object",
                "description": "请求头（dict，如 {\"Authorization\": \"Bearer xxx\", \"Content-Type\": \"application/xml\"}）",
            },
            "json_body": {
                "type": "object",
                "description": "JSON 请求体（dict，自动带 Content-Type: application/json）",
            },
            "form": {
                "type": "object",
                "description": "表单请求体（dict，application/x-www-form-urlencoded）",
            },
            "data": {
                "type": "string",
                "description": "纯文本请求体（XML / 自定义文本，原样发送，Content-Type 由 headers 控制）",
            },
            "files": {
                "type": "object",
                "description": "文件上传（dict：字段名 → 本地文件绝对路径），multipart/form-data，单文件 ≤ 10MB",
            },
            "body_b64": {
                "type": "string",
                "description": "原始二进制 body 的 base64 编码（仅当二进制十分少时使用；大文件请用 files 上传本地路径）",
            },
            "timeout": {
                "type": "number",
                "description": "超时秒数，默认 30",
            },
            "verify_ssl": {
                "type": "boolean",
                "description": "是否校验 SSL 证书，默认 True；自签名/内网证书可设 False（谨慎）",
            },
            "save_path": {
                "type": "string",
                "description": "（可选）将响应体完整保存到该文件路径而非返回正文；目录不存在会自动创建。留空则按默认规则返回正文（可读文本 ≤ 64KB），超长文本或二进制响应自动落盘到数据目录（默认 .nyaliv3）的 temp/ 并返回文件路径。",
            },
            "question": {
                "type": "string",
                "description": "确认卡片上的问题文本（说明请求目标与影响，供用户判断是否允许）",
            },
        }

    # ── 请求构造 ───────────────────────────────────────
    def _build_request_kwargs(
        self,
        json_body: Any = None,
        form: dict | None = None,
        data: str | None = None,
        files: dict | None = None,
        body_b64: str | None = None,
    ) -> dict[str, Any]:
        """按优先级解析 body 参数，返回 requests.request 的 kwargs。

        body 互斥：body_b64 / json_body / form / data 同时传多个 → 抛 ValueError。
        files 可与 form 混用（multipart 混合字段）。
        """
        body_kinds = []
        if body_b64 is not None:
            body_kinds.append("body_b64")
        if json_body is not None:
            body_kinds.append("json_body")
        if form is not None:
            body_kinds.append("form")
        if data is not None:
            body_kinds.append("data")
        if len(body_kinds) > 1:
            raise ValueError(f"body 参数互斥，只能传一个：{', '.join(body_kinds)}")

        kwargs: dict[str, Any] = {}

        if body_b64 is not None:
            try:
                kwargs["data"] = base64.b64decode(body_b64, validate=True)
            except Exception as exc:
                raise ValueError(f"body_b64 不是合法的 base64：{exc}") from exc
        elif json_body is not None:
            kwargs["json"] = json_body
        elif form is not None:
            kwargs["data"] = form
        elif data is not None:
            kwargs["data"] = data

        if files:
            file_fields: dict[str, tuple[str, bytes, str | None]] = {}
            for field, path in files.items():
                if not isinstance(path, str):
                    raise ValueError(f"files 的值必须是本地文件路径（字段 {field}）")
                if not os.path.isfile(path):
                    raise ValueError(f"文件不存在：{path}")
                size = os.path.getsize(path)
                if size > MAX_FILES_SIZE:
                    raise ValueError(f"文件过大（{size} 字节 > {MAX_FILES_SIZE} 字节）：{path}")
                with open(path, "rb") as f:
                    content = f.read()
                file_fields[field] = (os.path.basename(path), content, None)
            kwargs["files"] = file_fields

        return kwargs

    # ── 真正发送请求（用户确认后调用）────────────────
    def _do_request(
        self,
        method: str,
        url: str,
        params: dict | None,
        headers: dict | None,
        json_body: Any,
        form: dict | None,
        data: str | None,
        files: dict | None,
        body_b64: str | None,
        timeout: int,
        verify_ssl: bool,
        result_consumer,
        save_path: str | None = None,
        cwd: str | None = None,
    ) -> dict:
        try:
            req_kwargs = self._build_request_kwargs(
                json_body=json_body, form=form, data=data,
                files=files, body_b64=body_b64,
            )
            resp = network_call(
                'tool.http', requests.request, method, url,
                params=params,
                headers=headers,
                timeout=timeout,
                verify=verify_ssl,
                **req_kwargs,
            )
        except ValueError as exc:
            # 参数不合法（body 互斥 / base64 错误 / 文件不存在等）
            result_consumer(f"❌ 请求参数错误：{exc}", False)
            return {"ok": False, "msg": str(exc)}
        except requests.Timeout:
            result_consumer(f"⏱ 请求超时（{timeout}s）：{method} {url}", False)
            return {"ok": False, "msg": f"请求超时（{timeout}s）", "url": url}
        except requests.RequestException as exc:
            result_consumer(f"❌ 请求失败：{exc}", False)
            return {"ok": False, "msg": f"请求失败：{exc}", "url": url}

        # ── 响应处理 ──
        try:
            resp.encoding = resp.apparent_encoding or resp.encoding
        except Exception:
            pass  # 编码探测失败时使用 requests 默认

        is_text = _is_text_response(resp)
        saved_to: str | None = None
        try:
            if method == "HEAD" or resp.status_code == 204:
                body = ""
            elif save_path:
                # ① LLM 主动要求：响应体完整保存到指定路径
                _, desc = _write_response_to_file(save_path, resp, is_text)
                saved_to = save_path
                body = f"<响应体已保存至文件：{save_path}（{desc}）>"
            elif is_text and len(resp.text) <= MAX_BODY_CHARS:
                # ② 可读文本且未超长：按原逻辑直接返回正文
                body = resp.text
            else:
                # ③ 超长文本或二进制响应：自动落盘到数据目录的 temp，返回路径
                fname = _auto_filename(method, resp)
                path = os.path.join(_temp_dir(cwd), fname)
                _, desc = _write_response_to_file(path, resp, is_text)
                saved_to = path
                if is_text:
                    preview = resp.text[:SAVE_PREVIEW_CHARS]
                    body = (
                        f"<响应体已保存至文件：{path}（{desc}）>\n\n"
                        f"--- 头部预览（前 {SAVE_PREVIEW_CHARS} 字符）---\n{preview}"
                    )
                else:
                    ctype = resp.headers.get("Content-Type", "")
                    body = f"<二进制响应已保存至文件：{path}（{desc}，Content-Type: {ctype}）>"
        except OSError as exc:
            emit('tool.http.save_failed', level='WARNING', exc=exc,
                 kind='explicit' if save_path else 'automatic')
            result_consumer(f"❌ 响应保存失败：{exc}", False)
            return {"ok": False, "msg": f"响应保存失败：{exc}", "url": url}

        body_truncated = _truncate_body(body)
        ret_headers = dict(list(resp.headers.items())[:MAX_HEADERS_RETURN])

        ok = 200 <= resp.status_code < 400
        emoji = "✔" if ok else "⚠️"
        result_consumer(
            f"{emoji} {method} {url} → {resp.status_code} {resp.reason} "
            f"（响应体 {len(body)} 字符）"
        )
        result: dict[str, Any] = {
            "ok": ok,
            "msg": f"{method} {url} → {resp.status_code} {resp.reason}",
            "status_code": resp.status_code,
            "reason": resp.reason,
            "headers": ret_headers,
            "body": body_truncated,
            "body_chars": len(body),
        }
        if saved_to:
            result["saved_to"] = saved_to
        return result

    # ── confirm 段附加信息：method / url / body 展示 ──
    def confirm_payload(self, t_args: dict[str, Any]) -> dict[str, Any]:
        """供引擎合并进 confirm 流段：卡片左上角 method + 请求地址 + 请求体。

        统一为普通卡片（不携带 danger——前端不再渲染高危横幅）：
        - `method`：请求方法，前端渲染为左上角徽章
        - `url`：请求地址，前端以代码框展示
        - `body`：请求体展示文本（json 格式化 / form 键值 / data 原文 /
          b64 hexdump / files 列表），无 body 时不携带该键
        """
        payload: dict[str, Any] = {}
        method = (t_args.get("method") or "GET").upper()
        payload["method"] = method
        url = (t_args.get("url") or "").strip()
        if url:
            payload["url"] = url
        save_path = (t_args.get("save_path") or "").strip()
        if save_path:
            payload["save_path"] = save_path
        body = _format_body_display(t_args)
        if body:
            payload["body"] = body
        return payload

    # ── CLI 直调：阻塞询问用户 ───────────────────────
    def execute(
        self,
        url: str,
        method: str = "GET",
        params: dict | None = None,
        headers: dict | None = None,
        json_body: Any = None,
        form: dict | None = None,
        data: str | None = None,
        files: dict | None = None,
        body_b64: str | None = None,
        timeout: int = 30,
        verify_ssl: bool = True,
        save_path: str | None = None,
        result_consumer=None,
        __cwd__: str | None = None,
        **kwargs,
    ) -> dict:
        result_consumer = result_consumer or noop_consumer
        if not url or not url.strip():
            result_consumer("URL 为空", False)
            return {"ok": False, "msg": "URL 不能为空"}
        method = (method or "GET").upper()
        if method not in HTTP_METHODS:
            result_consumer(f"不支持的请求方法：{method}", False)
            return {"ok": False, "msg": f"不支持的请求方法：{method}"}

        warn = "（[高危] 写操作）" if method in WRITE_METHODS else ""
        print(f"\n[!] HTTP 请求确认{warn}：{method} {url}")
        answer = self.input()  # 终端阻塞询问
        if answer.strip().lower() not in ("y", "yes", "允许", "执行", "是"):
            result_consumer("🚫 用户拒绝发送请求", False)
            return {"ok": False, "msg": "用户拒绝发送该请求", "url": url}

        return self._do_request(
            method, url, params, headers, json_body, form, data, files,
            body_b64, timeout, verify_ssl, result_consumer, save_path,
            cwd=__cwd__,
        )

    # ── Web 挂起恢复：answer 为「允许」才发送 ─────────
    def resume_execute(
        self,
        answer: str,
        url: str,
        method: str = "GET",
        params: dict | None = None,
        headers: dict | None = None,
        json_body: Any = None,
        form: dict | None = None,
        data: str | None = None,
        files: dict | None = None,
        body_b64: str | None = None,
        timeout: int = 30,
        verify_ssl: bool = True,
        save_path: str | None = None,
        result_consumer=None,
        __cwd__: str | None = None,
        **kwargs,
    ) -> dict:
        """处理用户在确认卡片上的选择（约定 answer ∈ {'允许', '拒绝'}）。

        只有用户明确点击「允许」才放行；点击「拒绝」或收到无法识别的
        文本一律视为拒绝，避免误发送。
        """
        result_consumer = result_consumer or noop_consumer
        ans = (answer or "").strip()
        if ans == "允许":
            return self._do_request(
                method, url, params, headers, json_body, form, data, files,
                body_b64, timeout, verify_ssl, result_consumer, save_path,
                cwd=__cwd__,
            )
        result_consumer("🚫 用户拒绝发送请求", False)
        return {"ok": False, "msg": "用户拒绝了该请求，未发送", "url": url}
