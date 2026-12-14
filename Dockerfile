FROM tiangolo/uvicorn-gunicorn-fastapi:python3.11

WORKDIR /app

COPY requirements.txt /app/
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY . /app

EXPOSE 80

ENTRYPOINT ["sh", "-c"]
CMD ["alembic upgrade head && uvicorn main:app --host 0.0.0.0 --port 80 --proxy-headers --forwarded-allow-ips '*'"]
