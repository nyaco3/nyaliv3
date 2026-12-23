"""Default-deny Flask integration, exact public routes and transport defenses."""
from __future__ import annotations

from collections.abc import Mapping
import secrets
from urllib.parse import urlsplit

from flask import Blueprint, g, jsonify, request
from werkzeug.exceptions import BadRequest, RequestEntityTooLarge

from .config import AuthConfig
from .errors import AuthError, invalid, log_rejection
from .service import AuthService
from .state import ABSOLUTE_TTL
from .util import b64, digest, identifier, opaque, strict_json, unb64

SAFE_METHODS = frozenset(("GET", "HEAD", "OPTIONS"))
PUBLIC = {
    "auth.status": frozenset(("GET", "HEAD")),
    "auth.challenge": frozenset(("POST",)),
    "auth.verify": frozenset(("POST",)),
    "auth.enrollments_create": frozenset(("POST",)),
    "auth.enrollments_prove": frozenset(("POST",)),
    "auth.enrollments_assert": frozenset(("POST",)),
    "auth.enrollments_status": frozenset(("POST",)),
    "web.index": frozenset(("GET", "HEAD")),
}
MAX_BODY = 65536
# Inert login-shell assets only. Generated images and arbitrary static data are
# deliberately absent; CSS/JS remains limited to the actual static endpoint.
PUBLIC_SHELL_ASSETS = frozenset({
    'manifest.json', 'img/apple-touch-icon.png',
    'img/btn/new_conv.png', 'img/btn/textarea.png', 'img/btn/btn_send.png',
    'img/star/shaded.png', 'img/deco/cloud_star_dot.png', 'img/deco/cloud_star.png',
})


def body() -> dict:
    if request.mimetype != "application/json":
        raise AuthError("invalid_request", "认证接口仅接受 application/json", 415)
    if request.content_length is not None and request.content_length > MAX_BODY:
        raise AuthError("invalid_request", "认证请求超过大小限制", 413)
    try:
        raw = request.stream.read(MAX_BODY + 1)
        if len(raw) > MAX_BODY:
            raise AuthError("invalid_request", "认证请求超过大小限制", 413)
        value = strict_json(raw)
    except (BadRequest, RequestEntityTooLarge):
        raise invalid() from None
    if not isinstance(value, dict):
        raise invalid()
    return value


def cookie_names(origin: str) -> tuple[str, str]:
    # Prefix enforces host-only/path=/ on HTTPS, including against sibling-domain
    # cookie injection. Loopback HTTP has separately named compatibility cookies.
    prefix = "__Host-" if origin.startswith("https://") else ""
    return prefix + "nyaliv3_session", prefix + "nyaliv3_csrf"


def _public() -> bool:
    if request.method in PUBLIC.get(request.endpoint, ()):
        return True
    # Never exempt an arbitrary /static prefix or business/media endpoint.
    if request.endpoint == "web.static" and request.method in ("GET", "HEAD"):
        filename = (request.view_args or {}).get("filename", "")
        return filename.endswith((".css", ".js")) or filename in PUBLIC_SHELL_ASSETS
    return False


def _boundary(service: AuthService) -> None:
    config = service.config
    host = request.host.lower()
    if len(host) > 512 or host not in {urlsplit(o).netloc for o in config.origins}:
        raise AuthError("host_forbidden", "请求 Host 不在允许列表", 403)
    supplied_origin = request.headers.get("Origin")
    if supplied_origin is not None:
        if supplied_origin not in config.origins or urlsplit(supplied_origin).netloc != host:
            raise AuthError("origin_forbidden", "请求 Origin 不在允许列表", 403)
        origin = supplied_origin
    else:
        origin = next(o for o in config.origins if urlsplit(o).netloc == host)
    fetch_headers = [(key, value) for key, value in request.headers if key.lower().startswith("sec-fetch-")]
    site = request.headers.get("Sec-Fetch-Site")
    if site is not None and site not in ("same-origin", "none"):
        raise AuthError("origin_forbidden", "不允许跨站请求", 403)
    client_header = request.headers.get("X-Nyaliv3-Client")
    if client_header not in (None, "native"):
        raise invalid("未知客户端传输类型")
    native = client_header == "native"
    if native and (supplied_origin is not None or fetch_headers or request.headers.get("Cookie")):
        raise AuthError("origin_forbidden", "原生传输不能附带浏览器来源信息或 Cookie", 403)
    session_cookie, csrf_cookie = cookie_names(origin)
    g.auth_origin = origin
    g.auth_client = "native" if native else "web"
    g.auth_session_cookie = session_cookie
    g.auth_csrf_cookie = csrf_cookie
    g.auth_session = None
    authorization = request.headers.get("Authorization", "")
    if native:
        g.auth_binding = "native"
        g.auth_csrf = None
        if authorization:
            scheme, _, token = authorization.partition(" ")
            if scheme.lower() != "bearer" or not token or len(token) > 128 or " " in token:
                raise AuthError("auth_required", "无效的 Bearer 会话", 401)
            g.auth_token = token
        else:
            g.auth_token = None
    else:
        if authorization:
            raise AuthError("client_forbidden", "Bearer 会话仅用于显式原生传输", 403)
        g.auth_token = request.cookies.get(session_cookie)
        token = request.cookies.get(csrf_cookie)
        try:
            token = b64(unb64(token, minimum=32, maximum=32))
        except AuthError:
            token = None
        g.auth_csrf = token or opaque()
        g.auth_binding = digest(g.auth_csrf)
        if request.method not in SAFE_METHODS:
            if supplied_origin is None:
                raise AuthError("origin_forbidden", "浏览器写请求必须携带允许的 Origin", 403)
            submitted = request.headers.get("X-CSRF-Token", "")
            if not token or len(submitted) > 128 or not submitted.isascii() or not secrets.compare_digest(token, submitted):
                raise AuthError("csrf", "CSRF 校验失败，请刷新页面后重试", 403)


def install_auth(app, config: AuthConfig | Mapping | None = None) -> AuthService:
    if "nyaliv3_auth" in app.extensions:
        raise RuntimeError("认证服务不能重复安装")
    service = AuthService(AuthConfig.normalize(config))
    app.extensions["nyaliv3_auth"] = service
    bp = Blueprint("auth", __name__, url_prefix="/api/auth")

    @app.before_request
    def auth_boundary():
        _boundary(service)
        if not _public() and not service.local:
            g.auth_session = service.current()
        if request.endpoint and request.endpoint.startswith("auth."):
            endpoint = request.endpoint.split(".", 1)[1]
            limits = {"status": 120, "challenge": 30, "verify": 60,
                      "enrollments_create": 10, "enrollments_prove": 30,
                      "enrollments_assert": 30, "enrollments_status": 120, "activity": 120}
            service.state.limit(endpoint, request.remote_addr or "unknown",
                                per_minute=limits.get(endpoint, 60))

    @app.after_request
    def auth_headers(response):
        # Authentication and business representations are never shared-cacheable.
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
        for header in ("Access-Control-Allow-Origin", "Access-Control-Allow-Credentials",
                       "Access-Control-Allow-Headers", "Access-Control-Allow-Methods"):
            response.headers.pop(header, None)
        if (request.endpoint == "auth.status" and getattr(g, "auth_client", None) == "web"
                and getattr(g, "auth_csrf", None)):
            response.set_cookie(g.auth_csrf_cookie, g.auth_csrf, max_age=ABSOLUTE_TTL,
                                httponly=True, secure=g.auth_origin.startswith("https://"),
                                samesite="Strict", path="/")
        return response

    @app.errorhandler(AuthError)
    def auth_error(exc):
        log_rejection(exc, 'http')
        response = jsonify(exc.as_dict())
        response.status_code = exc.status
        if exc.status == 429:
            response.headers["Retry-After"] = "60"
        return response

    @bp.get("/status")
    def status():
        session = None
        if not service.local:
            # Bootstrap must expose the CSRF value even before the first trusted
            # key exists, otherwise a browser cannot generate its initial proof
            # package. No protected endpoint tolerates a missing key file.
            with service.trusted(allow_missing=True) as snapshot:
                if snapshot.credentials and g.auth_token:
                    session = service.current(required=False)
        return jsonify(mode=service.config.mode, authenticated=service.local or session is not None,
                       csrf_token=g.auth_csrf, session_id=session["id"] if session else None,
                       rp_id=service.config.rp_id, origin=g.auth_origin,
                       webauthn_available=service.config.webauthn_available(g.auth_origin))

    @bp.post("/challenge")
    def challenge():
        return jsonify(service.challenge(body()))

    @bp.post("/verify")
    def verify():
        result, token = service.verify(body())
        response = jsonify(result)
        if token is not None and g.auth_client == "web":
            response.set_cookie(g.auth_session_cookie, token, max_age=ABSOLUTE_TTL,
                                httponly=True, secure=g.auth_origin.startswith("https://"),
                                samesite="Strict", path="/")
        return response

    @bp.post("/logout")
    def logout():
        body()
        if not service.local:
            session = service.current()
            service.state.revoke(session["id"], reason="logout")
        response = jsonify(ok=True)
        if g.auth_client == "web":
            response.delete_cookie(g.auth_session_cookie, path="/", httponly=True,
                                   secure=g.auth_origin.startswith("https://"), samesite="Strict")
        return response

    @bp.post("/activity")
    def activity():
        body()
        if not service.local:
            session = service.current()
            service.state.activity(session["id"])
        return jsonify(ok=True)

    @bp.get("/credentials")
    def credentials():
        with service.trusted() as snapshot:
            service.current()
            return jsonify(revision=snapshot.revision, credentials=snapshot.public())

    @bp.post("/credentials")
    def credentials_add():
        return jsonify(service.approve(body()))

    @bp.route("/credentials/<cid>", methods=["PATCH", "DELETE"])
    def credentials_change(cid):
        return jsonify(service.rename_or_remove(cid, body(), remove=request.method == "DELETE"))

    @bp.get("/sessions")
    def sessions():
        with service.trusted() as snapshot:
            current = service.current()
            result = service.state.sessions()
            for row in result:
                credential = snapshot.find(row["credential_id"])
                row["credential_name"] = credential["name"] if credential else "已撤销凭据"
                row["current"] = current is not None and current["id"] == row["id"]
        return jsonify(sessions=result)

    @bp.delete("/sessions/<sid>")
    def session_delete(sid):
        body()
        identifier(sid)
        with service.trusted():
            service.recent()
            service.state.revoke(sid)
        return jsonify(ok=True)

    @bp.post("/enrollments")
    def enrollments_create():
        return jsonify(service.enrollment_create(body()))

    @bp.post("/enrollments/<eid>/prove")
    def enrollments_prove(eid):
        return jsonify(service.enrollment_prove(eid, body()))

    @bp.post("/enrollments/<eid>/assert")
    def enrollments_assert(eid):
        return jsonify(service.enrollment_assert(eid, body()))

    @bp.post("/enrollments/<eid>/status")
    def enrollments_status(eid):
        return jsonify(service.enrollment_status(eid, body()))

    @bp.get("/enrollments/<eid>")
    def enrollment_detail(eid):
        # Protected approval-side lookup never exposes token_hash or proof data.
        row = service.state.enrollment(identifier(eid))
        return jsonify(service.enrollment_view(row))

    app.register_blueprint(bp)
    # Flask short-circuits before_request and reverses after_request order.
    # Put the boundary first and the final response sanitizer last even when
    # installed after existing hooks; later app hooks cannot bypass these.
    app.before_request_funcs[None].remove(auth_boundary)
    app.before_request_funcs[None].insert(0, auth_boundary)
    app.after_request_funcs[None].remove(auth_headers)
    app.after_request_funcs[None].insert(0, auth_headers)
    return service
