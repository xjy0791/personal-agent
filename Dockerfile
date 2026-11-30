# 个人助手：微信桥接 + 独立播报 + 网页后台，一个容器一个进程（uvicorn）。
# 构建上下文是仓库根目录：docker build -t personal-agent .
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=Asia/Shanghai

RUN useradd --create-home --uid 10001 app
WORKDIR /app/backend

# 先装依赖再拷代码，改代码时不用重装依赖。依赖清单取自 pyproject.toml，不把项目本身装进 site-packages
# （代码里按“代码所在目录”找 config/ 和 data/，要直接从 /app/backend 运行）。
COPY backend/pyproject.toml ./
RUN python -c "import tomllib; print('\n'.join(tomllib.load(open('pyproject.toml', 'rb'))['project']['dependencies']))" \
        > /tmp/requirements.txt \
    && pip install -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt

COPY backend/app ./app
COPY backend/config ./config
COPY backend/scripts ./scripts
RUN mkdir -p data && chown -R app:app /app

USER app
# 数据库、微信登录凭证、日志都在 data/：挂载成卷，升级镜像不丢
VOLUME /app/backend/data
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD python -c "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4).status == 200 else 1)"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
