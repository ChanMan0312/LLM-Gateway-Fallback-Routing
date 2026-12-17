FROM python:3.12-slim
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
COPY mock_provider ./mock_provider
RUN useradd -m gateway && mkdir -p /srv/spill && chown gateway /srv/spill
USER gateway
EXPOSE 8000
# One worker keeps the in-process event queue simple. Scale with replicas, or add --workers N
# (each worker then has its own queue and batch writer, which is fine).
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--timeout-keep-alive", "75"]
