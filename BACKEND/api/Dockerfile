FROM python:3.12 AS runtime
# mysql-client for ops; libGL/glib for OpenCV (Docling/RapidOCR)
RUN apt-get update && apt-get install -y --no-install-recommends \
      default-mysql-client \
      libgl1 \
      libglx-mesa0 \
      libglib2.0-0 \
      libgomp1 \
      libsm6 \
      libxext6 \
      libxrender1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Ensure output is not buffered
ENV PYTHONUNBUFFERED=1

# Copy requirements
COPY backend/requirements.txt .
COPY backend/document_intelligence/requirements-document-intelligence.txt ./requirements-document-intelligence.txt

# Install uv
RUN pip install uv

# Install dependencies using uv
RUN uv pip install --system --no-cache -r requirements.txt

# Production Compose runs the doc-intel worker from the shared application image,
# so release builds must include Docling by default. Local builds that do not run
# document ingestion can still opt out with --build-arg INSTALL_DOC_INTEL=0.
# Install CPU torch first so Docling does not pull multi-GB CUDA wheels.
ARG INSTALL_DOC_INTEL=1
RUN if [ "$INSTALL_DOC_INTEL" = "1" ]; then \
      uv pip install --system --no-cache \
        --index-url https://download.pytorch.org/whl/cpu \
        torch torchvision \
      && uv pip install --system --no-cache -r requirements-document-intelligence.txt \
      && python -c "from docling.document_converter import DocumentConverter; print('Docling image dependency verified')"; \
    fi

# Copy backend source code
COPY backend/ .

# Expose API port
EXPOSE 8000

# Run with Uvicorn (production entrypoint)
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]

# ── Test target ──────────────────────────────────────────────────────────────
# The production image ships without pytest on purpose. This stage adds the
# test dependencies so the suite can run *in the same image* the app runs in
# -- a host virtualenv drifts from the container (it is what hid a
# `read_timeout` argument that `aiomysql` rejects).
#
#   docker build --target test -t spxbiai-api-test .
#   docker run --rm -v "$PWD/backend:/app" spxbiai-api-test python -m pytest
FROM runtime AS test
COPY backend/requirements-dev.txt .
RUN uv pip install --system --no-cache -r requirements-dev.txt
CMD ["python", "-m", "pytest", "-p", "no:cacheprovider"]
