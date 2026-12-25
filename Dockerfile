FROM python:3.12-slim

# Set working directory
WORKDIR /app

# Install system dependencies
RUN apt-get update && apt-get install -y \
    git \
    curl \
    && rm -rf /var/lib/apt/lists/*

# 1) Copy metadata + code
COPY pyproject.toml README.md ./
COPY constraints ./constraints
COPY devops_control_tower ./devops_control_tower
# Migrations live inside devops_control_tower/db/migrations/ (already copied above)
COPY alembic.ini ./
# 2) Install the package with the versions CI tests (DEVOPS-CON-9)
RUN pip install --no-cache-dir -c constraints/ci-py312.txt -e .
# or, if you don't need editable inside Docker:
# RUN pip install --no-cache-dir -c constraints/ci-py312.txt .

# Copy entrypoint script and make executable BEFORE switching user
COPY docker-entrypoint.sh /docker-entrypoint.sh
RUN chmod 755 /docker-entrypoint.sh

# Create non-root user
RUN useradd --create-home --shell /bin/bash devops && \
    chown -R devops:devops /app
USER devops

# Expose port
EXPOSE 8000

# Health check
HEALTHCHECK --interval=30s --timeout=30s --start-period=5s --retries=3 \
    CMD curl -f http://localhost:8000/health || exit 1

# Run the application
ENTRYPOINT ["/docker-entrypoint.sh"]
