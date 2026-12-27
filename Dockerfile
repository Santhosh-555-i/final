FROM node:22-alpine AS ui
WORKDIR /ui
COPY frontend/package*.json ./
RUN npm ci
COPY frontend/ .
ENV NEXT_EXPORT=true NEXT_TELEMETRY_DISABLED=1
RUN npm run build

FROM python:3.12-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1
COPY backend/requirements-web.txt .
RUN pip install --no-cache-dir -r requirements-web.txt
COPY backend/app ./app
COPY backend/models ./models
RUN useradd --create-home eventlens && mkdir -p /app/data && chown eventlens /app/data
ENV EVENTLENS_DATA_DIR=/app/data
COPY backend/web.py .
COPY --from=ui /ui/out ./public
USER eventlens
CMD ["sh","-c","exec uvicorn web:app --host 0.0.0.0 --port ${PORT:-8000} --workers 1 --no-access-log"]
