"""Envio pelo WhatsApp FuturaNext (substitui a Z-API e a UltraMsg).

API pública: https://api.futuranext.com.br/whatsapp/api/v1, autenticada com a chave `wp_...`
criada pelo administrador da Equinos em Ferramentas > WhatsApp. A fila do serviço respeita o
intervalo entre envios e o limite diário de cada empresa; o envio é aceito (202) e entregue em
seguida pelo número conectado.
"""
import base64
import logging
import threading
import uuid

import httpx

logger = logging.getLogger(__name__)
MAX_TEXT = 4096


class WhatsAppError(Exception):
    def __init__(self, code: str, status: int | None = None):
        self.code, self.status = code, status
        super().__init__(code)


def split_text(message: str, limit: int = MAX_TEXT) -> list[str]:
    """Divide mensagens longas em parágrafos, respeitando o limite do serviço."""
    text = str(message or '').strip()
    parts = []
    while len(text) > limit:
        cut = max(text.rfind('\n\n', 0, limit), text.rfind('\n', 0, limit), text.rfind(' ', 0, limit))
        cut = cut if cut > limit // 2 else limit
        parts.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
    return [*parts, text] if text else parts


class WhatsAppClient:
    def __init__(self, base_url: str, api_key: str, instance_id: str | None = None):
        self.http = httpx.Client(base_url=base_url, timeout=30, follow_redirects=False,
                                 headers={'Authorization': f'Bearer {api_key}'})
        self._lock = threading.Lock()
        self._instance = instance_id

    def close(self) -> None:
        self.http.close()

    def _call(self, method: str, path: str, body: dict | None = None) -> dict:
        try:
            response = self.http.request(method, path, json=body)
        except httpx.HTTPError:
            raise WhatsAppError('WHATSAPP_UNAVAILABLE') from None
        if response.status_code >= 400:
            try:
                code = response.json()['error']['code']
            except (ValueError, KeyError, TypeError):
                code = f'HTTP_{response.status_code}'
            raise WhatsAppError(str(code)[:80], response.status_code)
        try:
            return response.json()
        except ValueError:
            raise WhatsAppError('WHATSAPP_INVALID_RESPONSE') from None

    def instances(self) -> list[dict]:
        return self._call('GET', '/api/v1/instances').get('items') or []

    def instance_id(self) -> str:
        """Conexão usada nos envios: FUTURANEXT_WHATSAPP_INSTANCE_ID ou a primeira liberada para a chave."""
        with self._lock:
            if not self._instance:
                items = self.instances()
                if not items:
                    raise WhatsAppError('INSTANCE_REQUIRED')
                self._instance = str(items[0]['id'])
            return self._instance

    def send_text(self, phone: str, message: str) -> list[str]:
        ids = []
        for part in split_text(message):
            data = self._call('POST', '/api/v1/messages/send', {
                'instance_id': self.instance_id(), 'phone': phone, 'message': part,
                'idempotency_key': uuid.uuid4().hex})
            ids.append(str(data.get('id')))
        return ids

    def send_document(self, phone: str, file_name: str, content: bytes, caption: str = '') -> str:
        data = self._call('POST', '/api/v1/messages/send-document', {
            'instance_id': self.instance_id(), 'phone': phone, 'file_name': file_name,
            'mimetype': 'application/pdf', 'base64': base64.b64encode(content).decode('ascii'),
            'caption': caption[:1024], 'idempotency_key': uuid.uuid4().hex})
        return str(data.get('id'))


class GuardedSender:
    """Envio feito pelo bot (no lugar de ZApiAPI): só envia se a conversa continua com o bot e grava
    no histórico o que foi enviado. Mensagens dos agentes saem pelo portal FuturaNext."""

    def __init__(self, store, client: WhatsAppClient):
        self.store, self.client = store, client

    def _allowed(self, phone: str) -> bool:
        try:
            if self.store.get_mode(phone) == 'human':
                logger.info('Envio automático bloqueado (atendimento humano)')
                return False
            return True
        except Exception:
            logger.exception('Envio automático bloqueado: modo de atendimento indisponível')
            return False

    def send_message(self, phone: str, message: str):
        if not message or not self._allowed(phone):
            return False
        try:
            self.client.send_text(phone, message)
        except WhatsAppError as error:
            logger.warning('Mensagem do bot não aceita pelo WhatsApp FuturaNext: %s', error.code)
            return False
        self.store.add_message(phone, 'bot', message)
        return {'sent': True}

    def send_document(self, phone: str, file_path: str, caption: str = ''):
        if not self._allowed(phone):
            return False
        try:
            with open(file_path, 'rb') as handle:
                content = handle.read()
            name = file_path.replace('\\', '/').rsplit('/', 1)[-1]
            message_id = self.client.send_document(phone, name, content, caption)
        except (OSError, WhatsAppError) as error:
            logger.warning('PDF não aceito pelo WhatsApp FuturaNext: %s', getattr(error, 'code', type(error).__name__))
            return False
        self.store.add_message(phone, 'bot', caption or name, message_type='document')
        return {'sent': True, 'messageId': message_id}
