FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# 先装依赖，利用镜像层缓存
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# 再拷贝应用代码
COPY app ./app

# 数据目录（主/备录原件、修复归档、作业元数据），由 compose 挂载卷持久化
RUN mkdir -p /data
ENV PATCH_DATA_DIR=/data

EXPOSE 8000

# 单 worker：作业状态锁、在途令牌注册表为进程内结构；多 worker 需改用共享存储
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
