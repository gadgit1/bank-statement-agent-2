FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /app
COPY requirements.txt requirements.lock ./
RUN pip install -r requirements.txt -c requirements.lock && useradd --uid 10001 --create-home agent
COPY bank_agent bank_agent
COPY scripts scripts
COPY data data
COPY tests/data tests/data
COPY scenarios.yaml .
COPY certs certs
RUN mkdir -p /app/var && chown -R agent:agent /app
USER agent
EXPOSE 8000
HEALTHCHECK --interval=10s --timeout=3s --start-period=10s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=2)"
CMD ["python", "-m", "uvicorn", "bank_agent.api:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
