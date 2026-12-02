from slowapi import Limiter
from slowapi.util import get_remote_address
from starlette.requests import Request

limiter = Limiter(key_func=get_remote_address)

# Routes that may call the paid AI model (on top of the daily AI budget).
AI_ROUTE_RATE_LIMIT = "20/minute"
CHAT_RATE_LIMIT = "10/minute"
# Brute-force / account-spam protection (keyed by client IP).
LOGIN_RATE_LIMIT = "10/minute"
REGISTER_RATE_LIMIT = "5/minute"


def user_or_ip_key(request: Request) -> str:
    """Rate-limit key: the logged-in user when there is one, else the client IP.

    Reads the session from the ASGI scope directly so it never raises when the
    session middleware has not run yet.
    """
    session = request.scope.get("session") or {}
    user_id = session.get("user_id") if isinstance(session, dict) else None
    if user_id:
        return f"user:{user_id}"
    return f"ip:{get_remote_address(request)}"
