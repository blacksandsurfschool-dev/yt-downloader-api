# Python app + Node: yt-dlp needs a JavaScript runtime to solve YouTube's signature challenges.
FROM node:22-bookworm-slim AS node
FROM python:3.12-slim-bookworm
COPY --from=node /usr/local/bin/node /usr/local/bin/node
RUN node --version
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY main.py .
ENV PYTHONUNBUFFERED=1
# One worker: downloads run one at a time and share one cookie file (see main.py).
CMD ["sh", "-c", "exec gunicorn main:app --bind 0.0.0.0:${PORT:-8080} --workers 1 --threads 4 --timeout 300"]
