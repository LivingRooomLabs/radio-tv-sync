# Game Radio Sync, channel mode (no audio devices needed).
FROM python:3.13-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg ca-certificates tzdata \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements-channel.txt .
RUN pip install --no-cache-dir -r requirements-channel.txt
COPY radiosync ./radiosync

# config.json + channels.json live here (mount a folder from the host)
ENV GRS_DATA=/data PYTHONUNBUFFERED=1
VOLUME /data
EXPOSE 8766
CMD ["python", "-m", "radiosync.channel"]
