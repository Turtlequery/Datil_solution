# Web + API en una sola imagen: Flask sirve el frontend compilado y la API desde el mismo dominio.
# Contexto de build: esta carpeta. Los datos viven en PostgreSQL (servicio `db` de docker-compose.yml); ya no hay JSON de datos.
# Imagenes base: UBI 9 minimas de Red Hat (registry.access.redhat.com, sin necesidad de iniciar sesion).
FROM registry.access.redhat.com/ubi9/nodejs-22-minimal:latest AS web
USER 0
WORKDIR /web
COPY frontend/package*.json ./
# --include=optional: los binarios nativos de rolldown (Vite) son dependencias opcionales por plataforma. El 5 dic la capa
# en cache de la Pi quedo sin el de linux-arm64 y el build fallo; cambiar la linea obliga a reinstalar limpio.
RUN npm ci --no-audit --no-fund --include=optional
COPY frontend .
# VITE_API_URL=/ -> la web llama a /api en su propio dominio; VITE_DEMO vacio = sin aviso de pruebas.
ARG VITE_DEMO=1
ENV VITE_API_URL=/ VITE_DEMO=$VITE_DEMO
RUN npm run build

# --- API (sin frontend): lo que usa docker-compose para el servicio `api` y el contenedor de migracion -------------------
FROM registry.access.redhat.com/ubi9/python-312-minimal:latest AS api

ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
USER 0
RUN mkdir -p /app && chown 1001:0 /app
USER 1001
WORKDIR /app

COPY --chown=1001:0 backend/requirements.txt backend/requirements.txt
RUN pip install -r backend/requirements.txt gunicorn

COPY --chown=1001:0 backend backend
COPY --chown=1001:0 seguridad seguridad
COPY --chown=1001:0 database database

# Usuario sin privilegios (1001, el de la imagen base): nunca corre como root.
WORKDIR /app/backend
EXPOSE 8000

# Las sesiones viven en PostgreSQL (tabla sesiones), asi que se puede escalar a varios workers.
# SECRET_KEY es obligatoria: sin ella cada worker generaria una clave distinta.
# 0.0.0.0 es el interior del contenedor (Docker no puede publicar el puerto si escucha solo en 127.0.0.1);
# docker-compose.yml lo publica unicamente en 127.0.0.1 del equipo.
# Un proceso con 4 hilos (2026-12-12): cada proceso pesaba ~96 MB y con 2 la vigilancia de alertas corria dos veces.
CMD ["sh", "-c", ": \"${SECRET_KEY:?defina SECRET_KEY}\"; exec gunicorn --config gunicorn_conf.py --bind 0.0.0.0:8000 --workers 1 --threads 4 --no-control-socket app:app"]

# --- Web + API en una sola imagen (despliegue de produccion: Flask sirve el frontend compilado) ------------------------
FROM api AS full
COPY --from=web --chown=1001:0 /web/dist /app/web
ENV STATIC_DIR=/app/web
