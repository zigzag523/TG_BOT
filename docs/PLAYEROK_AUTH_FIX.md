# Вход Playerok через OTP

Приложение использует `PlayerokAPI==0.3.0` и `Account.auth_service`.

Причина замены: в `PlayerokAPI 0.2.0` `Account.auth.send_otp()` отправляет POST
на старый маршрут `https://playerok.com/rest-api/public/auth/send-otp`.
В `0.3.0` для актуального сервиса входа добавлен `Account.auth_service`, который
отправляет POST на `https://sapi.playerok.com/auth/v1/auth/send-otp`.
Старый `Account.auth` сохранён в SDK для совместимости, но для подключения бота
не применяется.

## Обновление

В каталоге проекта:

```bash
python -m pip install --upgrade --force-reinstall -r requirements.txt
python -c "from importlib.metadata import version; print(version('PlayerokAPI'))"
```

Ожидаемая версия: `0.3.0`.

После перезапуска команда `/connect_status` должна показывать версию бота
`stage56-playerok-auth-service-030`.

OTP и секреты не логируются. Токен и cookie сессии сохраняются только в
зашифрованном `SecretStore`.
