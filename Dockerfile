FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    ROOM_DB=/app/data/room.sqlite3

WORKDIR /usr/src/haos
COPY bot.py relay.py telegram.py ./
RUN mkdir -p /app/data

CMD ["python", "-u", "bot.py"]
