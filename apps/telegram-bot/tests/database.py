import os
import unittest
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from pydantic import SecretStr

from pguard_tg.config import read_local_env


def get_test_database_url() -> SecretStr:
    # Never infer the test target from the working DSN, local .env or libpq defaults.
    dsn = os.environ.get("TG_TEST_DATABASE_URL", "").strip()
    if not dsn:
        if os.environ.get("CI"):
            raise RuntimeError("missing_tg_test_database_url")
        raise unittest.SkipTest("TG_TEST_DATABASE_URL is not set")
    try:
        name = conninfo_to_dict(dsn).get("dbname")
        protected = [read_local_env().get("TG_DATABASE_URL"), os.environ.get("TG_DATABASE_URL"),
                     os.environ.get("PGUARD_TEST_DATABASE_URL"), os.environ.get("DATABASE_URL")]
        if not name or any(name == conninfo_to_dict(url).get("dbname") for url in protected if url):
            raise RuntimeError("unsafe_test_database")
    except psycopg.Error:
        raise RuntimeError("invalid_database_url") from None
    return SecretStr(dsn)


class DatabaseCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        dsn = get_test_database_url().get_secret_value()
        self.conn = await self.enterAsyncContext(await psycopg.AsyncConnection.connect(
            dsn, autocommit=True, connect_timeout=5,
        ))
        schema = "bot_test_" + uuid4().hex
        identifier = sql.Identifier(schema)
        await self.conn.execute(sql.SQL("CREATE SCHEMA {}").format(identifier))
        self.addAsyncCleanup(self.conn.execute, sql.SQL("DROP SCHEMA {} CASCADE").format(identifier))
        await self.conn.execute(sql.SQL("SET search_path TO {}").format(identifier))
        self.url = SecretStr(make_conninfo(dsn, options=f"-csearch_path={schema}"))

    async def rows(self, query):
        return await (await self.conn.execute(query)).fetchall()
