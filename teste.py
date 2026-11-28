import uuid, httpx

API = "https://api.futuranext.com.br/whatsapp"
CHAVE = 'wp_X-BTwlRMxNUsEniJsOTqfItl81NXvUxMoEAMnDkzvuI'
INSTANCIA = "585fc88e-6b66-4e20-b38e-ecc28e8f36d3"

resposta = httpx.post(f"{API}/api/v1/messages/send",
    headers={"Authorization": f"Bearer {CHAVE}"},
    json={"instance_id": INSTANCIA, "phone": "5519988118043",
          "message": "Olá! Sua mensagem chegou.", "idempotency_key": str(uuid.uuid4())})
print(resposta.status_code, resposta.json())