FROM python:3.12-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp \
    FOTOARCHIVE_DATA=/data FOTOARCHIVE_WEB_CONFIG=/config \
    FOTOARCHIVE_BIND=0.0.0.0 FOTOARCHIVE_WEB_RUNTIME=/data/web-runtime \
    FOTOARCHIVE_SEARCH=portable OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 \
    RAYON_NUM_THREADS=2 TOKIO_WORKER_THREADS=2
COPY requirements-web.txt ./
COPY deploy/web/requirements.txt deploy/web/
RUN pip install --no-cache-dir --only-binary=:all: -r deploy/web/requirements.txt
RUN for module in av numpy pyarrow onnxruntime rawpy pillow_heif tokenizers pmtiles Stemmer; do \
      echo "Checking $module" && python -X faulthandler -c "import $module" || exit 1; done
COPY --chmod=0755 fotoarchive/ fotoarchive/
COPY --chmod=0755 webapp/ webapp/
USER 1000:1000
RUN python -c "import webapp.server, webapp.snapshot"
EXPOSE 8743
CMD ["python", "-m", "webapp.server"]
