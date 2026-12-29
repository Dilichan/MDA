FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /opt/watchsync
COPY requirements.txt ./requirements.txt
RUN python -m pip install --no-cache-dir -r requirements.txt
COPY app ./app
COPY deploy/runtime.py ./deploy/runtime.py
# SFTP staging is private (0700/0600); those host permissions must not make
# root-owned image source unreadable to its unprivileged runtime account.
RUN chmod -R a+rX app deploy
USER 65532:65532
STOPSIGNAL SIGTERM
HEALTHCHECK --interval=15s --timeout=5s --start-period=30s --retries=3 \
    CMD ["python", "deploy/runtime.py", "health"]
CMD ["python", "-m", "app.main"]
