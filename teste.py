# -*- coding: utf-8 -*-
"""Envia uma mensagem de teste pelo WhatsApp FuturaNext usando a chave e a conexão do .env.

    python teste.py 55DDDNUMERO
"""
import sys

from app.futuranext import config
from app.futuranext.whatsapp import WhatsAppClient, WhatsAppError

if len(sys.argv) < 2:
    sys.exit('Uso: python teste.py 55DDDNUMERO')
cfg = config.load()
client = WhatsAppClient(cfg.whatsapp_api_url, cfg.whatsapp_api_key, cfg.whatsapp_instance_id)
try:
    print('Aceita pela fila:', client.send_text(sys.argv[1], 'Olá! Mensagem de teste do bot da Equinos.'))
except WhatsAppError as error:
    print('Falhou:', error.code)
finally:
    client.close()
