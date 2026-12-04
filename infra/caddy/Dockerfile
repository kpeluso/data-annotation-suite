# Caddy with the Cloudflare DNS plugin so certificates can be obtained with DNS-01 (no public HTTP/TLS challenge,
# no inbound port from the internet). With TLS_MODE=internal the plugin is simply unused.
FROM caddy:2.8-builder AS build
RUN xcaddy build --with github.com/caddy-dns/cloudflare
FROM caddy:2.8-alpine
COPY --from=build /usr/bin/caddy /usr/bin/caddy
