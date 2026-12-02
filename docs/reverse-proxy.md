# Reaching homebase from other devices

By default homebase listens on 127.0.0.1: only this machine can open it. To use it from a phone or
another computer, put a reverse proxy with HTTPS in front and keep homebase itself on 127.0.0.1.

## Caddy (automatic HTTPS)

    hub.example.org {
        reverse_proxy 127.0.0.1:8080
    }

Then in `.env`:

    HOMEBASE_ALLOWED_HOSTS=hub.example.org
    HOMEBASE_TRUSTED_PROXIES=127.0.0.1,::1

## nginx

    server {
        listen 443 ssl;
        server_name hub.example.org;
        # ssl_certificate ...; ssl_certificate_key ...;
        location / {
            proxy_pass http://127.0.0.1:8080;
            proxy_set_header Host $host;
            proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
            proxy_set_header X-Forwarded-Proto $scheme;
            proxy_http_version 1.1;
            proxy_buffering off;  # Ask streams its answers
        }
    }

## Why these settings

- `HOMEBASE_ALLOWED_HOSTS`: homebase refuses requests for host names it doesn't know (DNS
  rebinding).
- `HOMEBASE_TRUSTED_PROXIES`: only then does homebase believe the proxy's X-Forwarded-For (for
  per-address login lockout) and X-Forwarded-Proto (so session cookies are marked Secure).
- A private network such as Tailscale or WireGuard works the same way: the proxy (or
  `tailscale serve`) forwards to 127.0.0.1:8080.

`homebase doctor` warns if the hub listens beyond this machine without these.
