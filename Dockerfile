# One image for the API, the workers and the fake GitHub (different commands).
FROM docker:29-cli AS dockercli
FROM ghcr.io/astral-sh/uv:0.13.12 AS uv

FROM python:3.12-slim
# The Docker CLI lets workers start ReviewPilot's sandbox containers through the
# host's Docker daemon (socket mounted in compose). Only workers use it.
COPY --from=dockercli /usr/local/bin/docker /usr/local/bin/docker
COPY --from=uv /uv /usr/local/bin/uv
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 UV_NO_CACHE=1
WORKDIR /app

# Dependencies first (cached layer): locked third-party packages + the ReviewPilot wheel.
COPY requirements.lock ./
COPY vendor/ ./vendor/
RUN uv pip install --system -r requirements.lock vendor/*.whl

COPY pyproject.toml README.md ./
COPY src/ ./src/
RUN uv pip install --system --no-deps .

RUN useradd --uid 10001 --create-home app
USER app
EXPOSE 8000 9100
CMD ["rpcloud", "api"]
