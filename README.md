# RPA Cotação de Seguro - Nova Versão 5.0

Bot de cotação de seguros para equinos via WhatsApp com portal de agentes moderno.

## Integração FuturaNext (30/11/2026)

O bot roda nesta máquina, mas **não usa mais MongoDB, Z-API, UltraMsg nem Flask**:

- **Banco de dados:** PostgreSQL da FuturaNext, schema `cotacao` (papel `cotacao_app`, isolado por
  empresa). Conversas, cotações, PDFs, FAQ, horário do bot, regras SwissRe e o estado de cada
  conversa ficam lá, o mesmo banco usado pelo portal de agentes.
- **WhatsApp:** número conectado no portal FuturaNext (Ferramentas > WhatsApp). O bot envia pela API
  `https://api.futuranext.com.br/whatsapp` com a chave `wp_...` da Equinos.
- **Mensagens recebidas:** o webhook do WhatsApp FuturaNext aponta para o servidor FuturaNext
  (`https://api.futuranext.com.br/cotacao/webhooks/whatsapp`), que guarda cada mensagem na fila
  `cotacao.inbound_events`. Este bot lê a fila; não precisa de túnel (cloudflared) nem porta aberta.
  Se o computador ficar desligado, as mensagens esperam na fila e são respondidas quando o bot voltar.
- **Portal de agentes:** `https://futuranext.com.br/portal/cotacao-seguros` (login e MFA da FuturaNext).
  A pasta `web/` (portal antigo) não é mais usada.

```
python main.py --verificar   # testa banco, licença e WhatsApp
python main.py               # inicia o bot (Ctrl+C para parar)
python teste.py 55DDDNUMERO  # envia uma mensagem de teste
python testar_cotacao.py fila 55DDDNUMERO  # simula um cliente pedindo cotação (bot rodando)
```

Configuração: copie `.env.example` para `.env`. Só **um** bot pode ler a fila por vez; o worker do
servidor FuturaNext fica desligado enquanto o bot roda aqui.

## Estrutura do Projeto

```
main.py                         # Inicia o bot (ou --verificar)
app/futuranext/
    config.py                   # Leitura do .env (FUTURANEXT_*)
    database.py                 # Pool PostgreSQL (RLS por empresa)
    store.py                    # Tabelas cotacao.* (mensagens, cotações, PDFs, FAQ, sessões, fila)
    whatsapp.py                 # API WhatsApp FuturaNext (texto e PDF)
    worker.py                   # Lê a fila e aplica o fluxo do antigo webhook /webhook/zapi
app/bot/
    bot_handler.py, conversation_flow.py, data_extractor.py, swissre_automation.py ...
    faq_repository.py, bot_schedule_repository.py, swissre_rules_repository.py, pdf_storage.py
                                # agora gravam no PostgreSQL da FuturaNext
certs/supabase-ca.crt           # Certificado do banco (TLS verificado)
```

## Fluxo de Conversação

### Menu Principal
1. **Cotação de seguro para cavalo** → Inicia coleta de dados
2. **Como funciona o seguro** → FAQ sobre cotação e contratação
3. **Qual valor do seguro** → FAQ sobre preço e valor

### FAQ Inteligente
O bot reconhece automaticamente 21 temas por palavras-chave:
- Sobre a empresa, SUSEP, localização
- Cotação, preço, vigência
- Coberturas (vida, reprodutiva, esportiva, prenhez, etc.)
- Roubo/furto, sinistro, transporte
- E mais...

### Dados para Cotação (sem e-mail)
- Nome do Solicitante
- Nome do Animal
- Valor do Animal (R$)
- Raça
- Data de Nascimento
- Sexo (inteiro/castrado/fêmea)
- Utilização
- UF (Estado)

## Instalação

```bash
pip install -r requirements.txt
python main.py --verificar
python main.py
```
