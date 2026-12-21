"""Ротация refresh и отзыв текущей сессии через HTTP и реальные БД."""

import asyncio
import hashlib
import time
from uuid import uuid4

import jwt
import pytest
import pytest_asyncio
from sqlalchemy import func, select

from auth_service.models import LoginHistory, User


@pytest_asyncio.fixture
async def tokens(client):
    """Создать пользователя и одну действующую сессию."""
    payload = {'email': 'user@example.com', 'password': 'valid password 🐍'}
    response = await client.post('/api/v1/auth/register', json=payload)
    assert response.status_code == 201
    response = await client.post('/api/v1/auth/login', json=payload)
    assert response.status_code == 200
    return response.json()


@pytest.mark.asyncio
async def test_refresh_rotates_secret_without_extending_session(
    client,
    app,
    tokens,
):
    """Новый refresh заменяет старый без продления сессии и записи истории."""
    sid = tokens['refresh_token'].split('.')[0]
    original = await app.state.redis.hgetall(f'session:{sid}')
    original_ttl = await app.state.redis.pttl(f'session:{sid}')
    response = await client.post(
        '/api/v1/auth/refresh',
        json={
            'refresh_token': tokens['refresh_token'],
        },
    )
    assert response.status_code == 200
    assert response.headers.get('Cache-Control') == 'no-store'
    assert response.headers.get('Pragma') == 'no-cache'
    rotated = response.json()
    assert rotated['token_type'] == 'bearer'
    assert rotated['expires_in'] == 900
    assert rotated['refresh_token'].split('.')[0] == sid
    assert rotated['refresh_token'] != tokens['refresh_token']
    assert rotated['access_token'] != tokens['access_token']
    stored = await app.state.redis.hgetall(f'session:{sid}')
    assert stored['expires_at'] == original['expires_at']
    assert (
        stored['refresh_hash']
        == hashlib.sha256(rotated['refresh_token'].encode()).hexdigest()
    )
    assert 0 < await app.state.redis.pttl(f'session:{sid}') <= original_ttl
    repeated = await client.post(
        '/api/v1/auth/refresh',
        json={
            'refresh_token': tokens['refresh_token'],
        },
    )
    assert repeated.status_code == 401
    assert repeated.json()['error']['code'] == 'refresh_invalid'
    assert repeated.headers['WWW-Authenticate'] == 'Bearer'
    async with app.state.session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(LoginHistory)) == 1
    logout = await client.post(
        '/api/v1/auth/logout',
        headers={
            'Authorization': 'Bearer ' + tokens['access_token'],
        },
    )
    assert logout.status_code == 204
    revoked = await client.post(
        '/api/v1/auth/refresh',
        json={
            'refresh_token': rotated['refresh_token'],
        },
    )
    assert revoked.status_code == 401


@pytest.mark.asyncio
async def test_concurrent_refresh_has_one_winner(
    client,
    app,
    tokens,
    monkeypatch,
):
    """Один refresh нельзя обменять дважды при конкурентных запросах."""
    from redis.asyncio.client import Pipeline

    barrier = asyncio.Barrier(2)
    original = Pipeline.execute

    async def concurrent_exec(pipeline, *args, **kwargs):
        """Допустить оба запроса к EXEC после чтения старого хеша."""
        await asyncio.wait_for(barrier.wait(), timeout=5)
        return await original(pipeline, *args, **kwargs)

    monkeypatch.setattr(Pipeline, 'execute', concurrent_exec)
    responses = await asyncio.gather(
        *[
            client.post(
                '/api/v1/auth/refresh',
                json={
                    'refresh_token': tokens['refresh_token'],
                },
            )
            for _ in range(2)
        ]
    )
    assert sorted(response.status_code for response in responses) == [200, 401]
    winner = next(
        response.json() for response in responses if response.status_code == 200
    )
    sid = winner['refresh_token'].split('.')[0]
    assert await app.state.redis.hget(f'session:{sid}', 'refresh_hash') == (
        hashlib.sha256(winner['refresh_token'].encode()).hexdigest()
    )


@pytest.mark.asyncio
async def test_logout_revokes_only_current_session(client, app, tokens):
    """Выход отзывает оба токена текущей сессии, сохраняя другую сессию."""
    second = await client.post(
        '/api/v1/auth/login',
        json={
            'email': 'user@example.com',
            'password': 'valid password 🐍',
        },
    )
    other = second.json()
    response = await client.post(
        '/api/v1/auth/logout',
        headers={
            'Authorization': 'Bearer ' + tokens['access_token'],
        },
    )
    assert response.status_code == 204
    assert response.content == b''
    sid = tokens['refresh_token'].split('.')[0]
    assert not await app.state.redis.exists(f'session:{sid}')
    response = await client.post(
        '/api/v1/auth/logout',
        headers={
            'Authorization': 'Bearer ' + tokens['access_token'],
        },
    )
    assert response.status_code == 401
    assert response.json()['error']['code'] == 'session_inactive'
    response = await client.post(
        '/api/v1/auth/refresh',
        json={
            'refresh_token': tokens['refresh_token'],
        },
    )
    assert response.status_code == 401
    response = await client.post(
        '/api/v1/auth/refresh',
        json={
            'refresh_token': other['refresh_token'],
        },
    )
    assert response.status_code == 200


@pytest.mark.parametrize(
    'payload',
    [
        {},
        {'refresh_token': None},
        {'refresh_token': 123},
        {'refresh_token': ''},
        {'refresh_token': 'invalid', 'extra': True},
    ],
)
@pytest.mark.asyncio
async def test_refresh_validation(client, payload):
    """Некорректный тип и неизвестные поля дают общий формат 422."""
    response = await client.post('/api/v1/auth/refresh', json=payload)
    assert response.status_code == 422
    assert response.json()['error']['code'] == 'validation_error'


@pytest.mark.parametrize(
    'refresh',
    [
        'malformed-refresh-input',
        'no-uuid.secret',
        str(uuid4()) + '.' + 'x' * 43,
        str(uuid4()) + '.short',
    ],
)
@pytest.mark.asyncio
async def test_invalid_refresh(client, refresh):
    """Неверный или неизвестный refresh возвращает безопасный 401."""
    response = await client.post(
        '/api/v1/auth/refresh',
        json={
            'refresh_token': refresh,
        },
    )
    assert response.status_code == 401
    assert response.json()['error']['code'] == 'refresh_invalid'
    assert refresh not in response.text


@pytest.mark.asyncio
async def test_refresh_checks_postgresql_version(client, app, tokens):
    """Refresh сверяет PostgreSQL, даже если кэш версии ещё не обновлён."""
    async with app.state.session_factory() as session:
        user = await session.scalar(select(User))
        user.auth_version += 1
        await session.commit()
    response = await client.post(
        '/api/v1/auth/refresh',
        json={
            'refresh_token': tokens['refresh_token'],
        },
    )
    assert response.status_code == 401
    assert response.json()['error']['code'] == 'refresh_invalid'


@pytest.mark.asyncio
async def test_short_remaining_session_bounds_access(client, app, tokens):
    """Ротация не продлевает сессию и ограничивает access остатком срока."""
    sid = tokens['refresh_token'].split('.')[0]
    expires_at = int(time.time()) + 45
    await app.state.redis.hset(f'session:{sid}', 'expires_at', expires_at)
    await app.state.redis.expireat(f'session:{sid}', expires_at)
    response = await client.post(
        '/api/v1/auth/refresh',
        json={
            'refresh_token': tokens['refresh_token'],
        },
    )
    assert response.status_code == 200
    assert 0 < response.json()['expires_in'] <= 45
    claims = jwt.decode(
        response.json()['access_token'], options={'verify_signature': False}
    )
    assert claims['exp'] == expires_at
    assert 0 < await app.state.redis.ttl(f'session:{sid}') <= 45


@pytest.mark.parametrize(
    'authorization,code',
    [
        (None, 'authentication_required'),
        ('Bearer broken', 'token_invalid'),
        ('Basic user', 'token_invalid'),
    ],
)
@pytest.mark.asyncio
async def test_logout_requires_valid_bearer(client, authorization, code):
    """Отсутствующий Bearer и неверный токен дают различимые ошибки 401."""
    headers = {'Authorization': authorization} if authorization else {}
    response = await client.post('/api/v1/auth/logout', headers=headers)
    assert response.status_code == 401
    assert response.json()['error']['code'] == code
    assert response.headers['WWW-Authenticate'] == 'Bearer'


@pytest.mark.parametrize(
    'claim',
    [
        'sub',
        'sid',
        'jti',
        'iat',
        'exp',
        'iss',
        'aud',
    ],
)
@pytest.mark.asyncio
async def test_access_requires_all_claims(client, tokens, settings, claim):
    """Подписанный JWT без обязательного поля не проходит аутентификацию."""
    payload = jwt.decode(tokens['access_token'], options={'verify_signature': False})
    del payload[claim]
    token = jwt.encode(
        payload, settings.jwt_secret.get_secret_value(), algorithm='HS256'
    )
    response = await client.post(
        '/api/v1/auth/logout',
        headers={
            'Authorization': 'Bearer ' + token,
        },
    )
    assert response.status_code == 401
    assert response.json()['error']['code'] == 'token_invalid'


@pytest.mark.parametrize(
    'change',
    [
        {'sub': 'not-uuid'},
        {'sid': 'not-uuid'},
        {'jti': 'not-uuid'},
        {'iat': True},
        {'exp': str(int(time.time()) + 900)},
        {'exp': True},
        {'exp': '1'},
        {'iss': 'wrong-issuer'},
        {'aud': 'wrong-audience'},
        {'iat': int(time.time()) + 100},
    ],
)
@pytest.mark.asyncio
async def test_access_rejects_invalid_claims(client, tokens, settings, change):
    """Проверить типы и значения claims даже при верной подписи."""
    payload = jwt.decode(tokens['access_token'], options={'verify_signature': False})
    payload.update(change)
    token = jwt.encode(
        payload, settings.jwt_secret.get_secret_value(), algorithm='HS256'
    )
    response = await client.post(
        '/api/v1/auth/logout',
        headers={
            'Authorization': 'Bearer ' + token,
        },
    )
    assert response.status_code == 401
    assert response.json()['error']['code'] == 'token_invalid'


@pytest.mark.parametrize(
    'algorithm,key',
    [
        ('HS384', None),
        ('HS256', 'different-test-signing-key-32-bytes-long'),
        ('none', None),
    ],
)
@pytest.mark.asyncio
async def test_access_rejects_wrong_signature_or_algorithm(
    client,
    tokens,
    settings,
    algorithm,
    key,
):
    """Не доверять алгоритму из заголовка и подписи другим ключом."""
    payload = jwt.decode(tokens['access_token'], options={'verify_signature': False})
    if algorithm == 'HS384':
        key = settings.jwt_secret.get_secret_value()
    token = jwt.encode(payload, key, algorithm=algorithm)
    response = await client.post(
        '/api/v1/auth/logout',
        headers={
            'Authorization': 'Bearer ' + token,
        },
    )
    assert response.status_code == 401
    assert response.json()['error']['code'] == 'token_invalid'


@pytest.mark.asyncio
async def test_expired_access_has_distinct_code(client, tokens, settings):
    """Истёкший JWT с верной подписью отличается от неверного токена."""
    payload = jwt.decode(tokens['access_token'], options={'verify_signature': False})
    payload.update(iat=int(time.time()) - 901, exp=int(time.time()) - 1)
    token = jwt.encode(
        payload, settings.jwt_secret.get_secret_value(), algorithm='HS256'
    )
    response = await client.post(
        '/api/v1/auth/logout',
        headers={
            'Authorization': 'Bearer ' + token,
        },
    )
    assert response.status_code == 401
    assert response.json()['error']['code'] == 'token_expired'


@pytest.mark.asyncio
async def test_access_cannot_use_other_users_session(
    client,
    tokens,
    settings,
):
    """Подписанный JWT с чужим sub не даёт управление сессией."""
    payload = jwt.decode(tokens['access_token'], options={'verify_signature': False})
    payload['sub'] = str(uuid4())
    token = jwt.encode(
        payload, settings.jwt_secret.get_secret_value(), algorithm='HS256'
    )
    response = await client.post(
        '/api/v1/auth/logout',
        headers={
            'Authorization': 'Bearer ' + token,
        },
    )
    assert response.status_code == 401
    assert response.json()['error']['code'] == 'session_inactive'


@pytest.mark.asyncio
async def test_session_version_mismatch_rejects_access(client, app, tokens):
    """Обновлённая версия пользователя делает прежнюю сессию неактивной."""
    async with app.state.session_factory() as session:
        user = await session.scalar(select(User))
        user.auth_version += 1
        await session.commit()
        await app.state.redis.delete(f'authz:{user.id}')
    response = await client.post(
        '/api/v1/auth/logout',
        headers={
            'Authorization': 'Bearer ' + tokens['access_token'],
        },
    )
    assert response.status_code == 401
    assert response.json()['error']['code'] == 'session_inactive'


@pytest.mark.asyncio
async def test_logout_during_refresh_cannot_resurrect_session(
    client,
    app,
    tokens,
    monkeypatch,
):
    """Удаление ключа между WATCH и EXEC отменяет ротацию."""
    from redis.asyncio.client import Pipeline

    original = Pipeline.execute

    async def logout_before_exec(pipeline, *args, **kwargs):
        """Выполнить настоящий logout внутри окна конкурентной ротации."""
        response = await client.post(
            '/api/v1/auth/logout',
            headers={
                'Authorization': 'Bearer ' + tokens['access_token'],
            },
        )
        assert response.status_code == 204
        return await original(pipeline, *args, **kwargs)

    monkeypatch.setattr(Pipeline, 'execute', logout_before_exec)
    response = await client.post(
        '/api/v1/auth/refresh',
        json={
            'refresh_token': tokens['refresh_token'],
        },
    )
    assert response.status_code == 401
    assert response.json()['error']['code'] == 'refresh_invalid'
    sid = tokens['refresh_token'].split('.')[0]
    assert not await app.state.redis.exists(f'session:{sid}')


@pytest.mark.asyncio
async def test_watch_connection_failure_returns_503(
    client,
    app,
    tokens,
    monkeypatch,
):
    """Сбой соединения внутри WATCH отличается от конфликта ротации."""
    from redis.asyncio.client import Pipeline
    from redis.exceptions import ConnectionError, WatchError

    async def failed_exec(pipeline, *args, **kwargs):
        """Повторить форму исключений установленного redis-py."""
        try:
            raise ConnectionError('temporary Redis connection failure')
        except ConnectionError:
            raise WatchError('connection failure while watching')

    monkeypatch.setattr(Pipeline, 'execute', failed_exec)
    response = await client.post(
        '/api/v1/auth/refresh',
        json={
            'refresh_token': tokens['refresh_token'],
        },
    )
    assert response.status_code == 503
    assert response.json()['error']['code'] == 'dependency_unavailable'
    sid = tokens['refresh_token'].split('.')[0]
    assert await app.state.redis.exists(f'session:{sid}')


@pytest.mark.asyncio
async def test_connection_loss_after_rotation_requires_login(
    client,
    app,
    tokens,
    monkeypatch,
):
    """После потери ответа EXEC старый refresh может уже не действовать."""
    from redis.asyncio.client import Pipeline
    from redis.exceptions import ConnectionError, WatchError

    original = Pipeline.execute
    executions = 0

    async def lose_exec_response(pipeline, *args, **kwargs):
        """Применить транзакцию Redis, затем имитировать потерю ответа."""
        nonlocal executions
        executions += 1
        await original(pipeline, *args, **kwargs)
        try:
            raise ConnectionError('temporary Redis connection failure')
        except ConnectionError:
            raise WatchError('connection failure while watching')

    sid = tokens['refresh_token'].split('.')[0]
    key = f'session:{sid}'
    stored = await app.state.redis.hgetall(key)
    monkeypatch.setattr(Pipeline, 'execute', lose_exec_response)
    response = await client.post(
        '/api/v1/auth/refresh',
        json={
            'refresh_token': tokens['refresh_token'],
        },
    )
    assert response.status_code == 503
    assert response.json()['error']['code'] == 'dependency_unavailable'
    assert executions == 1
    rotated = await app.state.redis.hgetall(key)
    assert rotated['refresh_hash'] != stored['refresh_hash']
    assert rotated['expires_at'] == stored['expires_at']
    response = await client.post(
        '/api/v1/auth/refresh',
        json={
            'refresh_token': tokens['refresh_token'],
        },
    )
    assert response.status_code == 401
    assert executions == 1


@pytest.mark.asyncio
async def test_logout_rejects_unknown_json_fields(client, tokens):
    """Отсутствие полей запроса logout не разрешает произвольный JSON."""
    response = await client.post(
        '/api/v1/auth/logout',
        headers={
            'Authorization': 'Bearer ' + tokens['access_token'],
        },
        json={'unknown': True},
    )
    assert response.status_code == 422
    assert response.json()['error']['code'] == 'validation_error'


@pytest.mark.parametrize('expired_key', [False, True])
@pytest.mark.asyncio
async def test_expired_session_denies_both_tokens(
    client,
    app,
    tokens,
    expired_key,
):
    """Проверить срок сессии по Redis TTL и по сохранённому expires_at."""
    sid = tokens['refresh_token'].split('.')[0]
    key = f'session:{sid}'
    if expired_key:
        await app.state.redis.expireat(key, int(time.time()) - 1)
    else:
        await app.state.redis.hset(key, 'expires_at', int(time.time()) - 1)
    response = await client.post(
        '/api/v1/auth/refresh',
        json={
            'refresh_token': tokens['refresh_token'],
        },
    )
    assert response.status_code == 401
    assert response.json()['error']['code'] == 'refresh_invalid'
    response = await client.post(
        '/api/v1/auth/logout',
        headers={
            'Authorization': 'Bearer ' + tokens['access_token'],
        },
    )
    assert response.status_code == 401
    assert response.json()['error']['code'] == 'session_inactive'


@pytest.mark.asyncio
async def test_wrong_refresh_secret_does_not_revoke_session(client, tokens):
    """Неверный секрет не позволяет обновить или отозвать чужую сессию."""
    sid = tokens['refresh_token'].split('.')[0]
    response = await client.post(
        '/api/v1/auth/refresh',
        json={
            'refresh_token': f'{sid}.' + 'x' * 43,
        },
    )
    assert response.status_code == 401
    response = await client.post(
        '/api/v1/auth/refresh',
        json={
            'refresh_token': tokens['refresh_token'],
        },
    )
    assert response.status_code == 200


@pytest.mark.parametrize(
    'dependency,path',
    [
        ('redis', '/api/v1/auth/refresh'),
        ('redis', '/api/v1/auth/logout'),
        ('postgres', '/api/v1/auth/refresh'),
        ('postgres', '/api/v1/auth/logout'),
    ],
)
@pytest.mark.asyncio
async def test_session_endpoints_dependency_failure(
    app,
    tokens,
    settings,
    dependency,
    path,
):
    """Реальный отказ подключения даёт 503 без изменения хеша сессии."""
    import socket
    from httpx import ASGITransport, AsyncClient
    from pydantic import PostgresDsn, RedisDsn
    from auth_service.main import create_app

    sid = tokens['refresh_token'].split('.')[0]
    key = f'session:{sid}'
    original = await app.state.redis.hgetall(key)
    await app.state.redis.delete(f"authz:{original['user_id']}")
    with socket.socket() as reserved_port:
        reserved_port.bind(('127.0.0.1', 0))
        port = reserved_port.getsockname()[1]
        if dependency == 'redis':
            update = {'redis_url': RedisDsn(f'redis://127.0.0.1:{port}/15')}
        else:
            update = {
                'database_url': PostgresDsn(
                    f'postgresql+asyncpg://auth_test@127.0.0.1:{port}/auth_test_down'
                )
            }
        failed_app = create_app(settings.model_copy(update=update))
        async with failed_app.router.lifespan_context(failed_app):
            async with AsyncClient(
                headers={"X-Request-Id": "test-request"},
                transport=ASGITransport(
                    app=failed_app,
                    raise_app_exceptions=False,
                ),
                base_url='http://test',
            ) as failed_client:
                if path.endswith('refresh'):
                    response = await failed_client.post(
                        path,
                        json={
                            'refresh_token': tokens['refresh_token'],
                        },
                    )
                else:
                    response = await failed_client.post(
                        path,
                        headers={
                            'Authorization': 'Bearer ' + tokens['access_token'],
                        },
                    )
    assert response.status_code == 503
    assert response.json()['error']['code'] == 'dependency_unavailable'
    assert await app.state.redis.hgetall(key) == original
