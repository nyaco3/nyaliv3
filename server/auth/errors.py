"""Public, deliberately non-sensitive authentication errors."""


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
