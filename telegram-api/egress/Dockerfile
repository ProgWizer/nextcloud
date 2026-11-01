FROM aiogram/telegram-bot-api:10.3@sha256:2d503fb69b2b3eedaef4f8cf6ac80d6ac779c7eb712f6d52331c8b91676383cd
USER root
RUN apk add --no-cache python3 iptables iproute2 ca-certificates \
 && addgroup -S -g 30000 telegram-egress \
 && adduser -S -D -H -u 30000 -G telegram-egress telegram-egress
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY egress_transport.py egress_runtime.py egress_relay.py /opt/telegram-egress/
ENTRYPOINT ["python3", "/opt/telegram-egress/egress_runtime.py"]
CMD ["/docker-entrypoint.sh"]
