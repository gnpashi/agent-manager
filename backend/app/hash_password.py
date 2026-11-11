"""Print an argon2 hash for ADMIN_PASSWORD_HASH.

Usage: python -m app.hash_password
"""

import getpass

from argon2 import PasswordHasher


def main() -> None:
    pw = getpass.getpass("Admin password: ")
    if pw != getpass.getpass("Repeat: "):
        raise SystemExit("Passwords do not match")
    if len(pw) < 10:
        raise SystemExit("Use at least 10 characters")
    print(PasswordHasher().hash(pw))


if __name__ == "__main__":
    main()
