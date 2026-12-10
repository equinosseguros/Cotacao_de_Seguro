"""Bot local: lê a caixa de entrada da FuturaNext (cotacao.inbound_events) e responde pelo WhatsApp FuturaNext.

Mesma lógica do antigo webhook `/webhook/zapi` do main.py:
- a mensagem do cliente sempre entra no histórico (também em atendimento humano);
- conversa assumida no portal (modo humano) não recebe resposta automática;
- fora do horário de atuação a conversa fica aguardando atendente (mensagem automática opcional);
- pedido de atendente ou cotação que exige análise pausa o bot até um agente devolver pelo portal.

O estado de cada conversa (conversation_flow) também fica em cotacao.bot_sessions, para sobreviver
a reinícios e refletir as ações feitas no portal FuturaNext.
"""
import logging
import signal
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from . import config as config_module
from . import store as store_module
from .database import Database
from .store import MEDIA_PLACEHOLDER, Store
from .whatsapp import GuardedSender, WhatsAppClient, WhatsAppError

logger = logging.getLogger('equinos.bot')
DEFAULT_INACTIVE = 'No momento, seu atendimento será realizado por um analista humano.'


class BotStorage:
    """Substitui o DatabaseAdapter (MongoDB) que o BotHandler usava.

    O histórico é gravado na entrada (process) e no envio (GuardedSender), então save_message aqui
    não grava de novo. O PDF já foi salvo por pdf_storage.salvar_pdf durante a cotação.
    """

    def __init__(self, store: Store):
        self.store = store

    def save_message(self, *args, **kwargs):
        return None

    def save_quotation(self, phone, client_data, pdf_path, status='completed', completed_by='bot', cotacao_id=None):
        self.store.add_quotation(phone, client_data, pdf_path=pdf_path, status=status, completed_by=completed_by,
                                 cotacao_id=cotacao_id)
        return True

    def save_quotation_pdf(self, *args, **kwargs):
        return None

    def quotation_delivery(self) -> dict:
        """Opções de "Envio da cotação" no portal (PDF da SwissRe, modelo da corretora, IOF, parcelas)."""
        return self.store.setting('quotation_delivery')

    def quotation_template(self) -> bytes | None:
        template = self.store.template()
        return bytes(template['content']) if template else None

    def save_document(self, cotacao_id: str, filename: str, content: bytes) -> None:
        self.store.save_pdf(cotacao_id, filename, content)

    def notify_agent_needed(self, *args, **kwargs):
        return None

    def assign_agent(self, *args, **kwargs):
        return None

    def release_agent(self, *args, **kwargs):
        return None


class Bot:
    def __init__(self, store: Store, client: WhatsAppClient):
        from app.bot.bot_handler import BotHandler
        from app.bot.conversation_flow import conversation_flow
        from app.bot.swissre_automation import SwissReAutomation
        self.store, self.flow = store, conversation_flow
        self.sender = GuardedSender(store, client)
        self.handler = BotHandler(db_manager=BotStorage(store), ultramsg_api=self.sender,
                                  swissre_automation=SwissReAutomation())
        self.versions: dict[str, datetime | None] = {}
        self.lock = threading.Lock()

    def load_session(self, phone: str) -> None:
        """Recarrega o estado salvo quando o portal alterou a conversa (ex.: devolveu ao bot)."""
        version = self.store.session_version(phone)
        with self.lock:
            if phone in self.flow.conversations and self.versions.get(phone) == version:
                return
        state, version = self.store.load_session(phone)
        with self.lock:
            if state:
                self.flow.conversations[phone] = state
            else:
                self.flow.conversations.pop(phone, None)
            self.versions[phone] = version

    def save_session(self, phone: str) -> None:
        state = self.flow.conversations.get(phone)
        if state is not None:
            version = self.store.save_session(phone, state)
            with self.lock:
                self.versions[phone] = version

    def process(self, phone: str, message: str) -> str:
        from app.bot.bot_schedule_repository import is_bot_active_now
        from app.bot.conversation_flow import ConversationState

        media = message.strip() == MEDIA_PLACEHOLDER
        self.store.add_message(phone, 'user', '[Mídia recebida]' if media else message,
                               message_type='media' if media else 'text')
        if media:
            return 'media_ignored'
        if not self.store.licensed():
            return 'license_inactive'
        if self.store.get_mode(phone) == 'human':
            return 'human_mode'

        self.load_session(phone)
        try:
            if self.flow.get_conversation_state(phone) == ConversationState.ATENDENTE_ATIVO:
                self.flow.reset_conversation(phone)

            active, info = is_bot_active_now()
            if not active:
                self.store.add_handoff(phone, message=message, response='Mensagem aguardando atendimento humano',
                                       message_type='user', needs_human=True)
                schedule = info.get('schedule', {})
                if schedule.get('sendAutoMessageWhenInactive', False):
                    self.sender.send_message(phone, schedule.get('inactiveMessage') or DEFAULT_INACTIVE)
                return 'human_attendance_period'

            result = self.handler.process_message(phone, message)
            if isinstance(result, dict) and result.get('state') == 'aguardando_atendente':
                self.store.add_handoff(phone, message=message, response=result.get('response', ''),
                                       message_type='bot', needs_human=True)
                reason = ('cotacao_requer_analise' if result.get('status') == 'quotation_requires_agent'
                          else 'cliente_solicitou')
                self.store.set_mode(phone, 'human', updated_by='whatsapp_cliente', source='whatsapp', reason=reason)
            return str((result or {}).get('status') or 'processed')
        finally:
            self.save_session(phone)


def mask(phone: str) -> str:
    return f'****{phone[-4:]}' if phone else '?'


def run_one(bot: Bot, event: dict) -> None:
    store = bot.store
    started = time.monotonic()
    try:
        outcome = bot.process(event['phone'], event['message'] or '')
        store.finish_inbound(event['event_id'], 'failed' if outcome == 'license_inactive' else 'done',
                             'LICENSE_INACTIVE' if outcome == 'license_inactive' else None)
        logger.info('Mensagem de %s processada: %s (%.1fs)', mask(event['phone']), outcome, time.monotonic() - started)
    except Exception as error:
        logger.exception('Falha ao processar mensagem de %s', mask(event['phone']))
        store.finish_inbound(event['event_id'], 'failed', type(error).__name__[:80])


def connect(cfg: config_module.Config) -> tuple[Database, Store, WhatsAppClient]:
    database = Database(cfg.database_url, cfg.tenant_id, cfg.database_pool_size)
    database.open()
    store = store_module.configure(database)
    client = WhatsAppClient(cfg.whatsapp_api_url, cfg.whatsapp_api_key, cfg.whatsapp_instance_id)
    return database, store, client


def verify(cfg: config_module.Config) -> bool:
    """`python main.py --verificar`: testa banco, licença e WhatsApp sem processar mensagens."""
    ok = True
    database, _store, client = connect(cfg)
    try:
        info = database.check()
        print(f"Banco FuturaNext: conectado como {info['usuario']} | RLS {'ativo' if info['rls'] else 'INATIVO'} | "
              f"licença Cotação {'ativa' if info['licenca'] else 'INATIVA'} | mensagens na fila: {info['pendentes']}")
        ok = ok and bool(info['rls']) and bool(info['licenca'])
    except Exception as error:
        print(f'Banco FuturaNext: FALHOU ({type(error).__name__}: {str(error)[:200]})')
        ok = False
    try:
        items = client.instances()
        wanted = cfg.whatsapp_instance_id or (items[0]['id'] if items else None)
        chosen = next((item for item in items if str(item['id']) == str(wanted)), None)
        if not chosen:
            print('WhatsApp FuturaNext: chave aceita, mas a conexão (FUTURANEXT_WHATSAPP_INSTANCE_ID) não foi encontrada')
            ok = False
        else:
            state = chosen.get('connection_state')
            print(f"WhatsApp FuturaNext: chave aceita | conexão {chosen.get('name')} {chosen.get('phone_masked') or ''} "
                  f"| estado {state}")
            ok = ok and state == 'connected'
    except WhatsAppError as error:
        print(f'WhatsApp FuturaNext: FALHOU ({error.code})')
        ok = False
    finally:
        client.close()
        database.close()
    print('Tudo certo.' if ok else 'Corrija os itens acima antes de iniciar o bot.')
    return ok


def run(cfg: config_module.Config) -> None:
    database, store, client = connect(cfg)
    bot = Bot(store, client)
    stopping = threading.Event()
    for name in ('SIGINT', 'SIGTERM', 'SIGBREAK'):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), lambda *_: stopping.set())
    slots = threading.Semaphore(cfg.worker_threads)
    last_maintenance = 0.0
    logger.info('Bot Equinos iniciado: lendo a fila da FuturaNext (%d em paralelo). Ctrl+C para parar.',
                cfg.worker_threads)

    def release(_future):
        slots.release()

    with ThreadPoolExecutor(max_workers=cfg.worker_threads, thread_name_prefix='bot') as pool:
        while not stopping.is_set():
            try:
                if time.monotonic() - last_maintenance > 60:
                    store.recover_inbound()
                    last_maintenance = time.monotonic()
                if not slots.acquire(timeout=1):
                    continue
                event = store.claim_inbound()
                if not event:
                    slots.release()
                    stopping.wait(1)
                    continue
                pool.submit(run_one, bot, event).add_done_callback(release)
            except Exception as error:
                logger.error('Falha ao ler a fila da FuturaNext (%s); nova tentativa em 5 s', type(error).__name__)
                stopping.wait(5)
        logger.info('Parando: aguardando as mensagens em andamento terminarem...')
    client.close()
    database.close()
    logger.info('Bot parado.')
