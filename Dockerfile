FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN apt-get update && apt-get install -y --no-install-recommends ghostscript && rm -rf /var/lib/apt/lists/* && pip install --no-cache-dir -r requirements.txt && useradd --create-home appuser
COPY app.py .
COPY static ./static
USER appuser
EXPOSE 8000
ENV PFO_WORKERS=2 PFO_SLOTS=1
CMD ["sh", "-c", "exec uvicorn app:app --host 0.0.0.0 --port 8000 --workers $PFO_WORKERS --timeout-keep-alive 5"]
