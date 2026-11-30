FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=Asia/Shanghai \
    CONFIG=/config/config.yaml \
    STATE=/data/state.db

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY *.py ./

HEALTHCHECK --interval=60s --timeout=10s --start-period=20s --retries=3 \
    CMD python -c "import os,sqlite3,sys; p=os.environ.get('STATE','/data/state.db'); sys.exit(0 if os.path.exists(p) else 1)"

CMD ["python", "main.py"]
