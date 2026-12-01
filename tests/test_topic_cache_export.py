"""Deployment seeds must contain real associations without exporting account data."""
import importlib.util
from pathlib import Path
import sqlite3

import pytest


def exporter():
    path = Path(__file__).resolve().parents[1] / "scripts/export_topic_cache.py"
    spec = importlib.util.spec_from_file_location("topic_export", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.export_cache


def test_exports_committed_wal_rows_and_excludes_private_tables(tmp_path):
    source = tmp_path / "source.db"
    with sqlite3.connect(source) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript("""
            CREATE TABLE stockinfo (code TEXT PRIMARY KEY, name TEXT);
            CREATE TABLE news_items (id TEXT PRIMARY KEY, title TEXT);
            CREATE TABLE news_stock_ref (news_id TEXT, code TEXT, confidence REAL);
            CREATE TABLE watchlist (code TEXT, note TEXT);
            CREATE TABLE positions (account TEXT);
            INSERT INTO stockinfo VALUES ('000001', '测试股票');
            INSERT INTO news_items VALUES ('n1', '测试新闻');
            INSERT INTO news_stock_ref VALUES ('n1', '000001', 1.0);
            INSERT INTO watchlist VALUES ('000001', 'private');
            INSERT INTO positions VALUES ('private');
        """)
        db.execute("INSERT INTO news_items VALUES ('n2', 'WAL新闻')")
        db.commit()
        destination = tmp_path / "seed"
        result = exporter()(source, destination)
        assert result["news_items"] == 2
        with sqlite3.connect(destination / "cache/tongstock.db") as exported:
            assert exported.execute("SELECT title FROM news_items WHERE id='n2'").fetchone() == ('WAL新闻',)
            assert {r[0] for r in exported.execute("SELECT name FROM sqlite_master WHERE type='table'")} == {
                "stockinfo", "news_items", "news_stock_ref"}
        with pytest.raises(FileExistsError):
            exporter()(source, destination)
        assert db.execute("SELECT note FROM watchlist").fetchone() == ("private",)


def test_empty_or_unassociated_source_cannot_be_deployed(tmp_path):
    source = tmp_path / "empty.db"
    with sqlite3.connect(source) as db:
        db.execute("CREATE TABLE stockinfo (code TEXT)")
    destination = tmp_path / "seed"
    with pytest.raises(ValueError, match="Empty stockinfo"):
        exporter()(source, destination)
    assert not destination.exists()
