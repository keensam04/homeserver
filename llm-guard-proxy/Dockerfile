FROM python:3.12-slim

RUN pip install --no-cache-dir \
    "httpx==0.28.1" \
    "starlette==0.46.2" \
    "uvicorn==0.34.3"

RUN useradd -m -u 1001 guard
WORKDIR /app
COPY --chown=1001:1001 masker.py zdr_catalog.py proxy.py /app/

USER 1001
EXPOSE 4000
CMD ["uvicorn", "proxy:app", "--host", "0.0.0.0", "--port", "4000", "--no-access-log"]
