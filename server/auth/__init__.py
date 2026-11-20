"""Unified authentication integration.

Importing this package does not open a database or create any credential files.
Only install_auth(app, config) initializes the configured independent state DB.
"""
from .config import AuthConfig
from .errors import AuthError
from .http import install_auth
from .service import AuthService

__all__ = ["AuthConfig", "AuthError", "AuthService", "install_auth"]
