FROM python:3.12-slim
RUN useradd -m -u 10001 app
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY *.py ./
RUN mkdir /runtime && chown app /runtime
USER app
ENTRYPOINT ["python", "-u", "bootstrap.py"]
