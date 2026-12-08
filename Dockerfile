FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends postgresql-client \
    && rm -rf /var/lib/apt/lists/*
RUN useradd --create-home --uid 1000 t85
WORKDIR /app
COPY pyproject.toml README.md ./
COPY t85 ./t85
COPY config ./config
COPY db ./db
RUN pip install --no-cache-dir .
USER t85
ENTRYPOINT ["python", "-m", "t85.cli"]
CMD ["--help"]
