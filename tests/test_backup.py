import logging
from pathlib import Path
import shutil
from unittest.mock import Mock

import pytest

from app.services import auth_service
from app.utils import backup


def test_backup_rejects_shell_injection(client, auth_headers, tmp_path):
    marker = tmp_path / "pwned"
    response = client.post(
        "/api/reports/backup",
        headers=auth_headers,
        json={"filename": f"x; touch {marker}"},
    )

    assert not marker.exists()
    assert response.status_code == 400
    assert response.get_json() == {"error": "Invalid backup filename"}


@pytest.mark.parametrize(
    "filename",
    [
        "../evil.db",
        "a/b.db",
        "",
        ".hidden.db",
        "a..db",
        "a" * 101,
        "report.db\n",
        None,
        42,
        [],
        {"path": "backup.db"},
    ],
)
def test_backup_rejects_invalid_filenames(client, auth_headers, filename):
    response = client.post(
        "/api/reports/backup", headers=auth_headers, json={"filename": filename}
    )

    assert response.status_code == 400
    assert response.get_json() == {"error": "Invalid backup filename"}


def test_backup_rejects_absolute_path(client, auth_headers, tmp_path):
    target = tmp_path / "outside.db"
    response = client.post(
        "/api/reports/backup", headers=auth_headers, json={"filename": str(target)}
    )

    assert not target.exists()
    assert response.status_code == 400
    assert response.get_json() == {"error": "Invalid backup filename"}


@pytest.mark.parametrize("filename", ["a", "Inventory_2026-11.28.db", "a" * 100])
def test_backup_copies_database_into_created_directory(app, client, auth_headers, filename):
    backup_dir = Path(app.config["BACKUP_DIR"])
    original_contents = Path(app.config["DATABASE"]).read_bytes()
    assert not backup_dir.exists()

    response = client.post(
        "/api/reports/backup", headers=auth_headers, json={"filename": filename}
    )

    assert response.status_code == 200
    target = Path(response.get_json()["backup"])
    assert target.resolve() == (backup_dir / filename).resolve()
    assert target.resolve().parent == backup_dir.resolve()
    assert target.read_bytes() == original_contents


def test_backup_requires_admin(app, client):
    with app.app_context():
        auth_service.register_user("staff", "staff@example.com", "password123", role="staff")
    login = client.post(
        "/api/auth/login", json={"username": "staff", "password": "password123"}
    )
    headers = {"Authorization": f"Bearer {login.get_json()['token']}"}

    response = client.post(
        "/api/reports/backup", headers=headers, json={"filename": "backup.db"}
    )

    assert response.status_code == 403
    assert not Path(app.config["BACKUP_DIR"]).exists()


def test_backup_requires_token(app, client):
    response = client.post("/api/reports/backup", json={"filename": "backup.db"})

    assert response.status_code == 401
    assert not Path(app.config["BACKUP_DIR"]).exists()


def test_backup_copy_failure_is_generic_and_logged(client, auth_headers, monkeypatch, caplog):
    failure = "private database path: /private/inventory.db"
    monkeypatch.setattr(shutil, "copy2", Mock(side_effect=OSError(failure)))

    with caplog.at_level(logging.ERROR):
        response = client.post(
            "/api/reports/backup", headers=auth_headers, json={"filename": "backup.db"}
        )

    assert response.status_code == 500
    assert response.get_json() == {"error": "Backup failed"}
    assert failure not in response.get_data(as_text=True)
    assert failure in caplog.text


def test_backup_unexpected_failure_is_generic_and_logged(
    client, auth_headers, monkeypatch, caplog
):
    failure = "private backup configuration details"
    monkeypatch.setattr(backup, "create_backup", Mock(side_effect=OSError(failure)))

    with caplog.at_level(logging.ERROR):
        response = client.post(
            "/api/reports/backup", headers=auth_headers, json={"filename": "backup.db"}
        )

    assert response.status_code == 500
    assert response.get_json() == {"error": "Backup failed"}
    assert failure not in response.get_data(as_text=True)
    assert failure in caplog.text


def test_backup_rejects_symlink_target_outside_directory(app, client, auth_headers, tmp_path):
    backup_dir = Path(app.config["BACKUP_DIR"])
    backup_dir.mkdir()
    outside = tmp_path / "outside.db"
    outside.write_bytes(b"must remain unchanged")
    (backup_dir / "backup.db").symlink_to(outside)

    response = client.post(
        "/api/reports/backup", headers=auth_headers, json={"filename": "backup.db"}
    )

    assert outside.read_bytes() == b"must remain unchanged"
    assert response.status_code == 400
    assert response.get_json() == {"error": "Invalid backup filename"}
