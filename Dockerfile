FROM python:3.12-slim
# EXTRAS=dev (padrão) | dev,convert3d (conversão de modelos 3D: serviço fh2mig-3d do docker compose)
ARG EXTRAS=dev
WORKDIR /app
COPY pyproject.toml ./
COPY src ./src
RUN pip install --no-cache-dir -e ".[${EXTRAS}]"
COPY tests ./tests
ENTRYPOINT ["fh2mig"]
