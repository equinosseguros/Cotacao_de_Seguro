# -*- coding: utf-8 -*-
"""
Bot de Cotação de Seguros - NOVA VERSÃO
Portal com API REST para front-end React + Nova conversação com FAQ
"""
# Cloudflare
# cd C:\cloudflare
# cloudflared-windows-amd64 tunnel --url http://localhost:5005


# Acesso portal local
# cd web/client
# pnpm build
# cd ../..
# python main.py
# Acesso http://localhost:5005/portal
import re
import os
import json
import base64
import logging
import requests
import urllib.parse
import uuid
import hashlib
import binascii
import io
from flask import send_file
from dotenv import load_dotenv
load_dotenv()
from app.bot.pdf_storage import pdf_collection
from datetime import timedelta, datetime
from flask import Flask, request, jsonify, session, redirect, url_for, send_from_directory
from flask_cors import CORS
from datetime import timezone
from zoneinfo import ZoneInfo
from database_manager import db_manager
from database_adapter import DatabaseAdapter

from app.bot.bot_handler import BotHandler
from app.bot.conversation_flow import conversation_flow, ConversationState
from ultramsg_adapter import UltraMsgAdapter
from app.integrations.ultramsg_api import ultramsg_api
from app.integrations.zapi_api import ZApiAPI
from app.bot.swissre_automation import SwissReAutomation
from app.bot.faq_knowledge import FAQ_TOPICS
from app.bot.swissre_rules_repository import (get_active_rules,save_active_rules,seed_rules_if_needed)
from app.bot.faq_repository import (list_faq_topics,create_faq_topic,update_faq_topic,deactivate_faq_topic)
from app.bot.bot_schedule_repository import (get_bot_schedule,save_bot_schedule,seed_bot_schedule_if_needed,is_bot_active_now)
from app.bot.portal_reporting import build_portal_reporting
# Carregar variáveis de ambiente


# Configurar logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Criar aplicação Flask
app = Flask(__name__, static_folder='web/client/dist', static_url_path='')
CORS(app, supports_credentials=True)
MAX_QUOTES_PER_DAY = 20
app.config['SECRET_KEY'] = os.getenv('FLASK_SECRET_KEY', 'dev-secret-key-12345')

# Configurações UltraMsg
ULTRAMSG_INSTANCE_ID = os.getenv('ULTRAMSG_INSTANCE_ID', 'instance135696')
ULTRAMSG_TOKEN = os.getenv('ULTRAMSG_TOKEN', 'token_padrao')
ULTRAMSG_BASE_URL = f"https://api.ultramsg.com/{ULTRAMSG_INSTANCE_ID}"

# Configuração MongoDB
MONGO_URI = os.getenv('MONGO_URI')
DB_NAME = os.getenv('DB_NAME', 'equinos_seguros')

# Variáveis globais para MongoDB
mongodb_connected = False
mongo_client = None
db = None
conversations_collection = None
clients_collection = None
agents_collection = None
quotations_collection = None
messages_collection = None

# ==========================================
# MODO DE ATENDIMENTO: BOT / HUMANO
# Persistido por telefone, separado do historico de eventos.
# ==========================================
def _validar_telefone_atendimento(phone):
    phone = str(phone or '')
    if not re.fullmatch(r'\d{10,15}', phone):
        raise ValueError('Telefone deve conter de 10 a 15 digitos')
    return phone


def get_attendance_mode(phone):
    phone = _validar_telefone_atendimento(phone)
    if not mongodb_connected or db is None:
        # Falha segura: nunca responder automaticamente sem poder conferir
        # se a conversa foi assumida por uma pessoa.
        raise RuntimeError('MongoDB indisponivel para verificar modo de atendimento')
    doc = db.attendance_modes.find_one({'_id': phone}, {'mode': 1})
    return 'human' if doc and doc.get('mode') == 'human' else 'bot'


def ativar_modo_humano_por_whatsapp(phone, motivo='cliente_solicitou'):
    """Pausa o bot quando o proprio cliente pede atendente pelo WhatsApp.

    Usa a mesma colecao do botao "Assumir atendimento" do portal, entao o
    bot deixa de responder ate um agente clicar em "Ativar bot".
    """
    try:
        phone = _validar_telefone_atendimento(phone)
        if not mongodb_connected or db is None:
            logger.error('MongoDB indisponivel: nao foi possivel pausar o bot para %s', phone)
            return False
        db.attendance_modes.update_one(
            {'_id': phone},
            {'$set': {
                'mode': 'human',
                'updated_at': datetime.now(timezone.utc),
                'updated_by': 'whatsapp_cliente',
                'source': 'whatsapp',
                'reason': motivo,
            }},
            upsert=True
        )
        logger.info('Bot pausado via WhatsApp para %s (motivo: %s)', phone, motivo)
        return True
    except Exception:
        logger.exception('Falha ao ativar modo humano via WhatsApp para %s', phone)
        return False


class BotGuardedWhatsAppAdapter:
    """O bot so envia mensagem/documento se o modo ainda for BOT.

    O portal utiliza o whatsapp_adapter original para envio manual humano.
    """
    def __init__(self, provider):
        self.provider = provider

    def _is_allowed(self, phone):
        try:
            mode = get_attendance_mode(phone)
            if mode == 'human':
                logger.info('Envio automatico bloqueado (modo humano) para %s', phone)
                return False
            return True
        except Exception:
            logger.exception('Envio automatico bloqueado: nao foi possivel verificar modo %s', phone)
            return False

    def send_message(self, phone, message):
        if not self._is_allowed(phone):
            return False
        return self.provider.send_message(phone, message)

    def send_document(self, phone, file_path, caption=''):
        if not self._is_allowed(phone):
            return False
        return self.provider.send_document(phone, file_path, caption)


# Criar adaptadores
db_adapter = DatabaseAdapter(db_manager)

WHATSAPP_PROVIDER = os.getenv("WHATSAPP_PROVIDER", "ultramsg").strip().lower()

if WHATSAPP_PROVIDER == "zapi":
    whatsapp_adapter = ZApiAPI()
    logger.info("WhatsApp provider ativo: Z-API")
else:
    whatsapp_adapter = UltraMsgAdapter(ultramsg_api)
    logger.info("WhatsApp provider ativo: UltraMsg")

# Usar adaptadores
bot_handler = BotHandler(
    db_manager=db_adapter,
    ultramsg_api=BotGuardedWhatsAppAdapter(whatsapp_adapter),
    swissre_automation=SwissReAutomation()
)


# =========================================================================
# FUNÇÕES AUXILIARES
# =========================================================================

@app.get('/api/quotations/<cotacao_id>/pdf')
def api_quotation_pdf(cotacao_id):
    if 'agent_email' not in session:
        return jsonify({'error': 'Não autenticado'}), 401
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', cotacao_id):
        return jsonify({'error': 'Identificador inválido'}), 400
    if not mongodb_connected:
        return jsonify({'error': 'MongoDB indisponível'}), 503
    try:
        doc = pdf_collection.find_one(
            {'cotacao_id': cotacao_id},
            {'filename': 1, 'pdf_base64': 1}
        )
        if not doc:
            return jsonify({'error': 'PDF não encontrado'}), 404
        raw = base64.b64decode(doc['pdf_base64'], validate=True)
        filename = str(doc.get('filename') or f'Cotacao_{cotacao_id}.pdf')
        return send_file(
            io.BytesIO(raw),
            mimetype='application/pdf',
            download_name=filename,
            as_attachment=False
        )
    except (ValueError, binascii.Error, KeyError):
        logger.exception('PDF corrompido: %s', cotacao_id)
        return jsonify({'error': 'PDF indisponível'}), 500
    except Exception:
        logger.exception('Erro ao recuperar PDF: %s', cotacao_id)
        return jsonify({'error': 'Erro ao consultar PDF'}), 500

@app.route("/api/bot/schedule", methods=["GET"])
def api_get_bot_schedule():
    if "agent_email" not in session:
        return jsonify({"error": "Não autenticado"}), 401

    try:
        seed_bot_schedule_if_needed()
        return jsonify(get_bot_schedule())
    except Exception as e:
        logger.error(f"Erro ao buscar horários do bot: {str(e)}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/bot/schedule", methods=["PUT"])
def api_update_bot_schedule():
    if "agent_email" not in session:
        return jsonify({"error": "Não autenticado"}), 401

    if session.get("agent_role") != "admin":
        return jsonify({"error": "Apenas admin pode alterar horários do bot"}), 403

    try:
        data = request.get_json()

        save_bot_schedule(
            data,
            user_email=session.get("agent_email")
        )

        return jsonify({
            "success": True,
            "message": "Horários do bot atualizados com sucesso"
        })

    except Exception as e:
        logger.error(f"Erro ao salvar horários do bot: {str(e)}")
        return jsonify({"error": str(e)}), 500

@app.route('/api/swissre/rules', methods=['GET'])
def api_get_swissre_rules():
    if 'agent_email' not in session:
        return jsonify({"error": "Não autenticado"}), 401

    try:
        seed_rules_if_needed()
        return jsonify(get_active_rules())
    except Exception as e:
        logger.error(f"Erro ao buscar regras SwissRe: {str(e)}")
        return jsonify({"error": str(e)}), 500


@app.route('/api/swissre/rules', methods=['PUT'])
def api_update_swissre_rules():
    if 'agent_email' not in session:
        return jsonify({"error": "Não autenticado"}), 401

    if session.get('agent_role') != 'admin':
        return jsonify({"error": "Apenas admin pode alterar regras"}), 403

    try:
        data = request.get_json()

        save_active_rules(
            data,
            user_email=session.get('agent_email')
        )

        return jsonify({
            "success": True,
            "message": "Regras SwissRe atualizadas com sucesso"
        })

    except Exception as e:
        logger.error(f"Erro ao salvar regras SwissRe: {str(e)}")
        return jsonify({"error": str(e)}), 500

@app.get("/reset-client/<phone>")
def reset_client_endpoint(phone):
    db_manager.reset_client(phone)
    return {"status": "ok", "message": f"Cliente {phone} resetado com sucesso."}


def gerar_cotacao_id():
    return f"{datetime.now().strftime('%Y%m%d')}-{uuid.uuid4().hex[:8]}"


def send_whatsapp_message(phone, message, *, automated=False):
    """
    Envia mensagem pelo provider configurado.
    Suporta UltraMsg ou Z-API.
    """
    try:
        if automated and get_attendance_mode(phone) == 'human':
            logger.info('Aviso automatico bloqueado em modo humano para %s', phone)
            return False
        if WHATSAPP_PROVIDER == "zapi":
            whatsapp_adapter.send_message(phone, message)
            return True

        return send_ultramsg_message(phone, message)

    except Exception as e:
        logger.error(f"Erro ao enviar mensagem WhatsApp via {WHATSAPP_PROVIDER}: {str(e)}", exc_info=True)
        return False


def send_whatsapp_document(phone, file_path, caption=""):
    """
    Envia documento pelo provider configurado.
    Suporta UltraMsg ou Z-API.
    """
    try:
        if WHATSAPP_PROVIDER == "zapi":
            whatsapp_adapter.send_document(phone, file_path, caption)
            return True

        return send_ultramsg_document(phone, file_path, caption)

    except Exception as e:
        logger.error(f"Erro ao enviar documento WhatsApp via {WHATSAPP_PROVIDER}: {str(e)}", exc_info=True)
        return False

def count_user_quotes_today(phone):
    today = datetime.now().strftime("%Y-%m-%d")
    if not mongodb_connected:
        return 0
    return db.quotations.count_documents({
        "phone": phone,
        "created_at": {"$regex": f"^{today}"}
    })


def reset_client_session(phone):
    save_client_data_to_db(phone, {}, 'collecting')


# =========================================================================
# MONGODB
# =========================================================================

def init_mongodb():
    global mongodb_connected, mongo_client, db
    global conversations_collection, clients_collection, agents_collection
    global quotations_collection, messages_collection

    if not MONGO_URI:
        logger.warning("MONGO_URI não configurado - MongoDB desabilitado")
        return False

    try:
        import pymongo
        from bson import ObjectId

        logger.info("Tentando conectar ao MongoDB...")

        mongo_client = pymongo.MongoClient(MONGO_URI, serverSelectionTimeoutMS=5000)
        mongo_client.admin.command('ping')

        db = mongo_client[DB_NAME]
        conversations_collection = db.conversations
        clients_collection = db.clients
        agents_collection = db.agents
        quotations_collection = db.quotations
        messages_collection = db.messages

        db_adapter.quotations_collection = quotations_collection

        mongodb_connected = True
        logger.info("MongoDB conectado com sucesso")

        init_agents_from_env()
        return True

    except ImportError:
        logger.warning("PyMongo não instalado - MongoDB desabilitado")
        return False
    except Exception as e:
        logger.warning(f"Erro ao conectar MongoDB: {str(e)} - Continuando sem MongoDB")
        return False


def parse_agents_from_env():
    agents = []
    agents_env = os.getenv('AGENTS', '')

    if agents_env:
        try:
            for agent_str in agents_env.split(','):
                parts = agent_str.strip().split(':')
                if len(parts) >= 3:
                    email = parts[0].strip()
                    password = parts[1].strip()
                    name = parts[2].strip()
                    role = 'admin' if 'admin' in email.lower() else 'agent'
                    agents.append({
                        'email': email,
                        'name': name,
                        'password': password,
                        'role': role,
                        'active': True
                    })
        except Exception as e:
            logger.error(f"Erro ao parse agentes: {str(e)}")

    if not agents:
        agents = [
            {'email': 'agent1@equinosseguros.com', 'name': 'Agente 1', 'password': 'agent123', 'role': 'agent', 'active': True},
            {'email': 'agent2@equinosseguros.com', 'name': 'Agente 2', 'password': 'agent123', 'role': 'agent', 'active': True},
            {'email': 'admin@equinosseguros.com', 'name': 'Administrador', 'password': 'admin123', 'role': 'admin', 'active': True}
        ]

    return agents


def init_agents_from_env():
    if not mongodb_connected:
        return

    try:
        agents = parse_agents_from_env()
        for agent in agents:
            existing = agents_collection.find_one({'email': agent['email']})
            if not existing:
                agent_data = agent.copy()
                agent_data['password_hash'] = hashlib.md5(agent['password'].encode()).hexdigest()
                del agent_data['password']
                agent_data['created_at'] = datetime.utcnow()
                agents_collection.insert_one(agent_data)
            else:
                new_hash = hashlib.md5(agent['password'].encode()).hexdigest()
                if existing.get('password_hash') != new_hash:
                    agents_collection.update_one(
                        {'email': agent['email']},
                        {'$set': {'password_hash': new_hash, 'updated_at': datetime.utcnow()}}
                    )
    except Exception as e:
        logger.error(f"Erro ao criar agentes: {str(e)}")


# =========================================================================
# ULTRAMSG / WHATSAPP
# =========================================================================

def clean_text_for_whatsapp(text):
    replacements = {
        'ç': 'c', 'Ç': 'C', 'ã': 'a', 'Ã': 'A', 'á': 'a', 'Á': 'A',
        'à': 'a', 'À': 'A', 'â': 'a', 'Â': 'A', 'é': 'e', 'É': 'E',
        'ê': 'e', 'Ê': 'E', 'í': 'i', 'Í': 'I', 'ó': 'o', 'Ó': 'O',
        'ô': 'o', 'Ô': 'O', 'õ': 'o', 'Õ': 'O', 'ú': 'u', 'Ú': 'U',
        'ü': 'u', 'Ü': 'U'
    }
    for char, replacement in replacements.items():
        text = text.replace(char, replacement)
    return text


def send_ultramsg_message(phone, message):
    try:
        clean_phone = phone.replace('@c.us', '').replace('+', '').replace('-', '').replace(' ', '')
        if not clean_phone.startswith('55') and len(clean_phone) >= 10:
            clean_phone = '55' + clean_phone

        url = f"{ULTRAMSG_BASE_URL}/messages/chat"
        clean_message = clean_text_for_whatsapp(message)

        data = {
            'token': ULTRAMSG_TOKEN,
            'to': clean_phone,
            'body': clean_message
        }
        headers = {'Content-Type': 'application/x-www-form-urlencoded'}

        response = requests.post(url, data=data, headers=headers, timeout=15)

        if response.status_code == 200:
            response_json = response.json()
            if response_json.get('sent'):
                return True
        return False

    except Exception as e:
        logger.error(f"Erro ao enviar: {str(e)}")
        return False


def send_ultramsg_document(phone, file_path, caption=""):
    try:
        url = f"{ULTRAMSG_BASE_URL}/messages/document"
        clean_phone = phone.replace('@c.us', '').replace('+', '')

        with open(file_path, "rb") as f:
            encoded_file = base64.b64encode(f.read()).decode("utf-8")

        filename = os.path.basename(file_path)
        data = {
            "token": ULTRAMSG_TOKEN,
            "to": clean_phone,
            "document": encoded_file,
            "filename": filename,
            "caption": clean_text_for_whatsapp(caption),
        }

        payload = urllib.parse.urlencode(data, encoding='utf-8')
        headers = {'content-type': 'application/x-www-form-urlencoded; charset=utf-8'}

        response = requests.post(url, data=payload, headers=headers, timeout=30)
        return response.status_code == 200

    except Exception as e:
        logger.error(f"Erro ao enviar documento: {str(e)}")
        return False


# =========================================================================
# FUNÇÕES DE BANCO
# =========================================================================

def save_message_mongo(phone, sender, message):
    if not mongodb_connected:
        return

    try:
        conversation = conversations_collection.find_one({"phone_number": phone})
        if not conversation:
            conversation_id = conversations_collection.insert_one({
                "phone_number": phone,
                "status": "active",
                "created_at": datetime.utcnow(),
                "updated_at": datetime.utcnow()
            }).inserted_id
        else:
            conversation_id = conversation["_id"]

        message_data = {
            "conversation_id": conversation_id,
            "phone_number": phone,
            "sender": sender,
            "message": message,
            "timestamp": datetime.utcnow()
        }
        db.messages.insert_one(message_data)

    except Exception as e:
        logger.error(f"Erro ao salvar mensagem no MongoDB: {str(e)}")


def save_conversation_to_db(phone, message, response, message_type='bot', agent_email=None, needs_human=False):
    if not mongodb_connected:
        return False
    try:
        conversation = {
            'phone': phone,
            'message': message,
            'response': response,
            'message_type': message_type,
            'agent_email': agent_email,
            'needs_human': needs_human,
            'timestamp': datetime.utcnow(),
            'date': datetime.utcnow().strftime('%Y-%m-%d'),
            'time': datetime.utcnow().strftime('%H:%M:%S')
        }
        conversations_collection.insert_one(conversation)
        return True
    except Exception as e:
        logger.error(f"Erro ao salvar conversa: {str(e)}")
        return False


def save_client_data_to_db(phone, data, status='collecting'):
    if not mongodb_connected:
        return False
    try:
        client_data = {
            'phone': phone,
            'data': data,
            'status': status,
            'updated_at': datetime.utcnow()
        }
        clients_collection.update_one(
            {'phone': phone},
            {'$set': client_data, '$inc': {'conversation_count': 1}},
            upsert=True
        )
        return True
    except Exception as e:
        logger.error(f"Erro ao salvar cliente: {str(e)}")
        return False


def save_quotation_to_db(phone, client_data, pdf_path=None, status='processing', completed_by='bot', agent_email=None):
    if not mongodb_connected:
        return False
    try:
        quotation = {
            'phone': phone,
            'client_data': client_data,
            'pdf_path': pdf_path,
            'status': status,
            'completed_by': completed_by,
            'agent_email': agent_email,
            'created_at': datetime.utcnow(),
            'completed_at': datetime.utcnow() if status == 'completed' else None
        }
        quotations_collection.insert_one(quotation)
        return True
    except Exception as e:
        logger.error(f"Erro ao salvar cotação: {str(e)}")
        return False


def get_client_data_from_db(phone):
    if not mongodb_connected:
        return None
    try:
        return clients_collection.find_one({'phone': phone})
    except Exception as e:
        logger.error(f"Erro ao buscar cliente: {str(e)}")
        return None


def authenticate_agent(email, password):
    if not mongodb_connected:
        # Fallback: autenticar via env
        agents = parse_agents_from_env()
        for agent in agents:
            if agent['email'] == email and agent['password'] == password:
                return agent
        return None

    try:
        password_hash = hashlib.md5(password.encode()).hexdigest()
        agent = agents_collection.find_one({
            'email': email,
            'password_hash': password_hash,
            'active': True
        })
        return agent
    except Exception as e:
        logger.error(f"Erro na autenticação: {str(e)}")
        return None


def format_phone_display(phone):
    if not phone:
        return "N/A"
    clean_phone = phone.replace('@c.us', '')
    if clean_phone.startswith('55') and len(clean_phone) >= 12:
        country = clean_phone[:2]
        area = clean_phone[2:4]
        first = clean_phone[4:9]
        second = clean_phone[9:]
        return f"+{country} ({area}) {first}-{second}"
    elif len(clean_phone) >= 10:
        area = clean_phone[:2] if len(clean_phone) == 10 else clean_phone[-10:-8]
        first = clean_phone[-8:-4]
        second = clean_phone[-4:]
        return f"({area}) {first}-{second}"
    else:
        return clean_phone


# =========================================================================
# ROTAS DE API REST (para o front-end React)
# =========================================================================

@app.route('/api/auth/login', methods=['POST'])
def api_login():
    """Login via API REST"""
    data = request.get_json()
    email = data.get('email', '')
    password = data.get('password', '')

    agent = authenticate_agent(email, password)
    if agent:
        session['agent_email'] = agent.get('email', email)
        session['agent_name'] = agent.get('name', email.split('@')[0])
        session['agent_role'] = agent.get('role', 'agent')

        return jsonify({
            "success": True,
            "user": {
                "email": session['agent_email'],
                "name": session['agent_name'],
                "role": session['agent_role'],
                "token": "session-based"
            }
        })
    else:
        return jsonify({"success": False, "error": "Email ou senha incorretos"}), 401


@app.route('/api/auth/logout', methods=['POST'])
def api_logout():
    session.clear()
    return jsonify({"success": True})


@app.route('/api/auth/me', methods=['GET'])
def api_me():
    """Retorna dados do agente logado"""
    if 'agent_email' not in session:
        return jsonify({"authenticated": False}), 401

    return jsonify({
        "authenticated": True,
        "user": {
            "email": session['agent_email'],
            "name": session['agent_name'],
            "role": session.get('agent_role', 'agent')
        }
    })


@app.route('/api/stats', methods=['GET'])
def api_stats():
    if 'agent_email' not in session:
        return jsonify({'error': 'Não autenticado'}), 401
    if not mongodb_connected:
        return jsonify({'error': 'MongoDB indisponível'}), 503
    try:
        return jsonify(build_portal_reporting(db)['stats'])
    except Exception:
        logger.exception('Falha ao calcular indicadores')
        return jsonify({'error': 'Falha ao calcular indicadores'}), 500


@app.route('/api/conversations', methods=['GET'])
def api_conversations():
    if 'agent_email' not in session:
        return jsonify({'error': 'Não autenticado'}), 401
    if not mongodb_connected:
        return jsonify({'error': 'MongoDB indisponível'}), 503
    try:
        return jsonify(build_portal_reporting(db)['conversations'])
    except Exception:
        logger.exception('Falha ao buscar conversas')
        return jsonify({'error': 'Falha ao buscar conversas'}), 500

@app.route('/api/conversations/<phone>/mode', methods=['GET', 'PUT'])
def api_conversation_mode(phone):
    """Alternar atendimento Bot/Humano com persistencia no MongoDB."""
    if 'agent_email' not in session:
        return jsonify({'error': 'Nao autenticado'}), 401
    if not mongodb_connected:
        return jsonify({'error': 'MongoDB indisponivel'}), 503

    try:
        phone = _validar_telefone_atendimento(phone)
    except ValueError as e:
        return jsonify({'error': str(e)}), 400

    try:
        if request.method == 'GET':
            return jsonify({'phone': phone, 'mode': get_attendance_mode(phone)})

        # Rejeita alteracoes cross-origin mesmo com CORS habilitado globalmente.
        origin = request.headers.get('Origin', '')
        if origin and urllib.parse.urlparse(origin).netloc != request.host:
            return jsonify({'error': 'Origem nao permitida'}), 403
        data = request.get_json(silent=True) or {}
        mode = data.get('mode')
        if mode not in ('bot', 'human'):
            return jsonify({'error': "Informe mode='bot' ou mode='human'"}), 400

        now = datetime.now(timezone.utc)
        # O identificador unico e o telefone: nao duplica status por mensagem.
        db.attendance_modes.update_one(
            {'_id': phone},
            {'$set': {
                'mode': mode,
                'updated_at': now,
                'updated_by': session['agent_email']
            }},
            upsert=True
        )

        # Alinha o estado de memoria do processo atual. A regra decisiva
        # continua sendo o modo persistido no MongoDB.
        try:
            if mode == 'human':
                conversation_flow.set_conversation_state(phone, ConversationState.ATENDENTE_ATIVO)
            else:
                # Retoma pelo menu inicial; historico e PDFs ficam intactos.
                conversation_flow.reset_conversation(phone)
        except Exception:
            logger.exception('Nao foi possivel sincronizar o estado em memoria de %s', phone)

        logger.info('Modo de atendimento %s -> %s (por %s)', phone, mode, session['agent_email'])
        return jsonify({
            'success': True,
            'phone': phone,
            'mode': mode,
            'updated_at': now.isoformat(),
        })
    except Exception:
        logger.exception('Falha ao consultar/alterar modo de atendimento %s', phone)
        return jsonify({'error': 'Falha ao atualizar modo de atendimento'}), 500


@app.route('/api/conversations/<phone>', methods=['GET'])
def api_conversation_detail(phone):

    if 'agent_email' not in session:
        return jsonify({"error": "Não autenticado"}), 401

    if not mongodb_connected:
        return jsonify({"error": "MongoDB indisponível"}), 503

    try:
        files = []

        for q in quotations_collection.find(
            {'phone': phone},
            {
                'quotation_number': 1,
                'cotacao_id': 1,
                'pdf_path': 1
            }
        ):
            cotacao_id = q.get('quotation_number') or q.get('cotacao_id')

            if not cotacao_id:
                match = re.search(
                    r'Cotacao_([A-Za-z0-9_-]+)\.pdf',
                    str(q.get('pdf_path') or '')
                )
                cotacao_id = match.group(1) if match else None

            if not cotacao_id:
                continue

            doc = pdf_collection.find_one(
                {'cotacao_id': str(cotacao_id)},
                {'filename': 1}
            )

            if doc:
                files.append({
                    'filename': doc.get(
                        'filename',
                        f'Cotacao_{cotacao_id}.pdf'
                    ),
                    'cotacao_id': str(cotacao_id),
                    'mime_type': 'application/pdf',
                    'url': f'/api/quotations/{cotacao_id}/pdf'
                })

        messages = list(
            messages_collection.find({"phone_number": phone}).sort("timestamp", 1)
        )

        messages_list = []
        for msg in messages:
            ts = msg.get("timestamp")
            if ts:
                ts = (ts.replace(tzinfo=timezone.utc) if ts.tzinfo is None else ts)
                ts = ts.astimezone(ZoneInfo('America/Sao_Paulo')).isoformat()

            messages_list.append({
                'sender': msg.get('sender', ''),
                'message': msg.get('message', ''),
                'timestamp': ts,
                'message_type': msg.get('message_type', 'text'),
                'attachment': msg.get('attachment')
            })

        # Fallback seguro para PDFs historicos/sem vinculo em `quotations`.
        # Um anexo so entra na conversa quando ha mensagem real de conclusao
        # enviada pelo BOT para este telefone E PDF com o mesmo numero no MongoDB.
        # Nao cria registros ou altera indicadores do dashboard.
        padrao_cotacao_concluida = re.compile(
            r"\bCota(?:ç|c)(?:ã|a)o\s*#\s*(\d{5,30})\s+conclu(?:í|i)da\s+com\s+sucesso\b",
            re.IGNORECASE
        )
        ids_comprovados = set()
        for mensagem in messages:
            if mensagem.get('sender') == 'bot':
                ids_comprovados.update(
                    padrao_cotacao_concluida.findall(str(mensagem.get('message') or ''))
                )

        ids_ja_listados = {str(arquivo.get('cotacao_id')) for arquivo in files}
        ids_pendentes = sorted(ids_comprovados - ids_ja_listados)
        if ids_pendentes:
            for documento in pdf_collection.find(
                {'cotacao_id': {'$in': ids_pendentes}},
                {'cotacao_id': 1, 'filename': 1}
            ):
                numero = str(documento.get('cotacao_id') or '')
                if numero in ids_ja_listados or numero not in ids_comprovados:
                    continue
                files.append({
                    'filename': documento.get('filename') or f'Cotacao_{numero}.pdf',
                    'cotacao_id': numero,
                    'mime_type': 'application/pdf',
                    'url': f'/api/quotations/{numero}/pdf'
                })
                ids_ja_listados.add(numero)

        client_data = clients_collection.find_one({"phone": phone})
        client_info = None
        if client_data and client_data.get('data'):
            client_info = client_data['data']

        return jsonify({
            "phone": phone,
            "phone_display": format_phone_display(phone),
            "attendance_mode": get_attendance_mode(phone),
            "messages": messages_list,
            "client_data": client_info,
            "files": files
        })

    except Exception:
        logger.exception("Erro ao consultar detalhes da conversa %s", phone)
        return jsonify({"error": "Erro ao consultar conversa"}), 500


@app.route('/api/conversations/<phone>/send', methods=['POST'])
def api_send_message(phone):
    """Enviar mensagem pelo portal"""
    if 'agent_email' not in session:
        return jsonify({"error": "Não autenticado"}), 401

    try:
        data = request.get_json()
        message = data.get('message', '')

        if not message:
            return jsonify({"error": "Mensagem é obrigatória"}), 400

        success = send_whatsapp_message(phone, message)

        if success:
            save_conversation_to_db(phone, "", message, 'human', session['agent_email'])
            save_message_mongo(phone, "agent", message)

            return jsonify({
                "success": True,
                "message": "Mensagem enviada com sucesso"
            })
        else:
            return jsonify({"success": False, "message": f"Erro ao enviar via {WHATSAPP_PROVIDER}"}), 500

    except Exception as e:
        logger.error(f"Erro ao enviar mensagem: {str(e)}")
        return jsonify({"error": str(e)}), 500


@app.route('/api/conversations/<phone>/complete', methods=['POST'])
def api_complete_quotation(phone):
    """Finalizar cotação manualmente"""
    if 'agent_email' not in session:
        return jsonify({"error": "Não autenticado"}), 401

    try:
        client = get_client_data_from_db(phone)
        if not client:
            return jsonify({"error": "Cliente não encontrado"}), 404

        save_quotation_to_db(phone, client.get('data', {}), '', 'completed', 'human', session['agent_email'])

        completion_message = """*Cotação finalizada por nosso especialista!*

Sua proposta personalizada foi processada e será enviada em breve.

Obrigado por escolher a Equinos Seguros! 🐴"""

        send_whatsapp_message(phone, completion_message)
        save_conversation_to_db(phone, "", completion_message, 'human', session['agent_email'])

        return jsonify({"success": True, "message": "Cotação finalizada com sucesso"})

    except Exception as e:
        logger.error(f"Erro ao finalizar cotação: {str(e)}")
        return jsonify({"error": str(e)}), 500


@app.route('/api/quotations', methods=['GET'])
def api_quotations():
    """Lista de cotações"""
    if 'agent_email' not in session:
        return jsonify({"error": "Não autenticado"}), 401

    if not mongodb_connected:
        return jsonify([])

    try:
        quotations = list(quotations_collection.find().sort("created_at", -1))

        result = []
        for q in quotations:
            created = q.get("created_at")
            if created:
                created = (created - timedelta(hours=3)).isoformat()

            result.append({
                "phone": q.get("phone", ""),
                "phone_display": format_phone_display(q.get("phone", "")),
                "status": q.get("status", ""),
                "completed_by": q.get("completed_by", ""),
                "agent_email": q.get("agent_email", ""),
                "created_at": created,
                "client_data": q.get("client_data", {})
            })

        return jsonify(result)

    except Exception as e:
        logger.error(f"Erro: {str(e)}")
        return jsonify([])


@app.route('/api/faq', methods=['GET'])
def api_faq():
    """Lista de tópicos FAQ a partir do MongoDB."""
    if 'agent_email' not in session:
        return jsonify({"error": "Não autenticado"}), 401

    try:
        topics = list_faq_topics(include_inactive=True)

        result = []
        for topic in topics:
            result.append({
                "id": int(topic["_id"]),
                "_id": int(topic["_id"]),
                "titulo": topic.get("titulo", ""),
                "resumo": topic.get("resumo", ""),
                "palavras_chave": topic.get("palavras_chave", []),
                "ativo": topic.get("ativo", True),
                "ordem": topic.get("ordem", int(topic["_id"]))
            })

        return jsonify(result)

    except Exception as e:
        logger.error(f"Erro ao listar FAQ: {str(e)}")
        return jsonify({"error": str(e)}), 500

@app.route("/api/faq/topics", methods=["GET"])
def api_list_faq_topics():
    if "agent_email" not in session:
        return jsonify({"error": "Não autenticado"}), 401

    try:
        topics = list_faq_topics(include_inactive=True)

        for topic in topics:
            topic["_id"] = int(topic["_id"])

        return jsonify(topics)

    except Exception as e:
        logger.error(f"Erro ao listar FAQ topics: {str(e)}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/faq/topics", methods=["POST"])
def api_create_faq_topic():
    if "agent_email" not in session:
        return jsonify({"error": "Não autenticado"}), 401

    if session.get("agent_role") != "admin":
        return jsonify({"error": "Apenas admin pode criar tópicos"}), 403

    try:
        data = request.get_json()

        topic = create_faq_topic(
            data,
            user_email=session.get("agent_email")
        )

        topic["_id"] = int(topic["_id"])

        return jsonify({
            "success": True,
            "topic": topic
        })

    except Exception as e:
        logger.error(f"Erro ao criar FAQ topic: {str(e)}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/faq/topics/<int:topic_id>", methods=["PUT"])
def api_update_faq_topic(topic_id):
    if "agent_email" not in session:
        return jsonify({"error": "Não autenticado"}), 401

    if session.get("agent_role") != "admin":
        return jsonify({"error": "Apenas admin pode alterar tópicos"}), 403

    try:
        data = request.get_json()

        topic = update_faq_topic(
            topic_id,
            data,
            user_email=session.get("agent_email")
        )

        if not topic:
            return jsonify({"error": "Tópico não encontrado"}), 404

        topic["_id"] = int(topic["_id"])

        return jsonify({
            "success": True,
            "topic": topic
        })

    except Exception as e:
        logger.error(f"Erro ao atualizar FAQ topic: {str(e)}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/faq/topics/<int:topic_id>", methods=["DELETE"])
def api_delete_faq_topic(topic_id):
    if "agent_email" not in session:
        return jsonify({"error": "Não autenticado"}), 401

    if session.get("agent_role") != "admin":
        return jsonify({"error": "Apenas admin pode remover tópicos"}), 403

    try:
        deactivate_faq_topic(
            topic_id,
            user_email=session.get("agent_email")
        )

        return jsonify({
            "success": True,
            "message": "Tópico inativado com sucesso"
        })

    except Exception as e:
        logger.error(f"Erro ao remover FAQ topic: {str(e)}")
        return jsonify({"error": str(e)}), 500
# =========================================================================
# ROTAS PRINCIPAIS (Backend)
# =========================================================================

@app.route('/health')
def health_check():
    stats = {}
    if mongodb_connected:
        try:
            stats = {
                "total_clients": clients_collection.count_documents({}),
                "total_conversations": conversations_collection.count_documents({}),
                "quotations_completed": quotations_collection.count_documents({"status": "completed"}),
            }
        except Exception as e:
            stats = {"error": str(e)}

    return jsonify({
        "status": "healthy",
        "timestamp": str(datetime.utcnow()),
        "components": {
            "flask": "ok",
            "whatsapp_provider": WHATSAPP_PROVIDER,
            "ultramsg": "configured" if ULTRAMSG_TOKEN != 'token_padrao' else "not_configured",
            "zapi": "configured" if (os.getenv("ZAPI_INSTANCE_ID") and os.getenv("ZAPI_TOKEN") and os.getenv("ZAPI_CLIENT_TOKEN")) else "not_configured",
            "mongodb": "connected" if mongodb_connected else "disconnected"
        },
        "stats": stats
    }), 200


@app.route('/webhook/ultramsg', methods=['POST'])
def webhook_ultramsg():
    """Webhook principal"""
    try:
        data = request.get_json()

        logger.info(f"Webhook recebido - event_type: {data.get('event_type')}")

        # Ignorar mensagens do próprio bot
        data_field = data.get('data', {})
        from_me = data_field.get('fromMe', False)
        is_self = data_field.get('self', False)

        if from_me or is_self:
            return jsonify({"status": "ignored", "reason": "message_from_bot"}), 200

        event_type = data.get('event_type', '')
        if event_type not in ['message_create', 'message_received', '']:
            return jsonify({"status": "ignored", "reason": f"event_type_{event_type}"}), 200

        phone = data_field.get('from', data.get('from', ''))
        phone = phone.replace('@c.us', '').replace('@g.us', '')

        if not phone:
            return jsonify({"error": "Telefone não encontrado"}), 400

        message = data_field.get('body', data.get('body', ''))
        if not message:
            return jsonify({"status": "ignored", "reason": "empty_message"}), 200

        logger.info(f"Mensagem de {phone}: {message[:100]}...")

        # Salvar mensagem do usuário no portal mesmo com atendimento humano.
        save_message_mongo(phone, "user", message)

        # Assumido pelo portal: nenhuma resposta automatica (nem fora do horario).
        # O retorno 200 confirma recebimento do webhook sem acionar o BotHandler.
        if get_attendance_mode(phone) == 'human':
            logger.info('Webhook recebido em modo HUMANO, bot ignorado: %s', phone)
            return jsonify({
                'status': 'human_mode',
                'state': 'atendente_ativo',
                'should_reply': False
            }), 200

        if conversation_flow.get_conversation_state(phone) == ConversationState.ATENDENTE_ATIVO:
            conversation_flow.reset_conversation(phone)

        # Verificar se o bot está dentro do horário de atuação
        bot_active, schedule_info = is_bot_active_now()

        if not bot_active:
            logger.info(
                f"Bot fora do horário de atuação para {phone}. "
                f"Motivo: {schedule_info.get('reason')}"
            )

            # Marca a conversa para atendimento humano
            save_conversation_to_db(
                phone=phone,
                message=message,
                response="Mensagem aguardando atendimento humano",
                message_type="user",
                needs_human=True
            )

            schedule = schedule_info.get("schedule", {})
            should_send_auto_message = schedule.get("sendAutoMessageWhenInactive", False)
            inactive_message = schedule.get(
                "inactiveMessage",
                "No momento, seu atendimento será realizado por um analista humano."
            )

            if should_send_auto_message:
                send_whatsapp_message(phone, inactive_message, automated=True)
                save_message_mongo(phone, "bot", inactive_message)

            return jsonify({
                "status": "human_attendance_period",
                "state": "aguardando_atendente",
                "message": "Bot fora do horário de atuação. Conversa direcionada para atendimento humano.",
                "should_reply": should_send_auto_message
            })

        # Processar com bot handler
        result = bot_handler.process_message(phone, message)

        if (
            isinstance(result, dict)
            and result.get("state") == "aguardando_atendente"
        ):
            save_conversation_to_db(
                phone=phone,
                message=message,
                response=result.get("response", ""),
                message_type="bot",
                needs_human=True
            )
            # Registra a mensagem de transferencia antes de pausar o bot,
            # pois depois disso o historico automatico e bloqueado.
            if result.get("response"):
                save_message_mongo(phone, "bot", result["response"])
            motivo = ("cotacao_requer_analise"
                      if result.get("status") == "quotation_requires_agent"
                      else "cliente_solicitou")
            ativar_modo_humano_por_whatsapp(phone, motivo)
            result["bot_paused"] = True
        logger.info(f"result: {result}")

        # Salvar resposta do bot
        if (isinstance(result, dict) and "response" in result
                and get_attendance_mode(phone) != 'human'):
            save_message_mongo(phone, "bot", result["response"])

        return jsonify(result)

    except Exception as e:
        logger.error(f"Erro no webhook: {str(e)}", exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.route("/webhook/zapi", methods=["POST"])
def webhook_zapi():
    """Webhook para mensagens recebidas pela Z-API"""
    try:
        payload = request.get_json(silent=True) or {}

        logger.info("Webhook Z-API recebido:")
        logger.info(json.dumps(payload, ensure_ascii=False)[:3000])

        # Alguns eventos da Z-API vêm com fromMe no topo.
        # Outros podem vir dentro de "data".
        data_field = payload.get("data", {})
        if not isinstance(data_field, dict):
            data_field = {}

        from_me = (
            payload.get("fromMe") is True
            or data_field.get("fromMe") is True
            or payload.get("fromMe") == "true"
            or data_field.get("fromMe") == "true"
        )

        if from_me:
            return jsonify({
                "status": "ignored",
                "reason": "message_from_bot"
            }), 200

        phone = (
            payload.get("phone")
            or payload.get("from")
            or payload.get("sender")
            or payload.get("participantPhone")
            or data_field.get("phone")
            or data_field.get("from")
            or data_field.get("sender")
            or ""
        )

        phone = str(phone or "")
        phone = phone.replace("@c.us", "").replace("@g.us", "")
        phone = re.sub(r"\D", "", phone)

        message = ""

        text_obj = payload.get("text") or data_field.get("text")
        if isinstance(text_obj, dict):
            message = text_obj.get("message") or text_obj.get("body") or ""

        if not message:
            message = (
                payload.get("message")
                or payload.get("body")
                or payload.get("textMessage")
                or data_field.get("message")
                or data_field.get("body")
                or data_field.get("textMessage")
                or ""
            )

        message = str(message or "").strip()

        if not phone:
            return jsonify({
                "status": "ignored",
                "reason": "missing_phone"
            }), 200

        if not message:
            return jsonify({
                "status": "ignored",
                "reason": "empty_message"
            }), 200

        logger.info(f"Mensagem Z-API de {phone}: {message[:100]}...")

        # Salvar mensagem do usuário no portal mesmo com atendimento humano.
        save_message_mongo(phone, "user", message)

        # Assumido pelo portal: nenhuma resposta automatica (nem fora do horario).
        # O retorno 200 confirma recebimento do webhook sem acionar o BotHandler.
        if get_attendance_mode(phone) == 'human':
            logger.info('Webhook recebido em modo HUMANO, bot ignorado: %s', phone)
            return jsonify({
                'status': 'human_mode',
                'state': 'atendente_ativo',
                'should_reply': False
            }), 200

        if conversation_flow.get_conversation_state(phone) == ConversationState.ATENDENTE_ATIVO:
            conversation_flow.reset_conversation(phone)

        # Verificar se o bot está dentro do horário de atuação
        bot_active, schedule_info = is_bot_active_now()

        if not bot_active:
            logger.info(
                f"Bot fora do horário de atuação para {phone}. "
                f"Motivo: {schedule_info.get('reason')}"
            )

            save_conversation_to_db(
                phone=phone,
                message=message,
                response="Mensagem aguardando atendimento humano",
                message_type="user",
                needs_human=True
            )

            schedule = schedule_info.get("schedule", {})
            should_send_auto_message = schedule.get("sendAutoMessageWhenInactive", False)
            inactive_message = schedule.get(
                "inactiveMessage",
                "No momento, seu atendimento será realizado por um analista humano."
            )

            if should_send_auto_message:
                send_whatsapp_message(phone, inactive_message, automated=True)
                save_message_mongo(phone, "bot", inactive_message)

            return jsonify({
                "status": "human_attendance_period",
                "state": "aguardando_atendente",
                "message": "Bot fora do horário de atuação. Conversa direcionada para atendimento humano.",
                "should_reply": should_send_auto_message
            }), 200

        result = bot_handler.process_message(phone, message)

        if (
            isinstance(result, dict)
            and result.get("state") == "aguardando_atendente"
        ):
            save_conversation_to_db(
                phone=phone,
                message=message,
                response=result.get("response", ""),
                message_type="bot",
                needs_human=True
            )
            # Registra a mensagem de transferencia antes de pausar o bot,
            # pois depois disso o historico automatico e bloqueado.
            if result.get("response"):
                save_message_mongo(phone, "bot", result["response"])
            motivo = ("cotacao_requer_analise"
                      if result.get("status") == "quotation_requires_agent"
                      else "cliente_solicitou")
            ativar_modo_humano_por_whatsapp(phone, motivo)
            result["bot_paused"] = True

        logger.info(f"result zapi: {result}")

        if (isinstance(result, dict) and "response" in result
                and get_attendance_mode(phone) != 'human'):
            save_message_mongo(phone, "bot", result["response"])

        return jsonify(result), 200

    except Exception as e:
        logger.error(f"Erro no webhook Z-API: {str(e)}", exc_info=True)
        return jsonify({"error": str(e)}), 500

# =========================================================================
# ROTAS LEGADAS DO PORTAL (mantidas para compatibilidade)
# =========================================================================

@app.route('/agent/login', methods=['GET', 'POST'])
def agent_login():
    if request.method == 'POST':
        email = request.form.get('email')
        password = request.form.get('password')
        agent = authenticate_agent(email, password)
        if agent:
            session['agent_email'] = agent.get('email', email)
            session['agent_name'] = agent.get('name', email.split('@')[0])
            session['agent_role'] = agent.get('role', 'agent')
            return redirect('/portal')
    return redirect('/portal')


@app.route('/agent/logout')
def agent_logout():
    session.clear()
    return redirect('/portal')


@app.route('/agent/send-message', methods=['POST'])
def agent_send_message():
    if 'agent_email' not in session:
        return jsonify({"error": "Não autenticado"}), 401

    try:
        phone = request.form.get('phone')
        message = request.form.get('message')

        if not phone or not message:
            return jsonify({"error": "Telefone e mensagem são obrigatórios"}), 400

        success = send_whatsapp_message(phone, message)

        if success:
            save_conversation_to_db(phone, "", message, 'human', session['agent_email'])
            return jsonify({"success": True, "message": "Mensagem enviada com sucesso"})
        else:
            return jsonify({"success": False, "message": f"Erro ao enviar via {WHATSAPP_PROVIDER}"}), 500

    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/agent/complete-quotation', methods=['POST'])
def agent_complete_quotation():
    if 'agent_email' not in session:
        return jsonify({"error": "Não autenticado"}), 401

    try:
        phone = request.form.get('phone')
        client = get_client_data_from_db(phone)
        if not client:
            return jsonify({"error": "Cliente não encontrado"}), 404

        save_quotation_to_db(phone, client.get('data', {}), '', 'completed', 'human', session['agent_email'])

        completion_message = "*Cotação finalizada por nosso especialista!*\n\nSua proposta personalizada foi processada e será enviada em breve.\n\nObrigado por escolher a Equinos Seguros!"
        send_whatsapp_message(phone, completion_message)
        save_conversation_to_db(phone, "", completion_message, 'human', session['agent_email'])

        return jsonify({"success": True, "message": "Cotação finalizada com sucesso"})

    except Exception as e:
        return jsonify({"error": str(e)}), 500


# =========================================================================
# SERVIR FRONT-END REACT
# =========================================================================

@app.route('/portal')
@app.route('/portal/')
@app.route('/portal/<path:path>')
def serve_portal(path=''):
    """Serve o front-end React"""
    static_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'web', 'client', 'dist')
    if path and os.path.exists(os.path.join(static_dir, path)):
        return send_from_directory(static_dir, path)
    return send_from_directory(static_dir, 'index.html')


@app.route('/')
def home():
    agents_info = parse_agents_from_env()
    return jsonify({
        "status": "online",
        "service": "Bot Cotacao Seguros - Nova Versão com FAQ",
        "version": "5.0.0",
        "timestamp": str(datetime.utcnow()),
        "mongodb_connected": mongodb_connected,
        "ultramsg_instance": ULTRAMSG_INSTANCE_ID,
        "agents_configured": len(agents_info),
        "portal_url": "/portal",
        "features": [
            "Bot inteligente com FAQ de 21 temas",
            "Automação SwissRe para cotações",
            "Portal React moderno para agentes",
            "Dashboard completo bot vs humano",
            "API REST para front-end",
            "MongoDB integrado" if mongodb_connected else "MongoDB desabilitado"
        ]
    })


# =========================================================================
# INICIALIZAÇÃO
# =========================================================================

logger.info("Iniciando aplicação...")
init_mongodb()

if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5005))
    logger.info(f"Iniciando na porta {port}")
    logger.info(f"MongoDB: {'Conectado' if mongodb_connected else 'Desconectado'}")
    logger.info(f"Agentes configurados: {len(parse_agents_from_env())}")
    logger.info(f"Portal disponível em: http://localhost:{port}/portal")
    app.run(host='0.0.0.0', port=port, debug=False, threaded=True)
