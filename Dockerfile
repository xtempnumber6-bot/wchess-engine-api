FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    ca-certificates \
    tar \
    && rm -rf /var/lib/apt/lists/*

# Install official Stockfish 19 Linux x86-64 Universal Binary (auto-detects CPU SIMD)
# Falls back to Debian apt stockfish if GitHub download is temporarily unavailable
RUN set -eux; \
    mkdir -p /opt/stockfish; \
    if curl -fL --retry 3 --connect-timeout 20 \
      "https://github.com/official-stockfish/Stockfish/releases/download/sf_19/stockfish-linux-x86-64-universal.tar.gz" \
      -o /tmp/sf.tar.gz; then \
      tar -xzf /tmp/sf.tar.gz -C /opt/stockfish; \
      rm -f /tmp/sf.tar.gz; \
      SF_BIN="$(find /opt/stockfish -type f -name 'stockfish*' ! -name '*.txt' ! -name '*.md' | head -n 1)"; \
      chmod +x "$SF_BIN"; \
      ln -sf "$SF_BIN" /usr/local/bin/stockfish; \
    else \
      apt-get update && apt-get install -y --no-install-recommends stockfish && rm -rf /var/lib/apt/lists/*; \
      ln -sf "$(which stockfish)" /usr/local/bin/stockfish; \
    fi; \
    echo "uci" | /usr/local/bin/stockfish | grep -q "uciok"

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py engine_pool.py analyst.py ./
COPY openings_book.py openings.json.gz review_openings.json.gz LICENSE-eco.json.txt ./
COPY groups.py .
COPY puzzles.py tactics.zip ./

EXPOSE 8000

CMD ["sh", "-c", "uvicorn app:app --host 0.0.0.0 --port ${PORT:-8000} --workers 1"]
