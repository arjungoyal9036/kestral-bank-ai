# Build context is the repository root (see docker-compose.yml) so the versioned prompts/ folder ships in the image.
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 TIKTOKEN_CACHE_DIR=/opt/tiktoken PROMPTS_DIR=/app/prompts
WORKDIR /app
COPY services/ai-assistant-service/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
 && python -c "import tiktoken; tiktoken.get_encoding('cl100k_base')"
COPY services/ai-assistant-service/*.py ./
COPY services/ai-assistant-service/tests ./tests
COPY prompts ./prompts
RUN useradd --create-home appuser
USER appuser
EXPOSE 8000
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
