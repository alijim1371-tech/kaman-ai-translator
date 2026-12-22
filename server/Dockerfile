FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/data XDG_CONFIG_HOME=/data/.config
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends curl fonts-noto-core && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir fastapi uvicorn python-multipart PyMuPDF google-genai python-docx reportlab
RUN curl -fsSL https://raw.githubusercontent.com/alijim1371-tech/kaman-ai-translator/main/kaman_core.py -o /app/kaman_core.py
COPY tunnel.py /app/tunnel.py
COPY app.py /app/app.py
COPY translation_providers.py /app/translation_providers.py
RUN mkdir -p /data/uploads /data/exports
EXPOSE 8080
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8080"]
