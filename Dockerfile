# One Dockerfile, one image per service:
#   docker build --build-arg SERVICE=orchestrator .
# Each image contains only its own packages: the AI provider's SDK exists in the
# llm_gateway image and nowhere else; LangGraph and A2A only in the agents' images.
#
# In production, pin the base image by digest (python:3.13-slim@sha256:...), so that
# nobody can change what you build on.

FROM python:3.13-slim AS build
ARG SERVICE
COPY services/${SERVICE}/requirements.txt services/${SERVICE}/
RUN python -m venv /venv
# --require-hashes: if a package on PyPI is not byte for byte the one we tested, stop.
RUN /venv/bin/pip install --no-cache-dir --require-hashes -r services/${SERVICE}/requirements.txt

FROM python:3.13-slim
ARG SERVICE
ENV SERVICE=${SERVICE} PATH=/venv/bin:$PATH PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    OTEL_INSTRUMENTATION_A2A_SDK_ENABLED=false
COPY --from=build /venv /venv
WORKDIR /app
COPY common common
COPY agents agents
COPY services/__init__.py services/
COPY services/${SERVICE} services/${SERVICE}
# A number and not a name, so that Kubernetes can check that it is not root.
USER 10001:10001
EXPOSE 8080
HEALTHCHECK --interval=5s --timeout=3s --start-period=30s --retries=10 \
  CMD ["python", "-c", "import urllib.request as r; r.urlopen('http://127.0.0.1:8080/readyz')"]
CMD ["python", "-m", "common.run"]
