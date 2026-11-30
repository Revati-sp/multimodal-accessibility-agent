FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt requirements-platform.txt ./
RUN pip install --no-cache-dir -r requirements.txt -r requirements-platform.txt
COPY shared ./shared
COPY services ./services
EXPOSE 8000
# --no-access-log: uvicorn's access log includes query strings; the gateway logs its own safe line.
CMD ["uvicorn", "services.gateway.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
