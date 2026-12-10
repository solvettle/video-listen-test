FROM mcr.microsoft.com/playwright/python:v1.49.0-jammy
ENV DEBIAN_FRONTEND=noninteractive PYTHONUNBUFFERED=1
RUN apt-get update && apt-get install -y --no-install-recommends pulseaudio pulseaudio-utils ffmpeg xvfb \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
RUN mkdir -p /models && python -c "from faster_whisper import WhisperModel; WhisperModel('small', device='cpu', compute_type='int8', download_root='/models')" \
    && chmod -R a+rX /models
RUN playwright install --with-deps chrome
COPY app.py start.sh ./
RUN chmod +x start.sh && chown -R pwuser /app
USER pwuser
CMD ["./start.sh"]
