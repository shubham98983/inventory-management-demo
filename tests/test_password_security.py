import re

import pytest
from werkzeug.security import check_password_hash

from app.repositories import user_repo
from app.services import auth_service
from app.utils import security


def test_password_hashes_use_random_salts():
    first_hash = security.hash_password("password123")
    second_hash = security.hash_password("password123")

    assert first_hash != second_hash


def test_password_hash_uses_a_modern_storage_format():
    password_hash = security.hash_password("password123")

    assert re.fullmatch(r"[0-9a-fA-F]{32}", password_hash) is None
    assert "$" in password_hash
    assert check_password_hash(password_hash, "password123")


def test_password_verification_accepts_only_the_right_password():
    password_hash = security.hash_password("password123")

    assert security.verify_password("password123", password_hash)
    assert not security.verify_password("wrong-password", password_hash)


def test_legacy_password_digest_cannot_authenticate(app, client):
    with app.app_context():
        user_repo.create_user(
            "legacy", "legacy@example.com", "482c811da5d5b4bc6d497ffa98491e38"
        )

    response = client.post(
        "/api/auth/login", json={"username": "legacy", "password": "password123"}
    )

    assert response.status_code == 401
    assert response.get_json() == {"error": "Invalid username or password"}


def test_http_registration_stores_a_secure_hash_and_allows_login(app, client):
    response = client.post(
        "/api/auth/register",
        json={
            "username": "secure-user",
            "email": "secure@example.com",
            "password": "password123",
        },
    )
    assert response.status_code == 201
    assert "password_hash" not in response.get_json()

    with app.app_context():
        stored_hash = user_repo.get_by_username("secure-user").password_hash
        assert "$" in stored_hash
        assert check_password_hash(stored_hash, "password123")

    login = client.post(
        "/api/auth/login", json={"username": "secure-user", "password": "password123"}
    )
    assert login.status_code == 200
    assert login.get_json()["token"]


@pytest.mark.parametrize("username", ["registered-user", "unknown-user"])
def test_http_login_rejects_wrong_password_and_unknown_username(app, client, username):
    with app.app_context():
        auth_service.register_user("registered-user", "registered@example.com", "password123")

    response = client.post(
        "/api/auth/login", json={"username": username, "password": "wrong-password"}
    )

    assert response.status_code == 401
    assert response.get_json() == {"error": "Invalid username or password"}


def test_unknown_username_runs_one_dummy_password_check(ctx, monkeypatch):
    attempts = []
    real_verify = security.verify_password

    def record_verification(password, password_hash):
        attempts.append((password, password_hash))
        return real_verify(password, password_hash)

    monkeypatch.setattr(security, "verify_password", record_verification)

    assert auth_service.authenticate("unknown-user", "attempted-password") is None
    assert len(attempts) == 1
    password, dummy_hash = attempts[0]
    assert password == "attempted-password"
    assert "$" in dummy_hash
    assert re.fullmatch(r"[0-9a-fA-F]{32}", dummy_hash) is None
    assert not check_password_hash(dummy_hash, password)


def test_authentication_verifies_the_stored_hash(ctx, monkeypatch):
    user = auth_service.register_user("known-user", "known@example.com", "password123")
    attempts = []
    real_verify = security.verify_password

    def record_verification(password, password_hash):
        attempts.append((password, password_hash))
        return real_verify(password, password_hash)

    def reject_fresh_hash(password):
        pytest.fail("Authentication must verify the stored hash without hashing the input again")

    monkeypatch.setattr(security, "verify_password", record_verification)
    monkeypatch.setattr(security, "hash_password", reject_fresh_hash)

    authenticated = auth_service.authenticate("known-user", "password123")

    assert authenticated.id == user.id
    assert attempts == [("password123", user.password_hash)]


def test_default_admin_can_authenticate_and_remains_unique(app, ctx):
    admin = auth_service.ensure_default_admin()

    assert admin.role == "admin"
    assert "$" in admin.password_hash
    authenticated = auth_service.authenticate(
        app.config["DEFAULT_ADMIN_USERNAME"], app.config["DEFAULT_ADMIN_PASSWORD"]
    )
    assert authenticated.id == admin.id
    assert auth_service.ensure_default_admin() is None
    assert len(user_repo.list_users()) == 1
