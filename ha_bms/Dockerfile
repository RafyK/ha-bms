FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /opt/hems

COPY requirements.txt /opt/hems/
RUN pip install --no-cache-dir -r /opt/hems/requirements.txt

COPY config.yaml /opt/hems/config.yaml
COPY app /opt/hems/app
COPY run.sh /run.sh
RUN sed -i 's/\r$//' /run.sh && chmod a+x /run.sh

EXPOSE 8099

CMD ["/run.sh"]
