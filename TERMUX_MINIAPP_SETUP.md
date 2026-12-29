# Запуск Cyber Panel Mini App на Android Termux

Этот режим не требует VPS, домена или отдельной регистрации Cloudflare. Локальный aiohttp-сервер слушает `127.0.0.1:8090`, а `cloudflared` открывает к нему временный HTTPS Quick Tunnel.

## 1. Установить пакет

В Termux:

```bash
pkg update && pkg upgrade -y
pkg install -y python python-pip python-ensurepip-wheels python-cryptography cloudflared clang make pkg-config
```

После установки перейдите в корень проекта — туда, где находится `main.py` — и создайте окружение проекта:

```bash
python -m venv --system-site-packages --clear .venv
. .venv/bin/activate
python -m pip install --upgrade pip setuptools wheel
python -m pip install -r requirements.txt
```

`python-cryptography` устанавливается через Termux, а `--system-site-packages` делает эту Android-сборку доступной внутри `.venv`. Не устанавливайте поверх неё `cryptography` отдельной командой pip.

## 2. Настроить .env

В `.env` должны быть заполнены обычные параметры бота, в том числе `TG_BOT_TOKEN`, `OWNER_TELEGRAM_ID` и `LICENSE_PEPPER`. Не публикуйте этот файл.

`PA_MINI_APP_URL` оставьте пустым. Скрипт запуска сам включает `PA_MINI_APP_CLOUDFLARE=true` и привязывает сервер к loopback.

## 3. Запуск

Перейдите в папку проекта и выполните:

```bash
bash start_termux.sh
```

Скрипт автоматически запускает `.venv/bin/python`, если виртуальное окружение существует; иначе использует системный `python`.

Дождитесь в журнале строки `Cloudflare Quick Tunnel established host=...trycloudflare.com`. Адрес нового Quick Tunnel появляется в DNS Cloudflare только через несколько минут (измерено ~3 минуты; до этого Cloudflare отвечает `NXDOMAIN` с кешем 60 секунд). Поэтому бот не ждёт DNS и сразу принимает команды: в журнале будет `Cloudflare Quick Tunnel: waiting for public hostname to resolve`, а когда адрес реально ответит — `Cloudflare Quick Tunnel is reachable: ...` и сообщение в чат владельцу «✅ Mini App готово. Отправьте /start и нажмите «Открыть приложение»». Только после этого в главном меню появляется кнопка `📱 Открыть приложение` — так первое открытие не упирается в `ERR_NAME_NOT_RESOLVED`.

## 4. Важные ограничения

- Quick Tunnel — временный режим для тестирования. Cloudflare создаёт случайный HTTPS-адрес, который меняется при новом запуске. Поэтому после каждого перезапуска бота отправляйте `/start` заново и используйте свежую кнопку.
- Termux должен оставаться запущенным, пока Mini App используется. Остановка процесса бота завершает туннель.
- URL публичный: любой, кто его узнает, сможет загрузить статическую страницу. Но API требует валидный Telegram `initData`; без запуска Mini App внутри Telegram API не отдаёт пользовательские данные.
- Не пересылайте временную ссылку посторонним. Не запускайте одновременно несколько копий бота.
- Для постоянного использования Cloudflare рекомендует настроенный именованный Tunnel и стабильный домен; Quick Tunnels предназначены для разработки и тестирования.

## Диагностика

- `cloudflared не найден` — выполните `pkg install cloudflared`.
- Tunnel не выдал URL — проверьте интернет, обновите пакет (`pkg update && pkg upgrade cloudflared`) и перезапустите.
- Кнопка не появилась — дождитесь успешного создания туннеля и отправьте `/start` ещё раз.
- `Address already in use` — порт `8090` занят. Остановите старую копию проекта или задайте другой `PA_MINI_APP_PORT`.
- Mini App пишет `ERR_NAME_NOT_RESOLVED` — это либо кнопка из старого сообщения (Quick Tunnel создаёт новый адрес при каждом запуске — отправьте `/start` заново), либо вы открыли приложение раньше, чем бот написал `Cloudflare Quick Tunnel is reachable` (новый адрес Cloudflare прописывается в DNS около 3 минут; бот ждёт до 10 минут и сам присылает «✅ Mini App готово»). Если кнопки в меню ещё нет — подождите сообщение или отправьте `/start` позже.
