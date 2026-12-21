"""Вход, токены, история и состояние действующей сессии."""

import base64
import asyncio
import hashlib
import os
import time
import threading
from uuid import UUID

import jwt
import pytest
from redis.asyncio import Redis
from sqlalchemy import select

from auth_service.models import LoginHistory


@pytest.mark.parametrize("stage", ["password", "redis"])
@pytest.mark.asyncio
async def test_login_releases_database_connection(
    client,
    app,
    settings,
    monkeypatch,
    stage,
):
    """Ожидание Argon2 и Redis не блокирует единственное подключение БД."""
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from auth_service import login

    payload = {"email": "user@example.com", "password": "valid password 🐍"}
    assert (await client.post("/api/v1/auth/register", json=payload)).status_code == 201
    engine = create_async_engine(
        str(settings.database_url),
        pool_size=1,
        max_overflow=0,
        pool_timeout=0.2,
        hide_parameters=True,
    )
    original_factory = app.state.session_factory
    app.state.session_factory = async_sessionmaker(
        engine,
        expire_on_commit=False,
    )
    started = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    if stage == "password":
        original = login.verify_password

        def pause_password(*args):
            """Задержать настоящую проверку в её потоке."""
            loop.call_soon_threadsafe(started.set)
            assert release.wait(5)
            return original(*args)

        monkeypatch.setattr(login, "verify_password", pause_password)
    else:
        original = login.create_session

        async def pause_redis(*args):
            """Задержать создание настоящей Redis-сессии."""
            started.set()
            await asyncio.to_thread(release.wait, 5)
            return await original(*args)

        monkeypatch.setattr(login, "create_session", pause_redis)
    task = asyncio.create_task(client.post("/api/v1/auth/login", json=payload))
    try:
        await asyncio.wait_for(started.wait(), 5)
        async with app.state.session_factory() as session:
            assert await session.scalar(select(1)) == 1
    finally:
        release.set()
        response = await task
        app.state.session_factory = original_factory
        await engine.dispose()
    assert response.status_code == 200


@pytest.mark.parametrize("stage", ["password", "redis"])
@pytest.mark.parametrize("changed_field", ["password", "version"])
@pytest.mark.asyncio
async def test_login_rechecks_credentials_before_returning_tokens(
    client,
    app,
    monkeypatch,
    stage,
    changed_field,
):
    """Изменение пароля или версии во время входа не выдаёт старую сессию."""
    from sqlalchemy import func
    from auth_service import login
    from auth_service.models import User
    from auth_service.security import hash_password

    payload = {"email": "user@example.com", "password": "valid password 🐍"}
    registration = await client.post("/api/v1/auth/register", json=payload)
    user_id = UUID(registration.json()["id"])
    started = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    if stage == "password":
        original = login.verify_password

        def pause_password(*args):
            """Остановить вход после проверки старого пароля."""
            result = original(*args)
            loop.call_soon_threadsafe(started.set)
            assert release.wait(5)
            return result

        monkeypatch.setattr(login, "verify_password", pause_password)
    else:
        original = login.create_session

        async def pause_redis(*args):
            """Остановить вход после записи Redis, перед выдачей токенов."""
            tokens = await original(*args)
            started.set()
            await asyncio.to_thread(release.wait, 5)
            return tokens

        monkeypatch.setattr(login, "create_session", pause_redis)
    task = asyncio.create_task(client.post("/api/v1/auth/login", json=payload))
    try:
        await asyncio.wait_for(started.wait(), 5)
        async with app.state.session_factory() as session:
            user = await session.get(User, user_id)
            if changed_field == "password":
                user.password_hash = hash_password("new password 🐍🐍")
            else:
                user.auth_version += 1
            await session.commit()
    finally:
        release.set()
        response = await task
    assert response.status_code == 401
    assert not [key async for key in app.state.redis.scan_iter("session:*")]
    async with app.state.session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(LoginHistory)) == 0


@pytest.mark.asyncio
async def test_login_creates_session_and_history(client, app):
    """Токены выдаются с действующей сессией и записью успешного входа."""
    response = await client.post(
        '/api/v1/auth/register',
        json={
            'email': 'user@example.com',
            'password': 'valid password 🐍',
        },
    )
    user_id = response.json()['id']
    response = await client.post(
        '/api/v1/auth/login',
        json={
            'email': '  USER@EXAMPLE.COM  ',
            'password': 'valid password 🐍',
        },
        headers={'User-Agent': 'Auth test', 'X-Forwarded-For': '192.0.2.99'},
    )
    assert response.status_code == 200
    tokens = response.json()
    assert set(tokens) == {
        'access_token',
        'refresh_token',
        'token_type',
        'expires_in',
    }
    assert tokens['token_type'] == 'bearer'
    assert tokens['expires_in'] == 900
    claims = jwt.decode(
        tokens['access_token'],
        os.environ['AUTH_TEST_JWT_SECRET'],
        algorithms=['HS256'],
        issuer='auth',
        audience='cinema',
        options={'require': ['sub', 'sid', 'jti', 'iat', 'exp', 'iss', 'aud']},
    )
    assert claims['sub'] == user_id
    UUID(claims['sid'])
    UUID(claims['jti'])
    assert claims['exp'] - claims['iat'] == 900
    sid, secret = tokens['refresh_token'].split('.')
    assert sid == claims['sid']
    assert len(base64.urlsafe_b64decode(secret + '=')) == 32
    async with Redis.from_url(
        os.environ['AUTH_TEST_REDIS_URL'],
        decode_responses=True,
    ) as redis:
        stored = await redis.hgetall(f'session:{sid}')
        assert set(stored) == {
            'user_id',
            'refresh_hash',
            'auth_version',
            'expires_at',
        }
        assert stored['user_id'] == user_id
        assert stored['auth_version'] == '0'
        assert (
            stored['refresh_hash']
            == hashlib.sha256(tokens['refresh_token'].encode()).hexdigest()
        )
        assert 604795 <= await redis.ttl(f'session:{sid}') <= 604800
        assert 604795 <= int(stored['expires_at']) - int(time.time()) <= 604800
        assert tokens['refresh_token'] not in str(stored)
    async with app.state.session_factory() as session:
        history = await session.scalar(select(LoginHistory))
        assert str(history.user_id) == user_id
        assert history.user_agent == 'Auth test'
        assert str(history.ip_address) == '127.0.0.1'
        assert history.occurred_at is not None


@pytest.mark.parametrize(
    'email,password',
    [
        ('missing@example.com', 'wrong password 🐍'),
        ('user@example.com', 'wrong password 🐍'),
        ('user@example.com', 'x'),
        ('user@example.com', ' valid password 🐍'),
    ],
)
@pytest.mark.asyncio
async def test_invalid_credentials(client, app, email, password):
    """Неизвестный email и неверный пароль дают одинаковый 401 без истории."""
    from sqlalchemy import func

    await client.post(
        '/api/v1/auth/register',
        json={
            'email': 'user@example.com',
            'password': 'valid password 🐍',
        },
    )
    response = await client.post(
        '/api/v1/auth/login',
        json={
            'email': email,
            'password': password,
        },
    )
    assert response.status_code == 401
    assert response.headers['WWW-Authenticate'] == 'Bearer'
    assert response.json() == {
        'error': {
            'code': 'invalid_credentials',
            'message': 'Неверный email или пароль',
            'details': [],
        }
    }
    async with app.state.session_factory() as session:
        count = await session.scalar(select(func.count()).select_from(LoginHistory))
        assert count == 0


@pytest.mark.parametrize(
    'changes',
    [
        {'password': ''},
        {'password': None},
        {'password': 123},
        {'password': 'x' * 129},
        {'email': 'invalid'},
        {'email': None},
        {'unknown': 'secret'},
    ],
)
@pytest.mark.asyncio
async def test_invalid_login_input(client, changes):
    """Отделить ошибки формата 422 от неверных учётных данных 401."""
    payload = {'email': 'user@example.com', 'password': 'valid password 🐍'}
    payload.update(changes)
    response = await client.post('/api/v1/auth/login', json=payload)
    assert response.status_code == 422
    assert response.json()['error']['code'] == 'validation_error'
    assert 'secret' not in response.text


@pytest.mark.asyncio
async def test_each_login_has_distinct_session(client, app):
    """Повторный вход создаёт отдельную сессию и новую запись истории."""
    from sqlalchemy import func

    payload = {'email': 'user@example.com', 'password': 'valid password 🐍'}
    await client.post('/api/v1/auth/register', json=payload)
    first = await client.post('/api/v1/auth/login', json=payload)
    second = await client.post('/api/v1/auth/login', json=payload)
    assert first.status_code == second.status_code == 200
    assert first.json()['refresh_token'] != second.json()['refresh_token']
    assert first.json()['access_token'] != second.json()['access_token']
    async with app.state.session_factory() as session:
        count = await session.scalar(select(func.count()).select_from(LoginHistory))
        assert count == 2


@pytest.mark.asyncio
async def test_authorization_cache_hit_and_miss(client, app):
    """Объединить права, не продлевать TTL чтением, загрузить БД при miss."""
    from auth_service.models import Role, User, UserRole
    from auth_service.permissions import get_authorization

    response = await client.post(
        '/api/v1/auth/register',
        json={
            'email': 'user@example.com',
            'password': 'valid password 🐍',
        },
    )
    user_id = UUID(response.json()['id'])
    async with app.state.session_factory() as session:
        role = Role(name='subscribers', permissions=['films:recent:read'])
        other = Role(
            name='readers',
            permissions=[
                'films:public:read',
                'films:recent:read',
            ],
        )
        session.add_all([role, other])
        await session.flush()
        session.add_all(
            [
                UserRole(user_id=user_id, role_id=role.id),
                UserRole(user_id=user_id, role_id=other.id),
            ]
        )
        user = await session.get(User, user_id)
        user.is_superuser = True
        await session.commit()
        rights = await get_authorization(session, app.state.redis, user_id)
        assert rights.permissions == {'films:public:read', 'films:recent:read'}
        assert rights.is_superuser is True
        assert rights.auth_version == 0
        key = f'authz:{user_id}'
        assert 29000 <= await app.state.redis.pttl(key) <= 30000
        await app.state.redis.pexpire(key, 1500)
        cached = await get_authorization(session, app.state.redis, user_id)
        assert cached == rights
        assert 0 < await app.state.redis.pttl(key) <= 1500
        role.permissions = []
        other.permissions = []
        user.auth_version = 1
        await session.commit()
        cached = await get_authorization(session, app.state.redis, user_id)
        assert cached.permissions == set()
        assert cached.auth_version == 1
        await app.state.redis.delete(key)
        fresh = await get_authorization(session, app.state.redis, user_id)
        assert fresh.permissions == set()
        assert fresh.auth_version == 1


@pytest.mark.asyncio
async def test_login_warms_authorization_cache(client, app):
    """Успешный вход заполняет кэш прав, регистрация его не заполняет."""
    import json

    payload = {'email': 'user@example.com', 'password': 'valid password 🐍'}
    response = await client.post('/api/v1/auth/register', json=payload)
    user_id = response.json()['id']
    assert await app.state.redis.get(f'authz:{user_id}') is None
    response = await client.post('/api/v1/auth/login', json=payload)
    assert response.status_code == 200
    assert response.headers.get('Cache-Control') == 'no-store'
    assert response.headers.get('Pragma') == 'no-cache'
    cached = json.loads(await app.state.redis.get(f'authz:{user_id}'))
    assert cached == {
        'permissions': [],
        'is_superuser': False,
        'auth_version': 0,
        'roles_version': 0,
        'role_versions': {},
    }


def test_login_requires_redis_and_signing_key(monkeypatch):
    """Приложение не запускается без настроек сессий и подписи."""
    from pydantic import ValidationError
    from auth_service.settings import Settings

    monkeypatch.delenv('REDIS_URL', raising=False)
    monkeypatch.delenv('JWT_SECRET', raising=False)
    with pytest.raises(ValidationError):
        Settings(database_url=os.environ['AUTH_TEST_DATABASE_URL'])


@pytest.mark.asyncio
async def test_redis_unavailable_does_not_record_login(app, settings):
    """Отказ Redis закрывает вход и регистрацию до изменения данных."""
    import socket
    from httpx import ASGITransport, AsyncClient
    from pydantic import RedisDsn
    from sqlalchemy import func
    from auth_service.main import create_app

    with socket.socket() as reserved_port:
        reserved_port.bind(('127.0.0.1', 0))
        port = reserved_port.getsockname()[1]
        failed_app = create_app(
            settings.model_copy(
                update={
                    'redis_url': RedisDsn(f'redis://127.0.0.1:{port}/15'),
                }
            )
        )
        async with failed_app.router.lifespan_context(failed_app):
            async with AsyncClient(
                headers={"X-Request-Id": "test-request"},
                transport=ASGITransport(
                    app=failed_app,
                    raise_app_exceptions=False,
                ),
                base_url='http://test',
            ) as failed_client:
                payload = {
                    'email': 'user@example.com',
                    'password': 'valid password 🐍',
                }
                response = await failed_client.post(
                    '/api/v1/auth/register',
                    json=payload,
                )
                assert response.status_code == 503
                response = await failed_client.post(
                    '/api/v1/auth/login',
                    json=payload,
                )
    assert response.status_code == 503
    assert response.json()['error']['code'] == 'dependency_unavailable'
    assert '127.0.0.1' not in response.text
    async with app.state.session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(LoginHistory)) == 0
    assert not [key async for key in app.state.redis.scan_iter('session:*')]


@pytest.mark.parametrize('cleanup_fails', [False, True])
@pytest.mark.asyncio
async def test_history_failure_compensates_session(
    client,
    app,
    monkeypatch,
    cleanup_fails,
):
    """Ошибка PostgreSQL скрывает токены и удаляет сессию по возможности."""
    from redis.exceptions import ConnectionError
    from sqlalchemy import func, text

    payload = {'email': 'user@example.com', 'password': 'valid password 🐍'}
    await client.post('/api/v1/auth/register', json=payload)
    async with app.state.session_factory() as session:
        await session.execute(
            text(
                'ALTER TABLE login_history '
                'ADD CONSTRAINT auth_test_reject_history '
                "CHECK (user_agent <> 'reject-history')"
            )
        )
        await session.commit()
    try:
        if cleanup_fails:

            async def failing_delete(*keys):
                """Имитировать отказ Redis только во время компенсации."""
                raise ConnectionError('Redis lost during compensation')

            monkeypatch.setattr(app.state.redis, 'delete', failing_delete)
        response = await client.post(
            '/api/v1/auth/login',
            json=payload,
            headers={'User-Agent': 'reject-history'},
        )
        assert response.status_code == 500
        assert response.json()['error']['code'] == 'internal_error'
        assert set(response.json()) == {'error'}
        assert 'auth_test_reject_history' not in response.text
        keys = [key async for key in app.state.redis.scan_iter('session:*')]
        assert len(keys) == int(cleanup_fails)
        if keys:
            assert 604795 <= await app.state.redis.ttl(keys[0]) <= 604800
        async with app.state.session_factory() as session:
            assert (
                await session.scalar(select(func.count()).select_from(LoginHistory))
                == 0
            )
    finally:
        async with app.state.session_factory() as session:
            await session.execute(
                text(
                    'ALTER TABLE login_history DROP CONSTRAINT auth_test_reject_history'
                )
            )
            await session.commit()


@pytest.mark.asyncio
async def test_ipv6_login_history(client, app):
    """Сохранить IPv6 адрес реального клиента в поле INET."""
    from httpx import ASGITransport, AsyncClient

    payload = {'email': 'user@example.com', 'password': 'valid password 🐍'}
    await client.post('/api/v1/auth/register', json=payload)
    async with AsyncClient(
        headers={"X-Request-Id": "test-request"},
        transport=ASGITransport(app=app, client=('::1', 123)),
        base_url='http://test',
    ) as ipv6_client:
        response = await ipv6_client.post('/api/v1/auth/login', json=payload)
    assert response.status_code == 200
    async with app.state.session_factory() as session:
        history = await session.scalar(select(LoginHistory))
        assert str(history.ip_address) == '::1'


def test_access_token_limited_by_session(settings):
    """Срок access не выходит за оставшийся срок сессии."""
    from auth_service.security import create_access_token
    from uuid import uuid4

    expires_at = int(time.time()) + 45
    token, expires_in = create_access_token(
        uuid4(),
        uuid4(),
        expires_at,
        settings,
    )
    claims = jwt.decode(
        token,
        settings.jwt_secret.get_secret_value(),
        algorithms=['HS256'],
        issuer='auth',
        audience='cinema',
    )
    assert claims['exp'] == expires_at
    assert 0 < expires_in <= 45


@pytest.mark.parametrize('secret', ['', 'short', 'x' * 31])
def test_signing_key_rejects_short_value(settings, secret):
    """Не разрешать запуск с коротким ключом подписи."""
    from pydantic import ValidationError
    from auth_service.settings import Settings

    with pytest.raises(ValidationError) as error:
        Settings(
            database_url=settings.database_url,
            redis_url=settings.redis_url,
            jwt_secret=secret,
        )
    assert 'input_value' not in str(error.value)


@pytest.mark.parametrize('email', ['user@example.com', 'missing@example.com'])
@pytest.mark.asyncio
async def test_password_verification_outside_event_loop(
    client,
    monkeypatch,
    email,
):
    """Проверять и настоящий, и фиктивный хеш вне event loop."""
    import threading
    from auth_service import login

    await client.post(
        '/api/v1/auth/register',
        json={
            'email': 'user@example.com',
            'password': 'valid password 🐍',
        },
    )
    original = login.verify_password
    thread_ids = []

    def capture_thread(password_hash, password):
        """Сохранить номер потока и выполнить настоящую проверку."""
        thread_ids.append(threading.get_ident())
        return original(password_hash, password)

    monkeypatch.setattr(login, 'verify_password', capture_thread)
    response = await client.post(
        '/api/v1/auth/login',
        json={
            'email': email,
            'password': 'valid password 🐍',
        },
    )
    assert response.status_code == (200 if email == 'user@example.com' else 401)
    assert thread_ids and thread_ids[0] != threading.get_ident()


@pytest.mark.asyncio
async def test_cached_session_requires_current_database_version(
    client,
    app,
    settings,
):
    """При отказе PostgreSQL кэш не разрешает устаревший Bearer."""
    import socket
    from pydantic import PostgresDsn
    from sqlalchemy.ext.asyncio import async_sessionmaker
    from auth_service.storage import create_engine

    payload = {'email': 'user@example.com', 'password': 'valid password 🐍'}
    response = await client.post('/api/v1/auth/register', json=payload)
    assert response.status_code == 201
    response = await client.post('/api/v1/auth/login', json=payload)
    assert response.status_code == 200
    headers = {'Authorization': 'Bearer ' + response.json()['access_token']}
    with socket.socket() as reserved_port:
        reserved_port.bind(('127.0.0.1', 0))
        port = reserved_port.getsockname()[1]
        engine = create_engine(
            settings.model_copy(
                update={
                    'database_url': PostgresDsn(
                        f'postgresql+asyncpg://auth_test@127.0.0.1:{port}'
                        '/auth_test_down'
                    ),
                }
            )
        )
        original = app.state.session_factory
        app.state.session_factory = async_sessionmaker(engine)
        try:
            response = await client.get(
                '/api/v1/access/check',
                headers=headers,
                params={'permission': 'films:public:read'},
            )
            assert response.status_code == 503
            assert response.json()['error']['code'] == 'dependency_unavailable'
            public = await client.get(
                '/api/v1/access/check',
                params={
                    'permission': 'films:public:read',
                },
            )
            assert public.status_code == 200
            assert public.json() == {'allowed': True}
        finally:
            app.state.session_factory = original
            await engine.dispose()
