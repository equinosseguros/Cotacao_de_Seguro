"""Diagnóstico somente leitura dos KPIs e da lista de conversas."""
import os
from dotenv import load_dotenv
from pymongo import MongoClient
from app.bot.portal_reporting import build_portal_reporting

load_dotenv()
uri = os.getenv('MONGO_URI')
if not uri:
    raise SystemExit('ERRO: MONGO_URI não foi definida no .env')

client = MongoClient(uri, serverSelectionTimeoutMS=10000)
db = client[os.getenv('DB_NAME', 'equinos_seguros')]
client.admin.command('ping')
report = build_portal_reporting(db)
print('--- Documentos por collection ---')
for name in ('clients', 'messages', 'conversations', 'quotations'):
    print(f'{name:17}: {db[name].count_documents({})}')
print('\n--- Indicadores por telefones únicos (exceto cotações) ---')
for key, value in report['stats'].items():
    print(f'{key:25}: {value}')
print('\n--- Conversas por status ---')
for status in ('waiting', 'human', 'bot', 'new'):
    print(f'{status:10}: {sum(c["status"] == status for c in report["conversations"])}')
print('\nObservação: participação do bot e do humano pode se sobrepor; não some esses KPIs.')
