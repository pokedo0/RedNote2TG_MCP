FROM python:3.12-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        tzdata \
    && ln -snf /usr/share/zoneinfo/$TZ /etc/localtime && echo $TZ > /etc/timezone \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r requirements.txt

COPY pyproject.toml README.md ./
COPY config/config.example.yaml config/item_rules.example.yaml config/people_rules.example.yaml ./config/
COPY rednote2tg_mcp ./rednote2tg_mcp

RUN pip install --no-cache-dir --no-deps .

VOLUME ["/app/config", "/app/data", "/app/logs"]

CMD ["rednote2tg-mcp"]
