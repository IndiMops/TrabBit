FROM python:3.12-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements-server.txt .
RUN pip install --no-cache-dir -r requirements-server.txt && mkdir /data && chown 10001:10001 /data
COPY trabbit/*.py trabbit/
COPY trabbit/static/*.js trabbit/static/
COPY trabbit/static/*.css trabbit/static/
COPY trabbit/templates/*.html trabbit/templates/
COPY config/rules.json config/
USER 10001:10001
FROM base AS test
COPY tests*.py .
RUN python tests_rules.py && python tests_topic_parser.py && python tests_retention.py && python -m unittest discover -p "tests_server*.py"
FROM base AS server
ENV WEB_HOST=0.0.0.0 DB_PATH=/data/manager.db DEBUG_SAVE_HTML=false
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "from http.client import HTTPConnection; c=HTTPConnection('127.0.0.1',8787,timeout=3); c.request('GET','/'); exit(0 if c.getresponse().status==401 else 1)"]
CMD ["python","-m","trabbit.web"]
