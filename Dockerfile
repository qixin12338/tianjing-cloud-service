FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUTF8=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/home/user \
    TJ_DATA_DIR=/srv/tianjing-cloud/var \
    TJ_STUDIO_PORT=4183

RUN apt-get update && apt-get install -y --no-install-recommends \
    libgomp1 libexpat1 ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && useradd -m -u 1000 user

WORKDIR /srv
COPY --chown=1000:1000 requirements.txt /srv/requirements.txt
RUN pip install --no-cache-dir --only-binary=:all: -r /srv/requirements.txt \
    && pip install --no-cache-dir openpyxl huggingface_hub

COPY --chown=1000:1000 tianjing /srv/tianjing
COPY --chown=1000:1000 tianjing-cloud /srv/tianjing-cloud
COPY --chown=1000:1000 cloud_entry.py /srv/cloud_entry.py

RUN mkdir -p /srv/tianjing/.local-imagery \
             /srv/tianjing/studio/data \
             /srv/tianjing-cloud/var/scratch \
             /srv/tianjing-cloud/var/objects \
             /srv/tianjing-cloud/var/maintenance \
             /srv/tianjing-cloud/var/releases \
    && chown -R 1000:1000 /srv /home/user

USER 1000
WORKDIR /srv/tianjing-cloud
EXPOSE 7860

CMD ["python", "-B", "/srv/cloud_entry.py"]
