# The dashboard: a React app built once, served as static files by nginx, with /api and /healthz
# proxied to the Hermetic backend (`hermetic serve`). Build context is the frontend/ folder.
# Base images are pinned by digest so the image changes only through a repo change.
# The build stage always runs on the builder's own architecture (--platform=$BUILDPLATFORM): its output
# is static files, the same for every architecture, and Node crashes under qemu emulation
# (SIGILL in `npm ci`), which is how the arm64 image used to be built. Only nginx is per architecture.
FROM --platform=$BUILDPLATFORM node:22-alpine@sha256:1314fb30ec37592d5845e5a160d522c0e680972aa534549940b8d73bde88481a AS build
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci --ignore-scripts
COPY index.html tsconfig.json vite.config.ts ./
COPY public ./public
COPY src ./src
COPY scripts ./scripts
RUN npx tsc --noEmit && npx vite build

# Runs as the unprivileged `nginx` user and listens on 8080.
FROM nginxinc/nginx-unprivileged@sha256:0c79d56aee561a1d81c63f00eee5fb5fe29279560cdc55e91425133104c7fbe6
# Where the backend is, and the DNS server that finds it (Docker's, in a compose network). The
# official entrypoint fills these into the template at start.
ENV BACKEND_URL=http://backend:8000 \
    DNS_RESOLVER=127.0.0.11
COPY --chmod=644 nginx/security-headers.conf /etc/nginx/security-headers.conf
# 755, not 644: newer BuildKit applies --chmod to the /etc/nginx/templates directory it creates,
# and without the search bit the entrypoint cannot read the template (the stock config then
# serves, and /healthz is a 404).
COPY --chmod=755 nginx/default.conf.template /etc/nginx/templates/default.conf.template
COPY --from=build /app/dist /usr/share/nginx/html
EXPOSE 8080
