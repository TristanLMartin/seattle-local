FROM python:3.12-alpine
RUN apk add --no-cache ffmpeg
WORKDIR /app
COPY app.py /app/app.py
COPY channels/ /app/channels/
RUN mkdir -p /data && chown 1000:1000 /data
USER 1000:1000
EXPOSE 8080
HEALTHCHECK --interval=5m --timeout=10s --start-period=5m \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=5)"
CMD ["python", "-u", "/app/app.py"]
