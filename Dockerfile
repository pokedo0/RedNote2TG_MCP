FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends tzdata \
    && ln -snf /usr/share/zoneinfo/$TZ /etc/localtime && echo $TZ > /etc/timezone \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml requirements.txt README.md ./
COPY rednote2tg_mcp ./rednote2tg_mcp

RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir .

VOLUME ["/app/config", "/app/data", "/app/logs"]

CMD ["rednote2tg-mcp"]
