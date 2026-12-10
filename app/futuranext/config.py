"""Configuração do bot local (.env): banco de dados e WhatsApp da FuturaNext.

O bot roda nesta máquina, mas grava tudo no PostgreSQL da FuturaNext (schema `cotacao`, papel
`cotacao_app`) e envia mensagens pela API do WhatsApp FuturaNext com a chave `wp_...` da Equinos.
As mensagens recebidas chegam pelo webhook do portal (servidor da FuturaNext), que as guarda em
`cotacao.inbound_events`; este bot só lê essa fila. Não é preciso túnel nem porta aberta aqui.
"""
import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import UUID

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[2]
load_dotenv(ROOT / '.env')

DEFAULT_WHATSAPP_API_URL = 'https://api.futuranext.com.br/whatsapp'


class ConfigError(Exception):
    pass


def _required(name: str) -> str:
    value = (os.getenv(name) or '').strip().strip("'\"")
    if not value:
        raise ConfigError(f'{name} não configurado no .env')
    return value


def _int(name: str, default: int, low: int, high: int) -> int:
    try:
        value = int(os.getenv(name) or default)
    except ValueError:
        raise ConfigError(f'{name} precisa ser um número inteiro') from None
    if not low <= value <= high:
        raise ConfigError(f'{name} precisa estar entre {low} e {high}')
    return value


def database_dsn(value: str) -> str:
    """Aceita postgresql:// (ou postgresql+psycopg://) e resolve sslrootcert relativo à pasta do projeto."""
    for prefix in ('postgresql+psycopg://', 'postgres://'):
        if value.startswith(prefix):
            value = 'postgresql://' + value[len(prefix):]
    if not value.startswith('postgresql://'):
        raise ConfigError('FUTURANEXT_DATABASE_URL precisa ser uma URL postgresql://')
    parts = urlsplit(value)
    query = dict(parse_qsl(parts.query))
    cert = query.get('sslrootcert')
    if cert and not Path(cert).is_absolute():
        query['sslrootcert'] = str((ROOT / cert).resolve())
    if cert and not Path(query['sslrootcert']).is_file():
        raise ConfigError('Certificado do Supabase (sslrootcert) não encontrado')
    return urlunsplit(parts._replace(query=urlencode(query)))


@dataclass(frozen=True)
class Config:
    database_url: str
    tenant_id: UUID
    database_pool_size: int
    whatsapp_api_url: str
    whatsapp_api_key: str
    whatsapp_instance_id: str | None
    worker_threads: int

    def __repr__(self) -> str:  # nunca imprime a senha do banco nem a chave
        return f'Config(tenant_id={self.tenant_id}, whatsapp_api_url={self.whatsapp_api_url!r})'


def load() -> Config:
    try:
        tenant = UUID(_required('FUTURANEXT_TENANT_ID'))
    except ValueError:
        raise ConfigError('FUTURANEXT_TENANT_ID precisa ser um UUID') from None
    key = _required('FUTURANEXT_WHATSAPP_API_KEY')
    if not key.startswith('wp_'):
        raise ConfigError('FUTURANEXT_WHATSAPP_API_KEY precisa ser a chave wp_... criada no portal')
    instance = (os.getenv('FUTURANEXT_WHATSAPP_INSTANCE_ID') or '').strip() or None
    if instance:
        try:
            instance = str(UUID(instance))
        except ValueError:
            raise ConfigError('FUTURANEXT_WHATSAPP_INSTANCE_ID precisa ser o UUID da conexão') from None
    url = (os.getenv('FUTURANEXT_WHATSAPP_API_URL') or DEFAULT_WHATSAPP_API_URL).strip().rstrip('/')
    if not url.startswith(('https://', 'http://localhost', 'http://127.0.0.1')):
        raise ConfigError('FUTURANEXT_WHATSAPP_API_URL precisa usar HTTPS')
    return Config(
        database_url=database_dsn(_required('FUTURANEXT_DATABASE_URL')),
        tenant_id=tenant,
        database_pool_size=_int('FUTURANEXT_DATABASE_POOL_SIZE', 3, 1, 6),
        whatsapp_api_url=url,
        whatsapp_api_key=key,
        whatsapp_instance_id=instance,
        worker_threads=_int('BOT_WORKER_THREADS', 2, 1, 8),
    )
