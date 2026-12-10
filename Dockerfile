FROM mcr.microsoft.com/playwright/python:v1.65.3-noble

WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY . ./

ENV PYTHONUNBUFFERED=1
CMD ["python", "monitor.py"]
