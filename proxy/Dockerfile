FROM nginx/nginx-unprivileged:1.27.5-alpine

USER 0
RUN apk add --no-cache openssl curl \
    && mkdir -p /tmp/certs /etc/nginx/certs \
    && chown -R 101:101 /tmp/certs /etc/nginx/certs

COPY --chown=101:101 nginx.conf /etc/nginx/conf.d/default.conf
COPY --chown=101:101 docker-entrypoint-tls.sh /usr/local/bin/docker-entrypoint-tls.sh
RUN sed -i 's/\r$//' /usr/local/bin/docker-entrypoint-tls.sh \
    && chmod 0755 /usr/local/bin/docker-entrypoint-tls.sh

USER 101
EXPOSE 8443

HEALTHCHECK --interval=15s --timeout=5s --start-period=10s --retries=3 \
  CMD curl -kfsS https://127.0.0.1:8443/healthz >/dev/null 2>&1 || exit 1

ENTRYPOINT ["/usr/local/bin/docker-entrypoint-tls.sh"]
CMD ["nginx", "-g", "daemon off;"]

