FROM python:3.13-slim
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY pyproject.toml ./
COPY src ./src
COPY contracts ./contracts
ENV PYTHONPATH=/app/src FINNY_DATA=/data PYTHONUNBUFFERED=1
ENTRYPOINT ["python", "-m", "finny"]
