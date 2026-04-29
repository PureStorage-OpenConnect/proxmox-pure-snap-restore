FROM python:3.12-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential libffi-dev libssl-dev openssh-client \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY pyproject.toml ./
RUN pip install --upgrade pip && pip install .

COPY app ./app

# --- test stage ---------------------------------------------------------
# Built in CI with `--target test` to run pytest against the same image
# the runtime stage uses. Includes the [dev] extras and the tests/
# directory; not part of the runtime image.
FROM base AS test
RUN pip install ".[dev]"
COPY tests ./tests
ENV PYTHONPATH=/app
CMD ["pytest", "-v", "tests"]

# --- runtime stage (default) -------------------------------------------
FROM base AS runtime

RUN mkdir -p /data
VOLUME ["/data"]

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]
