"""Export public topic data without copying portfolios, watchlists or credentials.

Run on a host with a verified tongstock ranking; deploy into a NEW data directory.
SQLite reads include committed WAL rows and use one consistent read transaction.
The source database is opened read-only and is never checkpointed or modified.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sqlite3


TABLES = ("stockinfo", "news_items", "news_stock_ref")


def export_cache(source: Path, destination: Path) -> dict[str, int]:
    source = source.expanduser().resolve(strict=True)
    counts: dict[str, int] = {}
    with sqlite3.connect(source.as_uri() + "?mode=ro", uri=True) as src:
        src.execute("BEGIN")
        schemas = {}
        for table in TABLES:
            row = src.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone()
            if not row:
                raise ValueError(f"Missing {table}: use the tongstock database with stock names and news associations")
            schemas[table] = row[0]
            counts[table] = src.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
            if not counts[table]:
                raise ValueError(f"Empty {table}: initialize stockinfo, fetch news and reindex first")
        usable = src.execute("""
            SELECT COUNT(*) FROM news_stock_ref r
            JOIN news_items n ON n.id = r.news_id
            JOIN stockinfo s ON s.code = r.code
            WHERE s.name <> '' AND r.confidence >= 0.5
        """).fetchone()[0]
        if not usable:
            raise ValueError("No usable stock/news associations; reindex before exporting")
        # Never overwrite an operator's existing database or account data.
        cache = destination / "cache"
        destination.mkdir(parents=True, exist_ok=False)
        cache.mkdir()
        with sqlite3.connect(cache / "tongstock.db") as dst:
            for table in TABLES:
                dst.execute(schemas[table])
                rows = src.execute(f'SELECT * FROM "{table}"')
                placeholders = ",".join("?" for _ in rows.description)
                while batch := rows.fetchmany(500):
                    dst.executemany(f'INSERT INTO "{table}" VALUES ({placeholders})', batch)
        (destination / "topic-cache.json").write_text(
            json.dumps({"tables": counts, "usable_associations": usable}, indent=2) + "\n",
            encoding="utf-8",
        )
    return counts


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-db", type=Path,
                        default=Path.home() / ".tongstock/cache/tongstock.db")
    parser.add_argument("--destination", type=Path, required=True,
                        help="New .tongstock directory; must not exist")
    args = parser.parse_args()
    print(json.dumps(export_cache(args.source_db, args.destination), ensure_ascii=False))


if __name__ == "__main__":
    main()
