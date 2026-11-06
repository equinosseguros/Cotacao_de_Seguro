# -*- coding: utf-8 -*-
"""Audita e opcionalmente reconcilia cotacoes historicas no portal Equinos.

Uso:
    python recuperar_cotacoes_historicas.py --id 026401134189
    python recuperar_cotacoes_historicas.py --id 026401134189 --apply
    python recuperar_cotacoes_historicas.py
    python recuperar_cotacoes_historicas.py --apply

PADRAO: somente leitura (dry-run). --apply insere apenas cotacoes com
mensagem de sucesso emitida pelo bot E PDF real na collection configurada.
Nao altera/apaga mensagens, clientes ou documentos PDF.
"""
import argparse
import os
import re
from collections import defaultdict
from datetime import datetime, timezone

from dotenv import load_dotenv
from pymongo import MongoClient

SUCCESS_RE = re.compile(
    r"\bCota(?:ç|c)(?:ã|a)o\s*#\s*(\d{5,30})\s+conclu(?:í|i)da\s+com\s+sucesso\b",
    re.IGNORECASE,
)


def clean_phone(phone):
    return re.sub(r"\D", "", str(phone or ""))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--id', dest='cotacao_id', help='Numero exato da cotacao (preserva zero inicial)')
    parser.add_argument('--phone', help='Filtrar telefone do cliente')
    parser.add_argument('--apply', action='store_true', help='Efetivar insercoes; padrao e apenas leitura')
    args = parser.parse_args()
    if args.cotacao_id and not re.fullmatch(r'\d{5,30}', args.cotacao_id):
        parser.error('O --id deve conter 5 a 30 digitos, sem remover zeros iniciais.')

    load_dotenv()
    uri = os.getenv('MONGO_URI')
    db_name = os.getenv('DB_NAME', 'equinos_seguros')
    pdf_name = os.getenv('MONGO_PDF_COLLECTION')
    if not uri or not pdf_name:
        raise SystemExit('ERRO: configure MONGO_URI e MONGO_PDF_COLLECTION no .env')
    if pdf_name in ('quotations', 'messages', 'conversations', 'clients'):
        raise SystemExit('ERRO: MONGO_PDF_COLLECTION parece apontar para uma collection incorreta.')

    client = MongoClient(uri, serverSelectionTimeoutMS=10000)
    try:
        client.admin.command('ping')
        db = client[db_name]
        pdfs = db[pdf_name]
        quotes = db['quotations']
        messages = db['messages']
        print(f'Banco: {db_name} | PDFs: {pdf_name}')
        print(f'Documentos: messages={messages.count_documents({})} | quotations={quotes.count_documents({})} | PDFs={pdfs.count_documents({})}')
        print('Modo:', 'GRAVACAO (--apply)' if args.apply else 'SOMENTE LEITURA (dry-run)')

        query = {'sender': 'bot', 'message': {'$regex': 'Cota', '$options': 'i'}}
        if args.phone:
            query['phone_number'] = clean_phone(args.phone)
        candidates = defaultdict(list)
        for msg in messages.find(query, {'phone_number': 1, 'message': 1, 'timestamp': 1}):
            phone = clean_phone(msg.get('phone_number'))
            if len(phone) < 10:
                continue
            for ident in SUCCESS_RE.findall(str(msg.get('message') or '')):
                if args.cotacao_id and ident != args.cotacao_id:
                    continue
                candidates[ident].append((phone, msg.get('timestamp')))

        if args.cotacao_id and args.cotacao_id not in candidates:
            print(f'ATENCAO: nenhuma mensagem de sucesso do bot encontrada para a cotacao {args.cotacao_id}.')
            print('Sem correspondencia segura, nenhuma gravacao sera realizada.')

        inserted = skipped = no_pdf = conflicts = 0
        for ident, events in sorted(candidates.items()):
            phones = sorted(set(phone for phone, _ in events))
            existing = quotes.find_one({'$or': [{'cotacao_id': ident}, {'quotation_number': ident}]}, {'phone': 1, 'status': 1})
            pdf = pdfs.find_one({'cotacao_id': ident}, {'filename': 1})
            if len(phones) != 1:
                print(f'{ident}: CONFLITO, mais de um telefone no historico; verificar manualmente.')
                conflicts += 1
                continue
            phone = phones[0]
            if existing:
                phone_match = clean_phone(existing.get('phone')) == phone
                print(f'{ident}: JA REGISTRADA | status={existing.get("status")} | PDF={"SIM" if pdf else "NAO"} | telefone_confere={phone_match}')
                if not phone_match:
                    print('    ATENCAO: telefone da cotacao difere do telefone da mensagem; vinculo deve ser revisado.')
                skipped += 1
                continue
            if not pdf:
                print(f'{ident}: PDF NAO LOCALIZADO em {pdf_name}; nenhuma insercao (telefone {phone[-4:]})')
                no_pdf += 1
                continue
            timestamp = min((dt for _, dt in events if isinstance(dt, datetime)), default=None)
            if timestamp is None:
                timestamp = datetime.now(timezone.utc)
            if timestamp.tzinfo is not None:
                timestamp = timestamp.astimezone(timezone.utc).replace(tzinfo=None)
            print(f'{ident}: ELEGIVEL | final do telefone={phone[-4:]} | PDF={pdf.get("filename", "sem nome")}')
            if args.apply:
                doc = {
                    'phone': phone,
                    'cotacao_id': ident,
                    'quotation_number': ident,
                    'client_data': {},  # Nao inventar informacoes historicas.
                    'pdf_path': None,    # PDF fica em collection separada.
                    'pdf_filename': pdf.get('filename'),
                    'status': 'completed',
                    'completed_by': 'bot',
                    'created_at': timestamp,
                    'completed_at': timestamp,
                    'source': 'reconciled_bot_message_and_pdf',
                }
                # Idempotente para execucao sequencial; para concorrencia,
                # recomenda-se indice unico em cotacao_id apos auditar legado.
                res = quotes.update_one(
                    {'cotacao_id': ident},
                    {'$setOnInsert': doc},
                    upsert=True,
                )
                if res.upserted_id:
                    inserted += 1
                    print('    Inserido com sucesso')
                else:
                    skipped += 1
                    print('    Ja existente, sem alteracao')
        print(f'Resumo: identificadores={len(candidates)} | inseridas={inserted} | existentes={skipped} | sem PDF={no_pdf} | conflitos={conflicts}')
        if not args.apply:
            if args.cotacao_id:
                print(f'Para gravar apenas a cotacao verificada: python recuperar_cotacoes_historicas.py --id {args.cotacao_id} --apply')
            elif candidates:
                print('Para gravar uma cotacao verificada: python recuperar_cotacoes_historicas.py --id NUMERO_DA_COTACAO --apply')
    finally:
        client.close()


if __name__ == '__main__':
    main()
