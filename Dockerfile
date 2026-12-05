FROM python:3.11-slim

# 注意：不设置 PYTHONDONTWRITEBYTECODE —— 构建本身依赖 py_compile 产出 pyc。
ENV PYTHONUNBUFFERED=1 \
    CI_DATA_DIR=/data

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

# 构建工作区与产物落在挂载卷中，容器重建不丢失。
RUN mkdir -p /data
VOLUME ["/data"]

EXPOSE 8000

# 必须单 worker：构建状态保存在进程内存。线程数给足，步骤线程与调度线程共用。
CMD ["gunicorn", "--workers", "1", "--threads", "16", "--bind", "0.0.0.0:8000", "--timeout", "120", "app:create_app()"]
