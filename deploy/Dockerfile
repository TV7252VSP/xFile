FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 XFILE_CONFIG_PATH=/config/config.json HOME=/tmp TZ=Asia/Shanghai
WORKDIR /app
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt && useradd --system --uid 10001 --home /nonexistent --shell /usr/sbin/nologin xfile
COPY app.py /app/app.py
COPY web /app/web
RUN mkdir -p /data/uploads/objects && chown -R xfile:xfile /data
USER xfile
EXPOSE 9000
CMD ["gunicorn","--bind","0.0.0.0:9000","--workers","1","--threads","4","--timeout","0","app:app"]
