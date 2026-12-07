FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    GOLF_TEE_DB=/app/data/golf_tee.db \
    GOLF_TEE_SNAPSHOT=/app/data/course_epoch_snapshot.json

WORKDIR /app

COPY pyproject.toml requirements.txt README.md ./
COPY configs ./configs
COPY sample_data ./sample_data
COPY src ./src
COPY docs ./docs
COPY tests ./tests

RUN mkdir -p /app/data

EXPOSE 8000

CMD ["python3", "-m", "golf_tee_rank.server", "--bind", "0.0.0.0", "--port", "8000"]
