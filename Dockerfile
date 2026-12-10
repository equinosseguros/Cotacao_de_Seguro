FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Sem porta: o bot lê a fila da FuturaNext e responde pela API do WhatsApp FuturaNext.
CMD ["python", "main.py"]
