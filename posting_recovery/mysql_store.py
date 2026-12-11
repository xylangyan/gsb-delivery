from __future__ import annotations

import contextlib
import sqlite3
from datetime import datetime, timezone
from typing import Any, Optional, Sequence
from urllib.parse import parse_qs, unquote, urlparse

import pymysql
from pymysql.cursors import DictCursor

from .errors import CommitTransportError
from .schema import MYSQL_SCHEMA_STATEMENTS
from .store import BasePostingStore, ConnectionGateway


class MySQLGateway(ConnectionGateway):
    def __init__(self, connection: pymysql.connections.Connection):
        self.connection = connection
        self.cursor = connection.cursor(DictCursor)

    def execute(self, sql: str, params: Sequence[Any] = ()) -> Any:
        cursor = self.cursor
        normalized_params = tuple(
            value.astimezone(timezone.utc).replace(tzinfo=None)
            if isinstance(value, datetime) and value.tzinfo is not None
            else value
            for value in params
        )
        cursor.execute(sql.replace("?", "%s"), normalized_params)
        return cursor

    def fetch_one(
        self, sql: str, params: Sequence[Any] = ()
    ) -> Optional[dict[str, Any]]:
        self.execute(sql, params)
        row = self.cursor.fetchone()
        return dict(row) if row is not None else None

    def fetch_all(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        self.execute(sql, params)
        return [dict(row) for row in self.cursor.fetchall()]

    def commit(self) -> None:
        self.connection.commit()

    def rollback(self) -> None:
        self.connection.rollback()

    def close(self) -> None:
        with contextlib.suppress(pymysql.err.Error):
            self.cursor.close()
        self.connection.close()


class MySQLPostingStore(BasePostingStore):
    schema_statements = MYSQL_SCHEMA_STATEMENTS
    begin_write_sql = "BEGIN"
    duplicate_error_types = (pymysql.err.IntegrityError, sqlite3.IntegrityError)

    def __init__(self, **connect_kwargs: Any):
        super().__init__()
        self.connect_kwargs = connect_kwargs
        self.connect_kwargs.setdefault("charset", "utf8mb4")
        self.connect_kwargs.setdefault("autocommit", False)

    @classmethod
    def from_dsn(cls, dsn: str, **overrides: Any) -> "MySQLPostingStore":
        parsed = urlparse(dsn)
        if parsed.scheme not in ("mysql", "mysql+pymysql"):
            raise ValueError(f"Unsupported MySQL DSN scheme: {parsed.scheme!r}")
        kwargs: dict[str, Any] = {
            "host": parsed.hostname or "127.0.0.1",
            "port": parsed.port or 3306,
            "user": unquote(parsed.username) if parsed.username else None,
            "password": unquote(parsed.password) if parsed.password else None,
            "database": parsed.path.lstrip("/") or None,
        }
        query = parse_qs(parsed.query)
        for key in ("charset", "unix_socket", "ssl_disabled"):
            if key in query:
                value = query[key][-1]
                if key == "ssl_disabled":
                    value = value.lower() in ("1", "true", "yes")
                kwargs[key] = value
        kwargs.update(overrides)
        return cls(**kwargs)

    def connect(self) -> MySQLGateway:
        connect_kwargs = dict(self.connect_kwargs)
        connect_kwargs.setdefault("cursorclass", DictCursor)
        connection = pymysql.connect(**connect_kwargs)
        return MySQLGateway(connection)

    def _commit_posting(self, gateway: MySQLGateway, request_key: str) -> None:
        try:
            gateway.commit()
        except pymysql.err.Error as exc:
            raise CommitTransportError(
                f"MySQL COMMIT acknowledgement failed for {request_key!r}",
                exc,
            ) from exc
