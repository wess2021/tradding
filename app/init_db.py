"""Create the schema and seed the configured local development account."""
from sqlalchemy import inspect, select, text

from .config import settings
from .db import Base, SessionLocal, engine, ensure_bot_wallet_columns
from .models import Bot, User
from .security import hash_password


def main() -> None:
    # Repair a partial initialization on older MySQL where utf8mb4 VARCHAR(255)
    # exceeds the maximum index length. Refuse any narrowing that could truncate data.
    if engine.dialect.name == "mysql" and inspect(engine).has_table("users"):
        columns = {column["name"]: column for column in inspect(engine).get_columns("users")}
        email_column = columns.get("email")
        indexes = inspect(engine).get_indexes("users")
        has_email_index = any(index.get("unique") and index.get("column_names") == ["email"] for index in indexes)
        with engine.begin() as connection:
            if email_column and getattr(email_column["type"], "length", None) != 191:
                too_long = connection.execute(text("SELECT COUNT(*) FROM users WHERE CHAR_LENGTH(email) > 191")).scalar()
                if too_long:
                    raise RuntimeError("Cannot apply the 191-character MySQL email index safely; existing emails exceed 191 characters.")
                connection.execute(text("ALTER TABLE users MODIFY email VARCHAR(191) NOT NULL"))
            if not has_email_index:
                connection.execute(text("CREATE UNIQUE INDEX ix_users_email ON users (email)"))
    Base.metadata.create_all(engine)
    ensure_bot_wallet_columns()
    if settings.app_environment == "production" or not settings.bootstrap_enabled:
        print("Schema initialized; bootstrap demo account was not created (disabled by configuration).")
        return
    with SessionLocal() as db:
        email = settings.bootstrap_email.lower()
        user = db.scalar(select(User).where(User.email == email))
        if user is None:
            user = User(email=email, password_hash=hash_password(settings.bootstrap_password))
            db.add(user)
            db.flush()
            db.add(Bot(user_id=user.id, mode="demo"))
            db.commit()
            print(f"Created demo user: {email}")
        else:
            print(f"Demo user already exists: {email}")


if __name__ == "__main__":
    main()
