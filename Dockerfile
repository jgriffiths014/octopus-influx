FROM python:3.12-alpine
ARG VERSION=dev
LABEL org.opencontainers.image.title="octopus-influx" \
      org.opencontainers.image.description="Collects Octopus Energy consumption, unit rates, standing charges and costs into an existing InfluxDB" \
      org.opencontainers.image.source="https://github.com/jgriffiths014/octopus-influx" \
      org.opencontainers.image.licenses="MIT" \
      org.opencontainers.image.version="${VERSION}"
RUN apk add --no-cache tzdata
WORKDIR /app
COPY octopus_influx.py .
ENV PYTHONUNBUFFERED=1
USER nobody
CMD ["python", "/app/octopus_influx.py"]