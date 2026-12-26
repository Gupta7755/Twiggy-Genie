FROM python:3.13-slim
WORKDIR /srv
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
COPY data ./data

RUN useradd --system twiggy
USER twiggy

# Loads the dataset (safe to repeat), then starts one server.
# --forwarded-allow-ips trusts the host's proxy for the visitor's address.
CMD ["sh", "-c", "python -m app.seed && exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --workers 1 --no-access-log --proxy-headers --forwarded-allow-ips='*'"]
