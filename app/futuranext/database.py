"""Pool PostgreSQL (papel cotacao_app). Toda transação fixa a empresa em `cotacao.tenant_id` (RLS)."""
from contextlib import contextmanager
from uuid import UUID

from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool


class Database:
    def __init__(self, dsn: str, tenant_id: UUID, max_size: int = 3):
        self.tenant_id = tenant_id
        self.pool = ConnectionPool(
            dsn, min_size=1, max_size=max_size, open=False, timeout=15,
            kwargs={'autocommit': True, 'row_factory': dict_row, 'prepare_threshold': None,
                    'connect_timeout': 10, 'application_name': 'equinos-bot-local'},
            check=ConnectionPool.check_connection)

    def open(self, wait: bool = True) -> None:
        self.pool.open(wait=wait, timeout=30)

    def close(self) -> None:
        self.pool.close()

    @contextmanager
    def tx(self, *, timeout_ms: int = 10000):
        with self.pool.connection() as conn:
            with conn.transaction():
                conn.execute(
                    "SELECT set_config('cotacao.tenant_id', %s, true), "
                    "set_config('statement_timeout', %s, true)", (str(self.tenant_id), str(timeout_ms)))
                yield conn

    def check(self) -> dict:
        with self.tx(timeout_ms=5000) as conn:
            return conn.execute(
                "SELECT current_user AS usuario, row_security_active('cotacao.messages') AS rls, "
                "cotacao.tenant_licensed(%s) AS licenca, "
                "(SELECT count(*) FROM cotacao.inbound_events WHERE status = 'pending') AS pendentes",
                (self.tenant_id,)).fetchone()
