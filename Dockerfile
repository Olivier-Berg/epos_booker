FROM mcr.microsoft.com/playwright/python:v1.65.2-noble
ENV TZ=Europe/London PYTHONUNBUFFERED=1 DATA_DIR=/data
WORKDIR /app
RUN pip install --no-cache-dir playwright==1.65.2 flask waitress
COPY epos.py app.py ./
CMD ["python", "app.py"]
