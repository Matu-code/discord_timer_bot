# Use official Python slim image (smaller than full python)
FROM python:3.12-slim

# Set working directory
WORKDIR /app

# Install system dependencies (for httpx async DNS resolution)
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
        ca-certificates \
        && rm -rf /var/lib/apt/lists/*

# Copy only requirements first (leverages Docker layer caching)
COPY requirements.txt .

# Install Python dependencies
RUN pip install --no-cache-dir -r requirements.txt

# Copy application code
COPY app.py .

# Copy .env if you want defaults (optional, better via docker-compose or secrets)
COPY .env .

# Expose nothing (bot runs over Discord API)

# Run the bot
CMD ["python", "app.py"]