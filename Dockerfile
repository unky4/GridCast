# Explicit patch and distribution; update deliberately with dependency locks.
FROM python:3.12.12-slim-bookworm AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1
RUN groupadd --gid 10001 gridcast && useradd --uid 10001 --gid gridcast --create-home gridcast
WORKDIR /app

FROM runtime AS jobs
COPY requirements/base.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt
COPY pyproject.toml README.md alembic.ini ./
COPY src ./src
COPY migrations ./migrations
COPY docker/fixture-bootstrap.sh /app/docker/fixture-bootstrap.sh
COPY docker/fixture-history.py /app/docker/fixture-history.py
# Install package metadata without dependency resolution or a build-isolation download.
RUN pip install --no-cache-dir setuptools==84.2.1 wheel==0.48.0 && pip install --no-cache-dir --no-deps --no-build-isolation .
USER gridcast
ENTRYPOINT ["python", "-m", "gridcast"]
CMD ["--help"]

FROM runtime AS dashboard
COPY dashboard/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt
COPY dashboard ./dashboard
USER gridcast
EXPOSE 8501
CMD ["streamlit", "run", "dashboard/app.py", "--server.address=0.0.0.0", "--server.port=8501", "--server.headless=true", "--browser.gatherUsageStats=false"]

# Last target is the default: Render builds the API from repository root.
FROM runtime AS api
COPY requirements/api.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt
COPY src ./src
ENV PYTHONPATH=/app/src
COPY docker/start-api.sh /app/start-api.sh
USER gridcast
EXPOSE 8000
CMD ["sh", "/app/start-api.sh"]
