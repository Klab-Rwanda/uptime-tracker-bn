from typing import Annotated

from fastapi import Depends

from app.auth.dependencies import AuthenticatedUser, CurrentAuth
from app.auth.errors import APIError


async def get_platform_admin(current: CurrentAuth) -> AuthenticatedUser:
    """Platform admins only: a user with is_superuser, logged in as a person.

    Everyone else, API keys included, gets the same 404 as an unknown address,
    so the admin API can't even be discovered. is_superuser is never set
    through the API: only directly in the database.
    """
    if current.api_key is not None or not current.user.is_superuser:
        raise APIError(404, "not_found", "Not Found")
    return current


PlatformAdmin = Annotated[AuthenticatedUser, Depends(get_platform_admin)]
