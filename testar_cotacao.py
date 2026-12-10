# -*- coding: utf-8 -*-
"""
Teste manual de cotacao.

Modo 1 - direto na SwissRe (sem WhatsApp):
    python testar_cotacao.py direto

    Chama SwissReAutomation.generate_quotation_pdf com os dados abaixo.
    ATENCAO: gera uma cotacao REAL na SwissRe (usa CLIENT_ID/CLIENT_SECRET
    e OPENAI_API_KEY do .env) e grava o PDF no banco da FuturaNext.

Modo 2 - simulando o WhatsApp (fluxo completo do bot):
    1) Deixe o bot rodando:        python main.py
    2) Em outro terminal:          python testar_cotacao.py fila 5511999999999

    Coloca na fila da FuturaNext (cotacao.inbound_events), como o webhook
    faria, as mensagens que um cliente mandaria ("1" -> dados -> "1" para
    confirmar). Use o SEU numero: o bot vai responder de verdade nesse
    WhatsApp e a conversa aparece no portal FuturaNext.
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


def conectar():
    from app.futuranext import config, store
    from app.futuranext.database import Database

    cfg = config.load()
    database = Database(cfg.database_url, cfg.tenant_id, 1)
    database.open()
    return store.configure(database)


def testar_direto():
    conectar()
    from app.bot.swissre_automation import SwissReAutomation

    resultado = SwissReAutomation.generate_quotation_pdf(dict(DADOS))
    print(json.dumps(resultado, ensure_ascii=False, indent=2, default=str))


def testar_fila(phone):
    import uuid

    loja = conectar()

    def enviar(texto, espera):
        print(f">>> {texto!r}")
        loja.enqueue_inbound(uuid.uuid4(), phone, texto, None)
        time.sleep(espera)

    enviar("1", 8)               # menu -> cotacao
    enviar(MENSAGEM_DADOS, 20)   # deve chegar no RESUMO DOS DADOS
    enviar("1", 0)               # confirma -> processa cotacao (acompanhe no log do bot)
    print("Mensagens na fila. Acompanhe as respostas no WhatsApp e no portal.")


if __name__ == "__main__":
    modo = sys.argv[1] if len(sys.argv) > 1 else "direto"
    if modo in ("fila", "webhook"):
        if len(sys.argv) < 3 or not sys.argv[2].isdigit():
            sys.exit("Uso: python testar_cotacao.py fila 55DDDNUMERO")
        testar_fila(sys.argv[2])
    else:
        testar_direto()
