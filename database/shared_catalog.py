"""Global mock publication state, independent of seller scopes."""
from database.engine import Database


class SQLiteSharedCatalog:
    def __init__(self, db: Database):
        self.db = db

    @staticmethod
    def published(conn) -> dict[str, tuple[int, int]]:
        return {source: (price, revision) for source, price, revision in conn.execute(
            "SELECT source, price_minor, revision FROM shared_mock_sources WHERE enabled = 1")}

    def snapshot(self) -> dict[str, tuple[int, int]]:
        with self.db.tx(write=False) as conn:
            return self.published(conn)

    def registry(self):
        with self.db.tx(write=False) as conn:
            return [(source, bool(enabled), price) for source, enabled, price in conn.execute(
                "SELECT source, enabled, price_minor FROM shared_mock_sources ORDER BY source")]

    def seed_isolated_demo(self):
        with self.db.tx() as conn:
            conn.execute("UPDATE shared_mock_sources SET enabled=1, revision=1 WHERE revision=0")

    def configure(self, source: str, enabled: bool, price_minor: int | None) -> None:
        with self.db.tx() as conn:
            updated = conn.execute(
                "UPDATE shared_mock_sources SET revision = revision + 1, enabled = ?, price_minor = COALESCE(?, price_minor) "
                "WHERE source = ?", (enabled, price_minor, source),
            )
            if updated.rowcount != 1:
                raise ValueError("unknown_mock_source")
