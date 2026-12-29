import sqlite3
from pathlib import Path

import bson
from mongomock import helpers
from mongomock.collection import Collection
from mongomock.mongo_client import MongoClient
from mongomock.store import CollectionStore, DatabaseStore, ServerStore
from mongomock_motor import AsyncMongoMockClient, AsyncMongoMockDatabase


# MongoDB's interface over one SQLite file, for login mode. mongomock answers the
# queries from memory; every change is written to the file before the call returns.
# shortcut: the whole library is in memory and searched without indexes, move to
# MongoDB (start.bat) when searches get slow (1,000 series: under 50 ms)


def _key(doc_id) -> bytes:
    return bson.encode({"_id": doc_id})


class _FileCollection(CollectionStore):
    def __init__(self, name: str, db_name: str, conn: sqlite3.Connection):
        super().__init__(name)
        self._scope, self._conn = (db_name, name), conn
        for (data,) in conn.execute("SELECT doc FROM docs WHERE db = ? AND col = ?", self._scope):
            doc = bson.decode(data)
            doc_id = doc["_id"]
            self._documents[helpers.hashdict(doc_id) if isinstance(doc_id, dict) else doc_id] = doc

    def save(self, doc: dict) -> None:
        self._conn.execute("REPLACE INTO docs VALUES (?, ?, ?, ?)", (*self._scope, _key(doc["_id"]), bson.encode(doc)))

    def __delitem__(self, key) -> None:
        self._conn.execute("DELETE FROM docs WHERE db = ? AND col = ? AND id = ?", (*self._scope, _key(key)))
        super().__delitem__(key)

    def drop(self) -> None:
        self._conn.execute("DELETE FROM docs WHERE db = ? AND col = ?", self._scope)
        super().drop()


class _FileDatabase(DatabaseStore):
    def __init__(self, name: str, conn: sqlite3.Connection):
        super().__init__()
        self._name, self._conn = name, conn

    def __getitem__(self, col_name):
        if col_name not in self._collections:
            self._collections[col_name] = _FileCollection(col_name, self._name, self._conn)
        return self._collections[col_name]


class _FileServer(ServerStore):
    def __init__(self, conn: sqlite3.Connection):
        super().__init__()
        self._conn = conn

    def __getitem__(self, db_name):
        if db_name not in self._databases:
            self._databases[db_name] = _FileDatabase(db_name, self._conn)
        return self._databases[db_name]


# mongomock changes documents in place; this check is the one step that both a new
# and a changed document pass last, so the file is written here
_ensure_uniques = Collection._ensure_uniques


def _ensure_uniques_and_save(self, doc):
    _ensure_uniques(self, doc)
    if isinstance(self._store, _FileCollection):
        self._store.save(doc)


Collection._ensure_uniques = _ensure_uniques_and_save


# MongoDB's size report, which mongomock does not have
_command = AsyncMongoMockDatabase.command


async def _command_with_size(self, command, *args, **kwargs):
    path = getattr(self.client, "library_path", None)
    if isinstance(path, Path) and str(command).lower() == "dbstats":
        # new changes wait in the -wal file before they reach the main one
        size = sum(f.stat().st_size for f in (path, Path(f"{path}-wal")) if f.exists())
        return {"storageSize": size, "dataSize": size, "ok": 1.0}
    return await _command(self, command, *args, **kwargs)


AsyncMongoMockDatabase.command = _command_with_size


def open_file_db(path: str) -> AsyncMongoMockClient:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Each statement is its own transaction; WAL keeps the file whole if the app is killed
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS docs (db TEXT, col TEXT, id BLOB, doc BLOB, PRIMARY KEY (db, col, id))"
    )
    client = AsyncMongoMockClient(mock_mongo_client=MongoClient(_store=_FileServer(conn)))
    client.library_path = path
    client.close = conn.close
    return client
