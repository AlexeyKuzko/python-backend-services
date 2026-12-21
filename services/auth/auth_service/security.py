"""Пароли Argon2id и выпуск access-токенов HS256."""

import time
from uuid import UUID, uuid4

import jwt
from argon2 import PasswordHasher, Type
from argon2.exceptions import VerifyMismatchError
from pydantic import BaseModel, StrictInt, ValidationError, model_validator

from auth_service.errors import ApiError
from auth_service.settings import Settings


password_hasher = PasswordHasher(
    time_cost=2,
    memory_cost=19456,
    parallelism=1,
    salt_len=16,
    hash_len=32,
    type=Type.ID,
)


def hash_password(password: str) -> str:
    """Вернуть полную PHC-строку Argon2id со случайной солью."""
    return password_hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    """Проверить точный пароль; повреждённый хеш считать внутренним сбоем."""
    try:
        return password_hasher.verify(password_hash, password)
    except VerifyMismatchError:
        return False


def create_access_token(
    user_id: UUID,
    sid: UUID,
    expires_at: int,
    settings: Settings,
) -> tuple[str, int]:
    """Выдать JWT не дольше 15 минут и оставшегося срока сессии."""
    now = int(time.time())
    expires_in = min(900, expires_at - now)
    if expires_in <= 0:
        raise ApiError(401, "session_inactive", "Сессия завершена")
    token = jwt.encode(
        {
            "sub": str(user_id),
            "sid": str(sid),
            "jti": str(uuid4()),
            "iat": now,
            "exp": now + expires_in,
            "iss": settings.jwt_issuer,
            "aud": settings.jwt_audience,
        },
        settings.jwt_secret.get_secret_value(),
        algorithm="HS256",
    )
    return token, expires_in


class AccessClaims(BaseModel):
    """Обязательные поля access-токена после проверки подписи."""

    sub: UUID
    sid: UUID
    jti: UUID
    iat: StrictInt
    exp: StrictInt
    iss: str
    aud: str

    @model_validator(mode="after")
    def check_lifetime(self):
        """Проверить порядок времён и ограничение срока access."""
        if self.iat < 0 or not 0 < self.exp - self.iat <= 900:
            raise ValueError("Некорректный срок access")
        return self


def decode_access_token(token: str, settings: Settings) -> AccessClaims:
    """Проверить HS256, подпись, обязательные claims и срок действия."""
    try:
        payload = jwt.decode(
            token,
            settings.jwt_secret.get_secret_value(),
            algorithms=["HS256"],
            issuer=settings.jwt_issuer,
            audience=settings.jwt_audience,
            options={
                "require": ["sub", "sid", "jti", "iat", "exp", "iss", "aud"],
                "strict_aud": True,
                "verify_exp": False,
                "verify_iat": False,
            },
        )
        claims = AccessClaims.model_validate(payload)
    except (jwt.InvalidTokenError, ValidationError) as exc:
        raise ApiError(401, "token_invalid", "Неверный access-токен") from exc
    now = int(time.time())
    if claims.iat > now:
        raise ApiError(401, "token_invalid", "Неверный access-токен")
    if claims.exp <= now:
        raise ApiError(401, "token_expired", "Access-токен истёк")
    return claims
