"""Expose the effective role to clients in either deployment mode."""

from starlette.responses import JSONResponse


def access_info(role: str, mode: str):
    """Report effective gateway permissions independently of upstream tool policy."""
    return JSONResponse({"mode": mode, "role": role, "canManage": role == "admin",
                         "canEditProfile": mode == "local"}, headers={"Cache-Control": "no-store"})
