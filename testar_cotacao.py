# -*- coding: utf-8 -*-
"""
Teste manual de cotacao.

Modo 1 - direto na SwissRe (sem WhatsApp, sem Flask):
    python testar_cotacao.py direto

    Chama SwissReAutomation.generate_quotation_pdf com os dados abaixo.
    ATENCAO: gera uma cotacao REAL na SwissRe (usa CLIENT_ID/CLIENT_SECRET
    e OPENAI_API_KEY do .env).

Modo 2 - simulando o WhatsApp (fluxo completo do bot):
    1) Suba o servidor:            python main.py
    2) Em outro terminal:          python testar_cotacao.py webhook 5511999999999

    Envia ao webhook local as mensagens que um cliente mandaria
    ("1" -> dados -> "1" para confirmar). Use o SEU numero: o bot vai
    responder de verdade nesse WhatsApp. Variaveis opcionais:
      BOT_URL=http://localhost:5005   WEBHOOK=zapi|ultramsg
"""
import os
import sys
import json
import time

DADOS = {
    "nome_solicitante": "Luiza Vitória Greca",
    "nome_animal": "Serena",
    "valor_animal": "23000",
    "raca": "SRD",
    "data_nascimento": "09/11/2024",
    "sexo": "fêmea",
    "utilizacao": "Exposição",
    "uf": "SC",
}

MENSAGEM_DADOS = (
    "Nome: Luiza Vitória Greca\n"
    "Nome do animal: Serena\n"
    "Valor: R$ 23000\n"
    "Raça: SRD\n"
    "Data de nascimento: 09/11/2024\n"
    "Sexo: fêmea\n"
    "Utilização: Exposição\n"
    "UF: SC"
)


def testar_direto():
    from dotenv import load_dotenv
    load_dotenv()
    from app.bot.swissre_automation import SwissReAutomation

    resultado = SwissReAutomation.generate_quotation_pdf(dict(DADOS))
    print(json.dumps(resultado, ensure_ascii=False, indent=2, default=str))


def testar_webhook(phone):
    import requests

    base = os.getenv("BOT_URL", "http://localhost:5005").rstrip("/")
    provider = os.getenv("WEBHOOK", os.getenv("WHATSAPP_PROVIDER", "zapi")).lower()

    def enviar(texto):
        if provider == "zapi":
            url = f"{base}/webhook/zapi"
            payload = {"phone": phone, "fromMe": False, "text": {"message": texto}}
        else:
            url = f"{base}/webhook/ultramsg"
            payload = {"event_type": "message_received",
                       "data": {"from": f"{phone}@c.us", "body": texto}}
        print(f"\n>>> {texto!r}")
        # A confirmacao roda a automacao SwissRe de forma sincrona: timeout longo.
        r = requests.post(url, json=payload, timeout=600)
        corpo = r.json()
        print(f"<<< HTTP {r.status_code} | estado: {corpo.get('state')} | status: {corpo.get('status')}")
        if corpo.get("response"):
            print(corpo["response"])
        return corpo

    enviar("1")               # menu -> cotacao
    enviar(MENSAGEM_DADOS)    # deve chegar no RESUMO DOS DADOS
    time.sleep(1)
    enviar("1")               # confirma -> processa cotacao


if __name__ == "__main__":
    modo = sys.argv[1] if len(sys.argv) > 1 else "direto"
    if modo == "webhook":
        if len(sys.argv) < 3:
            sys.exit("Uso: python testar_cotacao.py webhook 55DDDNUMERO")
        testar_webhook(sys.argv[2])
    else:
        testar_direto()
