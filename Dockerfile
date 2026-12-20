# syntax=docker/dockerfile:1
# Menu Agent image. One container: the FastAPI app on port 8765, including the Twilio
# WebSockets (/stream, /page). Build and run: see README.md. For Azure: --platform linux/amd64.

# ---- Stage 1: install the Python packages into a virtual environment ----
# Debian 12 (bookworm): supported by Microsoft ODBC Driver 18. Python 3.14 is the tested version.
FROM python:3.14-slim-bookworm AS build

ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
# Compilers only here, in case a package has no ready-made wheel; they don't reach the final image.
RUN apt-get update \
 && apt-get install -y --no-install-recommends build-essential unixodbc-dev \
 && rm -rf /var/lib/apt/lists/*
RUN python -m venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH
COPY requirements.txt /tmp/requirements.txt
RUN pip install -r /tmp/requirements.txt


# ---- Stage 2: the image that runs ----
FROM python:3.14-slim-bookworm

# Microsoft ODBC Driver 18 for SQL Server (Fabric). ACCEPT_EULA=Y accepts Microsoft's driver licence, as its install
# instructions require. curl and gnupg are only needed to add the package source and are removed again.
# libgssapi-krb5-2: the driver needs it; it came with curl and the autoremove took it away, so the driver
# could not load on Azure. The ldd line fails the build if any library the driver needs is missing.
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl gnupg \
 && curl -fsSL https://packages.microsoft.com/keys/microsoft.asc \
    | gpg --dearmor -o /usr/share/keyrings/microsoft-prod.gpg \
 && echo "deb [arch=amd64,arm64 signed-by=/usr/share/keyrings/microsoft-prod.gpg] https://packages.microsoft.com/debian/12/prod bookworm main" \
    > /etc/apt/sources.list.d/mssql-release.list \
 && apt-get update \
 && ACCEPT_EULA=Y apt-get install -y --no-install-recommends msodbcsql18 unixodbc libgssapi-krb5-2 \
 && apt-get purge -y curl gnupg \
 && apt-get autoremove -y \
 && rm -rf /var/lib/apt/lists/* \
 && ldd /opt/microsoft/msodbcsql18/lib64/libmsodbcsql-18*.so* | (! grep 'not found')

COPY --from=build /opt/venv /opt/venv

# Data lives outside the image, in /home/data: a volume locally, App Service's persistent /home on Azure.
# /app/data points there, so every existing "data/..." path keeps working.
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    MENU_AGENT_TRACE_DIR=/home/data/runtime-runs

WORKDIR /app
COPY . /app
RUN chmod 0755 /app/docker/entrypoint.sh \
 && ln -s /home/data /app/data \
 && useradd --uid 10001 --no-create-home --home-dir /home/data --shell /usr/sbin/nologin menuagent \
 && mkdir -p /home/data \
 && chown menuagent:menuagent /home/data

USER menuagent
EXPOSE 8765

# /health answers once the app has started (catalogue and search opened); start-up can take a minute.
HEALTHCHECK --interval=30s --timeout=10s --start-period=180s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/health', timeout=8)"

ENTRYPOINT ["/app/docker/entrypoint.sh"]
# One worker: the local SQLite files allow one writer. --proxy-headers: behind Azure's HTTPS front end the app sees
# the public https:// address (Twilio checks it).
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8765", "--workers", "1", \
     "--proxy-headers", "--forwarded-allow-ips", "*"]
