"""Global mock publication state, independent of seller scopes."""
from database.engine import Database


class SQLiteSharedCatalog:
    def __init__(self, db: Database):
        self.db = db

    def sources(self, *, published_only: bool) -> list[tuple[str, bool, int]]:
        with self.db.tx(write=False) as conn:
            rows = conn.execute(
                "SELECT source, enabled, price_minor FROM shared_mock_sources "
                "WHERE enabled = 1 OR ? = 0 ORDER BY source", (published_only,),
            )
            return [(r["source"], bool(r["enabled"]), r["price_minor"]) for r in rows]

    def configure(self, source: str, enabled: bool, price_minor: int | None) -> None:
        with self.db.tx() as conn:
            updated = conn.execute(
                "UPDATE shared_mock_sources SET enabled = ?, price_minor = COALESCE(?, price_minor) "
                "WHERE source = ?", (enabled, price_minor, source),
            )
            if updated.rowcount != 1:
                raise ValueError("unknown_mock_source")
