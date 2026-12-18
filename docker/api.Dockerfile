FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    OMP_NUM_THREADS=1 \
    OPENBLAS_NUM_THREADS=1 \
    MKL_NUM_THREADS=1 \
    NUMEXPR_NUM_THREADS=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        libgl1 \
        libglib2.0-0 \
        libgomp1 \
        libsm6 \
        libxext6 \
        libxrender1 \
        libxcb1 \
        libheif1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY api/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY api/app /app/app
COPY api/scripts/valuation_backtest.py /app/scripts/valuation_backtest.py
COPY api/scripts/mirror_card_images.py /app/scripts/mirror_card_images.py

# Validate the packaged import graph without running the lifespan or accessing
# the catalogue. Missing runtime helpers must fail the build, not live startup.
RUN python -c "from app.main import app; from app.recognition.stamp_printing import _template; _template(); assert callable(app)"

RUN mkdir -p /data /tmp/bindergem-scan

EXPOSE 8000

CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
