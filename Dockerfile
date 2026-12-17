# 校园自习室预约系统 —— IaaS 路线用的 Docker 镜像（可选，和直接 ECS 装 Python 二选一）
# 构建：docker build -t study-room .
# 运行：docker run -d --name study-room -p 8000:8000 -e SECRET_KEY=换成随机串 -v study-data:/data --restart unless-stopped study-room
FROM python:3.12-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    FLASK_DEBUG=0 \
    NO_BROWSER=1 \
    PORT=8000 \
    DB_PATH=/data/study.db \
    TZ=Asia/Shanghai

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py gunicorn.conf.py ./
COPY templates ./templates

# 数据库放在 /data，挂载数据卷后容器重建也不会丢数据
VOLUME ["/data"]
EXPOSE 8000

CMD ["gunicorn", "-c", "gunicorn.conf.py", "app:app"]
