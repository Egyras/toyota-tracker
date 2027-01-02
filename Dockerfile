# ── Stage 1: fetch what the app needs; git and npm stay out of the final image ──
FROM node:22-alpine AS fetch
RUN apk add --no-cache git
WORKDIR /fetch

# The Toyota API script, PINNED to a reviewed commit. toyota.py handles every
# user's My Toyota password, so tracking the upstream HEAD would ship any change
# there straight into production. To upgrade: review the upstream diff, then bump
# TOYOTA_PY_COMMIT.
ARG TOYOTA_PY_COMMIT=b8ba341a57d2f1a5198c335268429c640d2e4134
RUN git clone https://github.com/rmudingay/toyota.git toyota \
    && git -C toyota checkout --quiet "${TOYOTA_PY_COMMIT}"

# leaflet is served from our own origin (/vendor/leaflet in web.py), so the
# Content-Security-Policy can forbid third-party scripts.
RUN npm init -y >/dev/null \
    && npm install --save-exact --ignore-scripts leaflet@1.9.4 \
    && test -f node_modules/leaflet/dist/leaflet.js \
    && test -f node_modules/leaflet/dist/leaflet.css

# ── Stage 2: the app ──
FROM python:3.11-slim
WORKDIR /app

# Jenkins passes the current week, so Debian's security fixes are installed afresh
# at least once a week. Without it Docker reuses this layer for months.
ARG OS_WEEK=none
RUN echo "System packages for week ${OS_WEEK}" \
    && apt-get update && apt-get upgrade -y && rm -rf /var/lib/apt/lists/*

# The installers go afterwards: the app never uses them, and they only add findings
# to the security scan.
RUN pip install --no-cache-dir requests==2.34.2 flask==3.1.3 \
    && pip uninstall -y setuptools wheel pip

COPY --from=fetch /fetch/toyota/toyota.py /app/toyota.py
COPY --from=fetch /fetch/node_modules/leaflet/dist /app/node_modules/leaflet/dist
COPY web.py ev_stats.py ship_log.py /app/
COPY tests /app/tests

EXPOSE 8080
CMD ["python", "/app/web.py"]
