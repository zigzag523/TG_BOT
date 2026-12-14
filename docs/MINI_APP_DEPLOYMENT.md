# Playerok Assistant Mini App — deployment

Cyber Panel is an optional Telegram Mini App integrated with the current BotService and domain service layer. Read and write operations are handled by `BotService`; the frontend never calls Playerok and never receives Playerok credentials.

## 1. Requirements

- A public domain with a valid HTTPS certificate.
- Nginx (or another reverse proxy) terminating TLS.
- The bot's existing `TG_BOT_TOKEN` configured in the environment.
- Dependencies installed from `requirements.txt` (`aiohttp` is required).

The Mini App HTTP listener binds to `127.0.0.1:8090` by default. Do not expose port 8090 directly to the public Internet.

## 2. Environment

Add these settings to the bot environment:

```dotenv
PA_MINI_APP_URL=https://app.example.com
PA_MINI_APP_HOST=127.0.0.1
PA_MINI_APP_PORT=8090
PA_MINI_APP_AUTH_MAX_AGE=3600
```

`PA_MINI_APP_URL` must be the HTTPS origin (domain root, without a path, query or fragment). The empty default disables Mini App and leaves the existing Telegram-only UI unchanged.

Do not copy `TG_BOT_TOKEN` into frontend files or a second Mini App-specific variable. The backend verifies Telegram's signed `initData` with the existing bot token.

## 3. Nginx example

Adjust certificate paths and domain to the server's actual configuration:

```nginx
server {
    listen 443 ssl http2;
    server_name app.example.com;

    ssl_certificate     /etc/letsencrypt/live/app.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/app.example.com/privkey.pem;

    add_header Strict-Transport-Security "max-age=31536000" always;

    location / {
        proxy_pass http://127.0.0.1:8090;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto https;
        proxy_read_timeout 60s;
        client_max_body_size 64k;
    }
}
```

The backend has access logging disabled so request headers (including the signed Telegram authorization value) are not written by aiohttp. Do not configure the reverse proxy to log `Authorization` or `X-Telegram-Init-Data` headers.

## 4. Start and verify

1. Install project dependencies from `requirements.txt` in the bot's virtual environment.
2. Add the environment settings above and configure Nginx/TLS.
3. Restart the bot process. It starts the Mini App listener only when `PA_MINI_APP_URL` is non-empty.
4. Check `https://app.example.com/healthz` returns `{"status":"ok", ...}`.
5. Send `/start` to the bot and open **Открыть Cyber Panel** from its main menu.
6. Check the home screen, product list, Control Center, management actions, delivery, analytics and account views from Telegram.

A browser opened outside Telegram is expected to show the Telegram-authentication prompt. Do not test authentication by manually supplying a Telegram ID.

## 5. Security model and supported actions

- The frontend sends only `Telegram.WebApp.initData`; it does not send an authoritative Telegram ID.
- The backend validates the HMAC signature and `auth_date` before accepting API requests.
- All state-changing endpoints require same-origin `Origin` and JSON requests.
- Each feature-specific operation calls `PermissionService.authorize()` on the server. UI visibility is not authorization.
- The authenticated Telegram user is resolved through `BotService`; all database access uses the user's own `UserScope`.
- Price updates use the existing `PricingService` queue and compare the current price before applying.
- Relist and Recreate require a preview and a one-use confirmation token with a five-minute lifetime. Mini App launches at most one item per manual run. Relist confirmation is bound to the exact item ID shown in the preview; if its status/list changes, another EXPIRED item is never substituted silently.
- Long operations run as server-owned jobs. Job IDs are scoped to the authenticated Telegram user; duplicate confirmations return the existing job.
- Recreate keeps the existing invariant: the old card is not deleted until the copy is published and verified. Relist rechecks the EXPIRED status before publishing and verifies the resulting status.
- If the web process stops during an operation, the browser cannot assume that it failed. Check the Playerok card and the bot's Recovery/Seller Radar state before retrying. In-memory Mini App job status is lost on process restart; domain recovery records remain in SQLite.
- Automation controls are limited to known task types (`relist_expired`, `recreate_auto`, `auto_discount`) and are restricted to the active Playerok connection. Creation accepts only task-specific settings and still goes through existing scheduler services and their constraints.
- AutoDelivery configuration, account linking, subscription management and credentials remain in the Telegram bot for this stage.
- `GET /api/operations` returns the scoped Control Center snapshot, Seller Radar incidents and operation summaries; log details and secrets are excluded.
- Mini App background-job status is process-local metadata and disappears after restart; SQLite operation/recovery records remain authoritative.
- API responses are marked `no-store`; credentials, Playerok tokens and secret-store contents are never returned.
