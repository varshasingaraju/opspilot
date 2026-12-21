# One image for all ShopLite services. SERVICE_NAME picks which one runs,
# e.g. SERVICE_NAME=payments starts app/payments.py.
FROM python:3.12-slim

WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
ENV PYTHONUNBUFFERED=1 DATA_DIR=/data

CMD ["sh", "-c", "exec uvicorn app.${SERVICE_NAME}:app --host 0.0.0.0 --port 8000 --no-access-log"]
