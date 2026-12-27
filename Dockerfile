ARG PYTHON_IMAGE=python:3.12-slim
FROM ${PYTHON_IMAGE}
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 UV_COMPILE_BYTECODE=1
WORKDIR /app
RUN pip install --no-cache-dir uv==0.13.0
# libcairo lets cairosvg rasterise the SVG team logos used by the CS2 cards.
RUN apt-get update && apt-get install -y --no-install-recommends libcairo2 tesseract-ocr tesseract-ocr-chi-sim tesseract-ocr-eng poppler-utils \
    && rm -rf /var/lib/apt/lists/*
COPY pyproject.toml uv.lock ./
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
RUN uv sync --frozen --no-dev --extra browser --extra vector --no-install-project \
    && .venv/bin/playwright install --with-deps --only-shell chromium \
    && rm -rf /var/lib/apt/lists/*
ENV PATH="/app/.venv/bin:$PATH"
COPY apps ./apps
COPY services ./services
COPY packages ./packages
COPY scripts ./scripts
COPY third_party/hustrun ./third_party/hustrun
RUN python -c "from services.steam_notifier.cards import check_font; check_font()"
CMD ["python", "-m", "apps.qqbot"]
