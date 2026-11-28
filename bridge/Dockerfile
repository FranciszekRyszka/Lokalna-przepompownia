FROM python:3.12-slim
RUN pip install --no-cache-dir "paho-mqtt>=2.0,<3"
WORKDIR /app
COPY api_to_mqtt.py scada_consumer.py dashboard.py ./
COPY static ./static
USER 1000
CMD ["python", "-u", "api_to_mqtt.py"]
