"""Select storage. A Cosmos failure never falls back to SQLite."""

import os
from contextvars import ContextVar
from threading import Lock


class StorageUnavailable(RuntimeError):
    pass


_lock = Lock()
_store = None
checkpoint_expiration = ContextVar("checkpoint_expiration", default=None)


def mode():
    return os.getenv("DEBATE_STORAGE", "sqlite").strip().lower()


def cosmos():
    if mode() == "sqlite":
        return None
    if mode() != "cosmos":
        raise StorageUnavailable("Unrecognized debate storage configuration.")
    global _store
    with _lock:
        if _store is None:
            endpoint = os.getenv("COSMOSDB_ENDPOINT")
            database = os.getenv("COSMOSDB_DATABASE")
            if not endpoint or not endpoint.startswith("https://") or not database:
                raise StorageUnavailable("Cosmos storage requires an HTTPS endpoint and database name.")
            if os.getenv("COSMOSDB_KEY"):
                raise StorageUnavailable("Cosmos storage requires managed identity credentials.")
            try:
                from cosmos_storage import CosmosStore

                _store = CosmosStore.connect(endpoint, database)
            except Exception as exc:
                raise StorageUnavailable("Cosmos storage is unavailable.") from exc
        return _store


def close():
    global _store
    with _lock:
        if _store is not None:
            store, _store = _store, None
            store.close()
