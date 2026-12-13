FROM python:3.12-slim
RUN pip install --no-cache-dir "paho-mqtt>=2.0,<3"
WORKDIR /app
COPY api_to_mqtt.py scada_consumer.py ollama_ai.py dashboard.py profil.py modelfile.py profil.json ./
COPY static ./static
# kontener nie działa jako root
USER 1000
CMD ["python", "-u", "api_to_mqtt.py"]
