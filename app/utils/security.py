"""Password hashing helpers."""
from werkzeug.security import check_password_hash, generate_password_hash


def hash_password(password):
    """Hash a password for storage."""
    return generate_password_hash(password)


def verify_password(password, password_hash):
    return check_password_hash(password_hash, password)
