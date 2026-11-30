from __future__ import annotations

from hashlib import sha256

from sqlalchemy import Connection, inspect, text


_MIGRATION_TABLE = "application_schema_migrations"
_ACCESS_TOKEN_MIGRATION = "20261130_account_access_token_text_v1"
_BATCH_SIZE = 500


def access_token_digest(access_token: str) -> str:
    return sha256(access_token.encode("utf-8")).hexdigest()


def run_application_migrations(connection: Connection) -> None:
    """Upgrade registered tables inside the caller's locked schema transaction."""
    if not inspect(connection).has_table("accounts"):
        return

    connection.execute(text(
        f"""CREATE TABLE IF NOT EXISTS {_MIGRATION_TABLE} (
            migration_id VARCHAR(128) PRIMARY KEY,
            applied_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        )"""
    ))
    applied = connection.execute(
        text(f"SELECT 1 FROM {_MIGRATION_TABLE} WHERE migration_id = :migration_id"),
        {"migration_id": _ACCESS_TOKEN_MIGRATION},
    ).scalar_one_or_none()
    if applied is not None:
        return

    if connection.dialect.name == "postgresql":
        connection.execute(text("LOCK TABLE accounts IN ACCESS EXCLUSIVE MODE"))

    connection.execute(text("DROP INDEX IF EXISTS ix_accounts_access_token"))

    columns = {
        column["name"]
        for column in inspect(connection).get_columns("accounts")
    }
    if "access_token_hash" not in columns:
        connection.execute(text(
            "ALTER TABLE accounts ADD COLUMN access_token_hash VARCHAR(64)"
        ))

    if connection.dialect.name == "postgresql":
        connection.execute(text(
            "ALTER TABLE accounts ALTER COLUMN access_token TYPE TEXT"
        ))

    _backfill_access_token_hashes(connection)
    connection.execute(text(
        """CREATE INDEX IF NOT EXISTS ix_accounts_access_token_hash
        ON accounts (access_token_hash)"""
    ))
    connection.execute(
        text(f"INSERT INTO {_MIGRATION_TABLE} (migration_id) VALUES (:migration_id)"),
        {"migration_id": _ACCESS_TOKEN_MIGRATION},
    )


def _backfill_access_token_hashes(connection: Connection) -> None:
    last_id = 0
    while True:
        rows = connection.execute(
            text(
                """SELECT id, access_token FROM accounts
                WHERE id > :last_id
                  AND (access_token_hash IS NULL OR access_token_hash = '')
                ORDER BY id LIMIT :batch_size"""
            ),
            {"last_id": last_id, "batch_size": _BATCH_SIZE},
        ).mappings().all()
        if not rows:
            return

        connection.execute(
            text(
                "UPDATE accounts SET access_token_hash = :digest WHERE id = :account_id"
            ),
            [
                {
                    "digest": access_token_digest(row["access_token"]),
                    "account_id": row["id"],
                }
                for row in rows
            ],
        )
        last_id = rows[-1]["id"]
