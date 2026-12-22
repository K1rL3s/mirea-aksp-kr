from datetime import UTC, datetime, timedelta
from uuid import UUID

import jwt
from fastapi.security.utils import get_authorization_scheme_param

from .access import Account, ApiError, Role

MINIMUM_KEY_BYTES = 32
TOKEN_LIFETIME = 1800
ISSUER = "auth-gw"
AUDIENCE = "carsharing-api"


class Tokens:
    def __init__(self, secret: str) -> None:
        if len(secret.encode()) < MINIMUM_KEY_BYTES:
            raise ValueError("AUTH_JWT_SECRET must contain at least 32 bytes")
        self.secret = secret

    def issue(self, account: Account) -> str:
        return jwt.encode(
            {
                "sub": str(account.user_id),
                "role": account.role,
                "iss": ISSUER,
                "aud": AUDIENCE,
                "exp": datetime.now(UTC) + timedelta(seconds=TOKEN_LIFETIME),
            },
            self.secret,
            algorithm="HS256",
        )

    def identify(self, authorization: str | None, *roles: Role) -> tuple[UUID, Role]:
        scheme, token = get_authorization_scheme_param(authorization)
        if scheme.lower() != "bearer" or not token:
            raise ApiError("unauthorized")
        try:
            claims = jwt.decode(
                token,
                self.secret,
                algorithms=["HS256"],
                issuer=ISSUER,
                audience=AUDIENCE,
                options={
                    "require": ["exp", "iss", "aud", "sub", "role"],
                    "strict_aud": True,
                },
            )
            user_id = UUID(claims["sub"])
            role = Role(claims["role"])
        except (jwt.InvalidTokenError, ValueError) as error:
            raise ApiError("unauthorized") from error
        if role not in roles:
            raise ApiError("forbidden")
        return user_id, role
