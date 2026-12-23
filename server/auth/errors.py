"""Public, deliberately non-sensitive authentication errors."""

from observability import emit


class AuthError(Exception):
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status

    def as_dict(self) -> dict:
        return {"error": self.message, "code": self.code}


def invalid(message: str = "认证请求格式无效") -> AuthError:
    return AuthError("invalid_request", message, 400)


def unavailable() -> AuthError:
    return AuthError("auth_config_unavailable", "认证配置不可用，请通过服务器文件权限修复", 503)


def denied() -> AuthError:
    # Do not distinguish unknown IDs from invalid signatures or expired challenges.
    return AuthError("invalid_proof", "认证证明无效或已过期，请重新发起", 401)


_PUBLIC_CODES = frozenset({
    'auth_required', 'auth_config_unavailable', 'client_forbidden', 'credential_exists',
    'csrf', 'enrollment_unavailable', 'host_forbidden', 'invalid_proof', 'invalid_request',
    'last_credential', 'limited', 'not_found', 'origin_forbidden', 'reauth_required',
    'revision_conflict', 'session_expired', 'session_revoked', 'state_not_found',
    'webauthn_unavailable',
})


def auth_event(event: str, **fields) -> None:
    # 运行日志与安全审计分离。仅日志后端允许失败，不吞掉认证或审计异常。
    try:
        emit(event, **fields)
    except Exception:
        pass


def log_rejection(exc: AuthError, operation: str) -> None:
    # 只在最终拒绝边界调用；不记录中间证明失败的细分原因。
    code = exc.code if isinstance(exc.code, str) and exc.code in _PUBLIC_CODES else 'unknown'
    auth_event('auth.rejected', level='ERROR' if exc.status >= 500 else 'WARNING',
               operation=operation, status=exc.status, error_code=code)
