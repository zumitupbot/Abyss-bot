FROM python:3.12-slim

WORKDIR /app

# Install minimal build dependencies for cryptg (if wheel is unavailable)
RUN apt-get update && apt-get install -y --no-install-recommends gcc \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

RUN mkdir -p /app/downloads

CMD ["python3", "bot.py"]
