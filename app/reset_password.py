"""Reset an account password from the local console when no mail service is configured."""
import argparse
from getpass import getpass

from sqlalchemy import select

from .db import SessionLocal
from .models import User
from .security import hash_password


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("email", help="Account email")
    args = parser.parse_args()
    password = getpass("New password (10-72 chars): ")
    if not 10 <= len(password) <= 72:
        parser.error("Password must be between 10 and 72 characters")
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == args.email.lower()))
        if user is None:
            parser.error("No account exists with that email")
        user.password_hash = hash_password(password)
        db.commit()
    print(f"Password updated for {args.email.lower()}")


if __name__ == "__main__":
    main()
