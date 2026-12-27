FROM python:3.12-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1
COPY requirements-web.txt .
RUN pip install --no-cache-dir -r requirements-web.txt
COPY app ./app
COPY models ./models
RUN useradd --create-home eventlens && mkdir -p /app/data && chown eventlens /app/data
ENV EVENTLENS_DATA_DIR=/app/data
USER eventlens
CMD ["sh","-c","exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --workers 1 --no-access-log"]
