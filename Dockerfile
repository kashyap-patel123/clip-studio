FROM python:3.12-slim

# system ffmpeg (full build with libass for subtitle burn-in) + Latin fonts
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg curl fonts-liberation fonts-noto-core \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Devanagari fonts for the Hindi header/footer (apt font as backup)
RUN mkdir -p /app/fonts \
    && (curl -fsSL -o /app/fonts/NotoSansDevanagari-Bold.ttf \
         https://raw.githubusercontent.com/googlefonts/noto-fonts/main/hinted/ttf/NotoSansDevanagari/NotoSansDevanagari-Bold.ttf || true) \
    && (curl -fsSL -o /app/fonts/NotoSansDevanagari-Regular.ttf \
         https://raw.githubusercontent.com/googlefonts/noto-fonts/main/hinted/ttf/NotoSansDevanagari/NotoSansDevanagari-Regular.ttf || true)

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
RUN mkdir -p uploads output

ENV PYTHONUNBUFFERED=1 \
    PORT=10000 \
    SUBTITLE_FONT="Liberation Sans" \
    ENCODE_PRESET=veryfast

EXPOSE 10000

# 1 worker keeps the in-memory job store consistent; long timeout for encodes
CMD gunicorn --workers 1 --threads 4 --timeout 3600 --bind 0.0.0.0:$PORT run:app
