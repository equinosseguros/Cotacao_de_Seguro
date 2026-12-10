# -*- coding: utf-8 -*-
"""Bot de Cotação de Seguros da Equinos, rodando nesta máquina e integrado à FuturaNext.

    python main.py              inicia o bot (Ctrl+C para parar)
    python main.py --verificar  testa banco, licença e WhatsApp sem processar mensagens

Como funciona:
- O cliente manda mensagem para o número conectado em Ferramentas > WhatsApp (portal FuturaNext).
- O webhook da FuturaNext grava a mensagem na fila `cotacao.inbound_events` (servidor FuturaNext).
- Este bot lê a fila, roda o fluxo de conversa/cotação SwissRe e responde pela API do WhatsApp
  FuturaNext (chave wp_...). Conversas, cotações, PDFs, FAQ, horário e regras ficam no banco da
  FuturaNext (schema cotacao), o mesmo que o portal de agentes /portal/cotacao-seguros usa.

Não há mais MongoDB, Z-API, UltraMsg nem servidor Flask: o portal de agentes agora é o da FuturaNext.
"""
import logging
import sys

from app.futuranext import config


def main() -> int:
    # Respostas do bot têm emojis; o console/arquivo do Windows (cp1252) não os aceita.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8', errors='replace')
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s: %(message)s')
    for noisy in ('httpx', 'httpcore', 'psycopg.pool', 'openai'):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    try:
        cfg = config.load()
    except config.ConfigError as error:
        print(f'Configuração inválida: {error}. Veja o .env.example.')
        return 2

    from app.futuranext import worker
    if '--verificar' in sys.argv[1:]:
        return 0 if worker.verify(cfg) else 1
    worker.run(cfg)
    return 0


if __name__ == '__main__':
    sys.exit(main())
