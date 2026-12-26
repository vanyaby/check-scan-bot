FROM python:3.12-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 OMP_THREAD_LIMIT=1 \
    DATA_DIR=/app/data TESSDATA_PREFIX=/usr/share/tesseract-ocr/5/tessdata
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates libstdc++6 libgomp1 tesseract-ocr-rus tesseract-ocr-eng \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt ./
RUN python -m pip install --no-cache-dir --only-binary=:all: -r requirements.txt
COPY bot.py bot_menu.py receipt_fields.py server_ocr.py server_fields.py migration.py test_bothost.py ./
RUN python server_ocr.py --check && python -m unittest -q test_bothost >/dev/null
CMD ["python", "-u", "bot.py"]
