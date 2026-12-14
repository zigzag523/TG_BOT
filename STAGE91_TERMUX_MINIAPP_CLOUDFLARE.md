# Stage 91 — Termux Mini App Quick Tunnel

Добавлен запуск Mini App без VPS и собственного домена через временный Cloudflare Quick Tunnel.

## Изменения

- `PA_MINI_APP_CLOUDFLARE` включает управляемый Quick Tunnel.
- Mini App поднимается на локальном `127.0.0.1` до открытия туннеля.
- `cloudflared` запускается дочерним процессом; бот ждёт `trycloudflare.com` URL и подставляет его в кнопку `🚀 Открыть Cyber Panel`.
- Ссылка берётся из текущего процесса туннеля, не сохраняется в `.env` и не переживает перезапуск.
- Same-origin защита API сверяет `Origin` с текущим динамическим HTTPS-доменом.
- При отсутствии `cloudflared` или ошибке туннеля бот продолжает работать без Mini App; запуск бота не блокируется.
- При штатной остановке бота процесс `cloudflared` завершается.
- Добавлены `start_termux.sh` и `TERMUX_MINIAPP_SETUP.md`.

## Запуск

```bash
pkg update
pkg install python cloudflared
pip install -r requirements.txt
bash start_termux.sh
```

После строки `Cloudflare Quick Tunnel established ...` отправить боту `/start`.

`PA_MINI_APP_URL` должен быть пустым, если используется Quick Tunnel. Если задан постоянный HTTPS URL, он имеет приоритет и временный туннель не запускается.

Quick Tunnel временный, публично доступный по случайному URL и предназначен для разработки/тестирования, не для production.
