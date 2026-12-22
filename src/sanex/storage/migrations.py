"""Append-only migration sequence for the private accounting database."""

from sqlite3 import Connection


def create_storage(connection: Connection) -> None:
    """Store runtime checkpoints and the last deliverable state of each run."""
    connection.execute("""
        CREATE TABLE installation (
            singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
            ident TEXT NOT NULL,
            backup_required INTEGER NOT NULL DEFAULT 0
        )
    """)
    connection.execute("""
        CREATE TABLE account_state (
            uid INTEGER PRIMARY KEY CHECK (uid >= 0),
            payload TEXT NOT NULL
        )
    """)
    connection.execute("""
        CREATE TABLE activity (
            uid INTEGER NOT NULL CHECK (uid >= 0),
            ident TEXT NOT NULL,
            revision INTEGER NOT NULL CHECK (revision > 0),
            finished INTEGER NOT NULL CHECK (finished IN (0, 1)),
            delivery TEXT NOT NULL CHECK (delivery IN ('pending', 'local', 'blocked')),
            recovery_parent TEXT,
            recovery_revision INTEGER,
            recovery_boundary INTEGER CHECK (recovery_boundary >= 0),
            payload TEXT NOT NULL,
            PRIMARY KEY (uid, ident)
        )
    """)
    connection.execute("""
        CREATE TABLE enforcement_failure (
            uid INTEGER NOT NULL CHECK (uid >= 0),
            ident TEXT NOT NULL,
            delivery TEXT NOT NULL CHECK (delivery IN ('pending', 'blocked')),
            payload TEXT NOT NULL,
            PRIMARY KEY (uid, ident)
        )
    """)
    connection.execute("CREATE INDEX pending_runs ON activity(uid, delivery, ident)")
    connection.execute("CREATE INDEX pending_issues ON enforcement_failure(uid, delivery, ident)")
    connection.execute("CREATE INDEX active_runs ON activity(uid, ident) WHERE finished = 0")


MIGRATIONS = (create_storage,)
