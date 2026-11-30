FROM python:3.12-alpine

ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY ffdash ./ffdash
COPY run.py .

CMD ["python", "run.py"]
