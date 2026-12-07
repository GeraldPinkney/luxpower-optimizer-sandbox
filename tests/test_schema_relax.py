import sqlite3

import pytest

from luxpower import db as ldb


def test_v5_store_refused_by_migration(tmp_path):
    db_path = tmp_path / "test.db"
    con = sqlite3.connect(db_path)

    future = ldb.SCHEMA_VERSION + 1
    ldb.ensure_schema(con)
    con.execute(f"pragma user_version = {future}")
    con.execute("CREATE VIEW IF NOT EXISTS dummy_csv AS SELECT 1")
    con.commit()

    with pytest.raises(
        RuntimeError, match=f"database is schema v{future}, code is at v{ldb.SCHEMA_VERSION}"
    ):
        ldb.ensure_schema(con)

    assert ldb.schema_version(con) == future
    con.close()


class TrackingConnection:
    def __init__(self, real_con):
        self.real_con = real_con
        self.observed_versions = []

    def execute(self, sql, *args, **kwargs):
        if "pragma user_version" in sql.lower() and "=" in sql:
            version = int(sql.split("=")[1].strip())
            self.observed_versions.append(version)
        return self.real_con.execute(sql, *args, **kwargs)

    def executescript(self, script):
        for line in script.split(";"):
            if "pragma user_version" in line.lower() and "=" in line:
                version = int(line.split("=")[1].strip())
                self.observed_versions.append(version)
        return self.real_con.executescript(script)

    def __getattr__(self, name):
        return getattr(self.real_con, name)


def test_ensure_schema_on_v4_does_not_downgrade(tmp_path):
    db_path = tmp_path / "test.db"
    con = sqlite3.connect(db_path)
    ldb.ensure_schema(con)
    assert ldb.schema_version(con) == ldb.SCHEMA_VERSION

    tracker = TrackingConnection(con)
    ldb.ensure_schema(tracker)

    assert ldb.schema_version(con) == ldb.SCHEMA_VERSION
    assert not any(v < ldb.SCHEMA_VERSION for v in tracker.observed_versions)
    con.close()

def test_query_readers_work_on_newer_store(tmp_path, monkeypatch):
    db_path = tmp_path / "test.db"
    con = sqlite3.connect(db_path)
    ldb.ensure_schema(con)
    con.close()
    
    monkeypatch.setattr(ldb, "SCHEMA_VERSION", 3)
    monkeypatch.setattr(ldb, "MIN_SCHEMA_VERSION", 2)
    
    rows = ldb.history_rows(str(db_path))
    assert isinstance(rows, list)

def test_missing_schema_v4_path_raises(tmp_path, monkeypatch):
    db_path = tmp_path / "test.db"
    con = sqlite3.connect(db_path)
    
    con.executescript(ldb.Path(ldb.SCHEMA_PATH).read_text(encoding="utf-8"))
    con.executescript(ldb.Path(ldb.PHASE2_SCHEMA_PATH).read_text(encoding="utf-8"))
    con.execute("pragma user_version = 3")
    
    monkeypatch.setattr(ldb, "SCHEMA_V4_PATH", "/does/not/exist.sql")
    
    with pytest.raises(RuntimeError, match="missing schema file"):
        ldb.ensure_schema(con)
        
    assert ldb.schema_version(con) == 3
    con.close()

