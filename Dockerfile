# EverDraft web app, containerized.
#
#   docker build -t everdraft .
#   docker run --rm -p 5004:5099 -e EVERDRAFT_TLS=0 -e LUMEN_API_KEY=... \
#       -v "$PWD/documents:/app/documents" everdraft
#
# Usually started by the `deployments` fleet (../deployments), which mounts
# documents/ + users.csv and forwards the keys. Neither user documents nor
# secrets are baked in (see .dockerignore): the image carries only code,
# prompts, and config. EVERDRAFT_TLS=0 serves plain HTTP (Traefik terminates TLS).
FROM python:3.12-slim

ENV EVERDRAFT_HOST=0.0.0.0 \
    EVERDRAFT_PORT=5099 \
    EVERDRAFT_TLS=0 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY . .

EXPOSE 5099

# server.py binds EVERDRAFT_HOST:EVERDRAFT_PORT; EVERDRAFT_TLS=0 serves plain HTTP
# (for running behind Traefik). See README.md.
CMD ["python", "server.py"]
