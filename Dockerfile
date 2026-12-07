# CALMS in a container, for Railway or anywhere else that runs one.
#
# One file, two dependencies, no build step: the image is Python plus the
# program. The database lives on a Railway Volume mounted at /data (attached in
# the service settings: Railway refuses VOLUME in a Dockerfile), which is the only
# thing that has to survive a redeploy. Everything else is rebuilt from git.
FROM python:3.12-slim

# Nothing here needs root once the files are in place, and a championship's
# database should not be owned by one.
RUN useradd --create-home --uid 1000 calms
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt waitress
COPY order_portal.py ./
RUN mkdir -p /data && chown calms:calms /data /app
USER calms

# --home is where the database, settings file, signing key and backups go.
# Railway hands the port out in PORT; the program reads it. Threads are kept
# modest because RAM is what the bill is made of and SQLite likes few writers.
ENV PORTAL_HOME=/data \
    PORTAL_HOST=0.0.0.0 \
    PORTAL_THREADS=4 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Bangkok
EXPOSE 5000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
  CMD python -c "import os,urllib.request;urllib.request.urlopen('http://127.0.0.1:%s/api/health'%(os.environ.get('PORT') or 5000)).read()" || exit 1
CMD ["python", "order_portal.py"]
