# Our own PgBouncer image (decided 2026-12-06): the official Debian base image plus Debian's own
# pgbouncer package, so everything comes from trusted sources. There's no official upstream image.
FROM debian:trixie-slim
RUN apt-get update \
 && apt-get install -y --no-install-recommends pgbouncer \
 && rm -rf /var/lib/apt/lists/*
COPY pgbouncer.ini userlist.txt /etc/pgbouncer/
USER postgres
EXPOSE 6432
CMD ["pgbouncer", "/etc/pgbouncer/pgbouncer.ini"]
