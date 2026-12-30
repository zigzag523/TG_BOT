# Запуск Cyber Panel Mini App на Android Termux

Для постоянного HTTPS-адреса настройте именованный Cloudflare Tunnel. Для тестирования без своего домена есть временный Quick Tunnel. Оба режима используют локальный сервер Mini App на `127.0.0.1:8090` по умолчанию.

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

### Именованный туннель с постоянным адресом

В опубликованном маршруте удалённо управляемого туннеля Cloudflare укажите свой домен и сервис `http://127.0.0.1:8090`. Если меняете порт в `.env`, поменяйте его и в маршруте. Для запуска нужен `cloudflared` версии 2025.4.0 или новее. Версию показывает `cloudflared --version`.

Сохраните токен этого туннеля в приватной папке Termux следующей командой. Вставьте в скрытое приглашение только токен из команды установки коннектора в панели Cloudflare.

```bash
(
  set +x
  set -e
  umask 077
  install -d -m 700 "$HOME/.cloudflared"
  IFS= read -r -s -p 'Токен Cloudflare (ввод скрыт): ' cf_token
  printf '\n'
  test -n "$cf_token"
  token_file=$(mktemp "$HOME/.cloudflared/.tg-bot-token.XXXXXX")
  trap 'rm -f -- "$token_file"' EXIT
  printf '%s' "$cf_token" > "$token_file"
  unset cf_token
  mv -fT -- "$token_file" "$HOME/.cloudflared/tg-bot.key"
)
```

Обновите эти строки в существующем `.env`, подставив свой HTTPS-домен. Запись `~/` раскрывает лаунчер.

```dotenv
PA_MINI_APP_URL=https://app.example.com
PA_MINI_APP_HOST=127.0.0.1
PA_MINI_APP_PORT=8090
PA_MINI_APP_CLOUDFLARE=false
PA_MINI_APP_TUNNEL_TOKEN_FILE=~/.cloudflared/tg-bot.key
```

Если коннектор уже запущен вручную в другом сеансе Termux, остановите его перед первым запуском через скрипт. При завершении бота или нажатии Ctrl+C скрипт останавливает свой коннектор. Если коннектор завершается, скрипт сообщает код выхода и останавливает бота. Состояние подключения видно в панели Cloudflare. После подключения откройте `/healthz` на настроенном HTTPS-домене, затем откройте Mini App из меню бота.

### Временный Quick Tunnel и внешний HTTPS-прокси

Для Quick Tunnel оставьте `PA_MINI_APP_URL` и `PA_MINI_APP_TUNNEL_TOKEN_FILE` пустыми и задайте `PA_MINI_APP_CLOUDFLARE=true`. Без этой переменной лаунчер по умолчанию выбирает Quick Tunnel. Явное `false` выключает его.

Если туннель или прокси уже работает отдельно, укажите только постоянный `PA_MINI_APP_URL` и нужный локальный адрес. Лаунчер запустит бота с Mini App и передаст ему этот URL.

## 3. Запуск

Перейдите в папку проекта и выполните:

```bash
bash start_termux.sh
```

Скрипт автоматически запускает `.venv/bin/python`, если виртуальное окружение существует; иначе использует системный `python`.

Для Quick Tunnel дождитесь в журнале строки `Cloudflare Quick Tunnel established host=...trycloudflare.com`. Бот сразу принимает команды, а кнопка `📱 Открыть приложение` сразу появляется в меню. При этом новый адрес Cloudflare прописывается в DNS с задержкой от нескольких секунд до нескольких минут (до этого — `NXDOMAIN`), поэтому первое открытие кнопки может показать `ERR_NAME_NOT_RESOLVED`: нажмите «Обновить» в окне Telegram через минуту-другую. Бот в фоне ждёт, пока адрес реально ответит (`Cloudflare Quick Tunnel is reachable: ...`), и присылает в чат «✅ Адрес Mini App уже доступен в DNS…» — после этого ошибки быть не должно.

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
- Mini App пишет `ERR_NAME_NOT_RESOLVED` — это либо кнопка из старого сообщения (Quick Tunnel создаёт новый адрес при каждом запуске — отправьте `/start` заново), либо вы открыли приложение раньше, чем новый адрес Cloudflare прописался в DNS (бывает от секунд до нескольких минут): нажмите «Обновить» в окне Telegram. Бот в фоне ждёт появления адреса в DNS (пишет в журнал `is reachable` / `DNS is still not ready`) и присылает сообщение «✅ Адрес Mini App уже доступен в DNS».
