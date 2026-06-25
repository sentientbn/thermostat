FROM python:3.9-slim AS base

# This is the standard location for apt-installed Python packages on Debian/Ubuntu
ENV PYTHONPATH="/usr/lib/python3/dist-packages:${PYTHONPATH}"

# Install system dependencies (only if needed)
RUN apt-get update && apt-get install -y \
    gcc \
    build-essential \
    libffi-dev \
    python3-dev \
    python3-rpi.gpio \
    libgpiod2 \
    gpiod \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Copy requirements and install
COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip && \
    CFLAGS="-Wno-error=int-conversion" pip install --no-cache-dir -r requirements.txt

# Copy application
COPY main.py devices.py ./

EXPOSE 8000

CMD ["python", "-u", "main.py"]
