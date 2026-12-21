FROM python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14
WORKDIR /app
ENV PYTHONPATH=/app/src PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHON_DOTENV_DISABLED=1
COPY requirements.lock ./
RUN pip install --no-cache-dir -r requirements.lock
COPY main.py ./
COPY src/ src/
RUN chmod -R a+rX /app
COPY --chmod=644 docs/user-guide.html ./user-guide.html
USER 10001:10001
CMD ["python", "-m", "uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
