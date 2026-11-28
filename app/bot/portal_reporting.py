# -*- coding: utf-8 -*-
"""Métricas e resumos de conversas baseados em telefones únicos.

Compatível com registros legados das collections messages, conversations,
clients e quotations do portal Equinos. Não altera o MongoDB.
Observação: otimizar com aggregation/paginação quando o volume crescer.
"""
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import re

TZ_SP = ZoneInfo('America/Sao_Paulo')


def _utc_datetime(value):
    if not isinstance(value, datetime):
        return None
    # No código legado, timestamps do main.py foram salvos como datetime.utcnow().
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _iso_sp(value):
    dt = _utc_datetime(value)
    return dt.astimezone(TZ_SP).isoformat() if dt else None


def _phone(value):
    p = re.sub(r'\D', '', str(value or ''))
    return p if len(p) >= 10 else ''


def _display_phone(phone):
    if phone.startswith('55') and len(phone) == 13:
        return f'+55 ({phone[2:4]}) {phone[4:9]}-{phone[9:]}'
    if phone.startswith('55') and len(phone) == 12:
        return f'+55 ({phone[2:4]}) {phone[4:8]}-{phone[8:]}'
    return phone


def _new_summary(phone):
    return {
        'phone': phone,
        'phone_display': _display_phone(phone),
        'name': '',
        'last_message': '',
        'last_timestamp': None,
        'message_count': 0,
        'has_bot_response': False,
        'has_human_response': False,
        'needs_human': False,
        'quotation_completed': False,
        'has_message_today': False,
        'status': 'new',
        'attendance_mode': 'bot',
        '_mode_updated_at': None,
        '_last_ts': None,
        '_last_pending': None,
        '_last_human': None,
    }


def build_portal_reporting(db):
    """Retorna {'stats': {...}, 'conversations': [...]}."""
    chats = defaultdict(lambda: None)

    def get(phone):
        normalized = _phone(phone)
        if not normalized:
            return None
        if chats[normalized] is None:
            chats[normalized] = _new_summary(normalized)
        return chats[normalized]

    now = datetime.now(TZ_SP)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    start_today_utc = midnight.astimezone(timezone.utc)
    end_today_utc = (midnight + timedelta(days=1)).astimezone(timezone.utc)

    # Mensagens reais: fonte para lista de chats e participação bot/humano.
    cursor = db.messages.find({}, {
        'phone_number': 1, 'sender': 1, 'message': 1, 'timestamp': 1
    }).sort([('timestamp', 1), ('_id', 1)])

    for m in cursor:
        c = get(m.get('phone_number'))
        if c is None:
            continue
        c['message_count'] += 1
        timestamp = _utc_datetime(m.get('timestamp'))
        if timestamp and (c['_last_ts'] is None or timestamp >= c['_last_ts']):
            c['_last_ts'] = timestamp
            c['last_timestamp'] = _iso_sp(m.get('timestamp'))
            c['last_message'] = str(m.get('message') or '')
        if timestamp and start_today_utc <= timestamp < end_today_utc:
            c['has_message_today'] = True
        sender = str(m.get('sender') or '').lower()
        if sender == 'bot':
            c['has_bot_response'] = True
        if sender in ('agent', 'human'):
            c['has_human_response'] = True
            if timestamp and (c['_last_human'] is None or timestamp > c['_last_human']):
                c['_last_human'] = timestamp

    # Histórico legado de eventos: comparar última transferência com último atendimento.
    events = db.conversations.find({}, {
        'phone': 1, 'phone_number': 1, 'needs_human': 1,
        'message_type': 1, 'timestamp': 1, 'updated_at': 1,
        'response': 1, 'message': 1,
    })
    for e in events:
        c = get(e.get('phone') or e.get('phone_number'))
        if c is None:
            continue
        ts = _utc_datetime(e.get('timestamp') or e.get('updated_at'))
        typ = e.get('message_type')
        if typ == 'bot':
            c['has_bot_response'] = True
        if typ == 'human':
            c['has_human_response'] = True
            if ts and (c['_last_human'] is None or ts > c['_last_human']):
                c['_last_human'] = ts
        if e.get('needs_human') is True:
            if ts and (c['_last_pending'] is None or ts > c['_last_pending']):
                c['_last_pending'] = ts
        if ts and start_today_utc <= ts < end_today_utc:
            c['has_message_today'] = True
        if ts and (c['_last_ts'] is None or ts > c['_last_ts']):
            c['_last_ts'] = ts
            c['last_timestamp'] = _iso_sp(ts)
            c['last_message'] = str(e.get('response') or e.get('message') or '')

    # Dados opcionais do cliente para cabeçalho/listagem.
    for client in db.clients.find({}, {'phone': 1, 'data': 1, 'name': 1}):
        c = get(client.get('phone'))
        if c:
            d = client.get('data') or {}
            if not isinstance(d, dict):
                d = {}
            c['name'] = str(client.get('name') or d.get('nome_solicitante') or d.get('nome') or '')

    quotes_completed = 0
    quotes_bot = 0
    quotes_human = 0
    quotes_failed = 0
    for q in db.quotations.find({}, {'phone': 1, 'status': 1, 'completed_by': 1}):
        c = get(q.get('phone'))
        status = str(q.get('status') or '').lower()
        by = str(q.get('completed_by') or '').lower()
        if status == 'completed':
            quotes_completed += 1
            if c:
                c['quotation_completed'] = True
            if by == 'bot':
                quotes_bot += 1
            elif by == 'human':
                quotes_human += 1
        elif status == 'failed':
            quotes_failed += 1

    # Modo manual por telefone (persistente): nao confundir com historico
    # de mensagens. Quem assume o chat nao conta como 'respondeu' ate enviar.
    for item in db.attendance_modes.find({}, {'mode': 1, 'updated_at': 1, 'source': 1}):
        c = get(item.get('_id'))
        if c is not None:
            c['attendance_mode'] = 'human' if item.get('mode') == 'human' else 'bot'
            c['_mode_updated_at'] = _utc_datetime(item.get('updated_at'))
            c['_mode_source'] = item.get('source')

    out = []
    for c in chats.values():
        if c is None:
            continue
        pending = c['_last_pending']
        human = c['_last_human']
        # Critério explícito: pendente se transferência é posterior a última resposta humana.
        c['needs_human'] = bool(pending and (not human or pending > human))
        # Assumido manualmente: nao e mais "aguardando".
        if c['attendance_mode'] == 'human':
            mode_at = c['_mode_updated_at']
            # Pausado pelo proprio cliente no WhatsApp: continua "aguardando"
            # ate algum agente responder depois do pedido.
            c['needs_human'] = bool(
                c.get('_mode_source') == 'whatsapp'
                and (not human or (mode_at and human < mode_at))
            )
        elif c['_mode_updated_at'] and pending and c['_mode_updated_at'] >= pending:
            # Ao devolver ao bot, eventos antigos de espera nao persistem.
            c['needs_human'] = False
        c['status'] = (
            'human' if c['attendance_mode'] == 'human' else
            'waiting' if c['needs_human'] else
            'human' if c['has_human_response'] else
            'bot' if c['has_bot_response'] else
            'new'
        )
        for k in ('_last_ts', '_last_pending', '_last_human', '_mode_updated_at', '_mode_source'):
            c.pop(k, None)
        out.append(c)

    out.sort(key=lambda c: c['last_timestamp'] or '', reverse=True)
    stats = {
        'total_clients': len(out),
        'bot_handled': sum(1 for c in out if c['has_bot_response']),
        'human_handled': sum(1 for c in out if c['has_human_response']),
        'human_needed': sum(1 for c in out if c['needs_human']),
        'quotations_completed': quotes_completed,
        'quotations_by_bot': quotes_bot,
        'quotations_by_human': quotes_human,
        'quotations_failed': quotes_failed,
        'today_conversations': sum(1 for c in out if c['has_message_today']),
    }
    return {'stats': stats, 'conversations': out}
