import sqlite3
from contextlib import contextmanager
from pathlib import Path

from app.errors import Unavailable
from app.jsoncodec import load
from app.schema import SCHEMA, VERSION


def _migrate_version_one(db):
    # Version 2 records each item's rank inside an impression. Backfill the rank
    # table from the ordered id lists captured by earlier versions before the new
    # tables are created, so night-shift reviews cover historical exposures.
    legacy = [dict(row) for row in db.execute("SELECT id, ids FROM impressions ORDER BY id")]
    for statement in SCHEMA.split(";"):
        if statement.strip():
            db.execute(statement)
    for row in legacy:
        items = load(row["ids"])
        db.executemany("INSERT INTO exposure_items(impression,item,position) VALUES (?,?,?)",
                       ((row["id"], item, position) for position, item in enumerate(items, start=1)))


class Store:
    def __init__(self, path):
        self.path = Path(path)

    def connect(self):
        db = sqlite3.connect(self.path, isolation_level=None, timeout=4)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA busy_timeout=4000")
        return db

    def initialize(self):
        self.path.parent.mkdir(exist_ok=True, parents=True)
        with self.transaction(write=True, prepare=True) as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version > VERSION:
                raise Unavailable("Database was written by a newer version")
            if version != VERSION:
                if version == 1:
                    _migrate_version_one(db)
                else:
                    for statement in SCHEMA.split(";"):
                        if statement.strip():
                            db.execute(statement)
                db.execute(f"PRAGMA user_version={VERSION}")

    @contextmanager
    def transaction(self, write=False, prepare=False):
        try:
            db = self.connect()
        except sqlite3.Error as error:
            raise Unavailable("Database cannot be opened") from error
        try:
            if prepare:
                db.execute("PRAGMA journal_mode=WAL")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()
        except sqlite3.OperationalError as error:
            db.rollback()
            raise Unavailable("Database is busy or unavailable") from error
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def check(self):
        with self.transaction() as db:
            db.execute("SELECT 1 FROM live").fetchone()
            return db.execute("PRAGMA journal_mode").fetchone()[0]
