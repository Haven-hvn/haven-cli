# Dockerfile for Haven CLI
# 
# Build:
#   docker build -t haven-cli .
#
# Run CLI:
#   docker run -it --rm haven-cli haven --help
#
# With volume for config:
#   docker run -it --rm -v ~/.config/haven:/root/.config/haven haven-cli haven --help

FROM python:3.14-slim

# Prevent Python from writing pyc files and buffering stdout
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

# Install system dependencies + Node.js 22 LTS (required by js-services)
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    gcc \
    gnupg \
    libpq-dev \
    libffi-dev \
    && curl -fsSL https://deb.nodesource.com/setup_22.x | bash - \
    && apt-get install -y --no-install-recommends nodejs \
    && rm -rf /var/lib/apt/lists/*

# Set working directory
WORKDIR /app

# Install JS service dependencies first for better layer caching
COPY js-services/package.json js-services/package-lock.json ./js-services/
RUN npm --prefix js-services ci --omit=dev

# Copy JS services source
COPY js-services/ ./js-services/

# Copy requirements first for better caching
COPY pyproject.toml README.md ./
COPY wheels/ ./wheels/

# Install the package
RUN pip install --no-cache-dir -e .

# Copy the application code
COPY haven_cli/ ./haven_cli/

# Reinstall to include the copied source
RUN pip install --no-cache-dir -e .

# Create config directory
RUN mkdir -p /root/.config/haven

# Set the default entrypoint
ENTRYPOINT ["haven"]

# Default command shows help
CMD ["--help"]
