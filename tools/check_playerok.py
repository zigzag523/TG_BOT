"""Проверка связи с Playerok с ВАШЕГО устройства, без бота: python -m tools.check_playerok
Показывает, где обрыв: DNS, TCP (IPv4/IPv6), HTTPS и (по желанию) запрос кода на ваш email.
Email и коды на экран не выводятся. Нужен httpx (pip install httpx)."""
from __future__ import annotations

import socket
import sys
import time

HOST = "sapi.playerok.com"
AUTH_BASE = f"https://{HOST}/auth/v1/auth"
HEADERS = {"Origin": "https://playerok.com", "Referer": "https://playerok.com/profile/auth",
           "Accept": "application/json, text/plain, */*", "Content-Type": "application/json"}


def check_dns(host: str = HOST, resolver=socket.getaddrinfo) -> list[tuple[str, str]]:
    """[(семейство, адрес)] или [] при ошибке."""
    started = time.monotonic()
    try:
        rows = resolver(host, 443, type=socket.SOCK_STREAM)
    except OSError as error:
        print(f"DNS: ОШИБКА ({type(error).__name__}) — имя {host} не находится")
        return []
    found = sorted({("IPv6" if r[0] == socket.AF_INET6 else "IPv4", r[4][0]) for r in rows})
    print(f"DNS: ок за {time.monotonic() - started:.1f} с — " + ", ".join(f"{f} {a}" for f, a in found))
    return found


def check_tcp(addresses: list[tuple[str, str]], connector=socket.create_connection) -> dict[str, bool]:
    result: dict[str, bool] = {}
    for family, address in addresses:
        started = time.monotonic()
        try:
            connector((address, 443), timeout=8).close()
            result[family] = True
            print(f"TCP {family}: ок за {time.monotonic() - started:.1f} с")
        except OSError as error:
            result.setdefault(family, False)
            print(f"TCP {family}: ОШИБКА ({type(error).__name__}) за {time.monotonic() - started:.1f} с")
    return result


def explain(tcp: dict[str, bool]) -> None:
    """Что означает результат TCP-проверки и что пробовать."""
    if tcp and not any(tcp.values()):
        print("\n❌ Порт 443 Playerok недоступен с этого устройства/сети. Бот тут ни при чём.\n"
              "   Проверьте по очереди: 1) откройте https://playerok.com в браузере ЭТОГО же телефона;\n"
              "   2) переключитесь между Wi-Fi и мобильными данными; 3) включите/выключите VPN;\n"
              "   4) повторите проверку. Если помогает смена сети — запускайте бота там, где Playerok открывается\n"
              "   (или на VPS: проверьте этим же скриптом на VPS до переезда).")
    elif tcp and not all(tcp.values()):
        print("\n⚠️ Часть адресов недоступна (например, IPv6): если вход зависает, отключите IPv6 или используйте VPN.")


def check_https(client) -> bool:
    started = time.monotonic()
    try:
        response = client.get(f"https://{HOST}/")
        print(f"HTTPS: ответ HTTP {response.status_code} за {time.monotonic() - started:.1f} с")
        return True
    except Exception as error:   # noqa: BLE001
        print(f"HTTPS: ОШИБКА ({type(error).__name__}) за {time.monotonic() - started:.1f} с")
        return False


def check_send_otp(client, email: str) -> None:
    started = time.monotonic()
    try:
        response = client.post(f"{AUTH_BASE}/send-otp", json={"email": email})
    except Exception as error:   # noqa: BLE001
        print(f"send-otp: ОШИБКА ({type(error).__name__}) за {time.monotonic() - started:.1f} с")
        return
    try:
        data = response.json()
        code = data.get("code") if isinstance(data, dict) else None
    except ValueError:
        code = None
    meaning = {200: "принято, письмо должно прийти", 201: "принято", 202: "принято", 204: "принято",
               409: "код уже отправлялся — используйте прежнее письмо, новое не придёт", 429: "слишком много запросов, подождите"}
    print(f"send-otp: HTTP {response.status_code}" + (f", code={str(code)[:60]}" if code else "")
          + f" за {time.monotonic() - started:.1f} с — {meaning.get(response.status_code, 'отклонён')}")


def main() -> int:
    print(f"Python {sys.version.split()[0]}\n")
    addresses = check_dns()
    if addresses:
        explain(check_tcp(addresses))
    try:
        import httpx
    except ImportError:
        print("\nHTTPS-проверка пропущена: нужен httpx (pip install httpx).")
        return 0
    with httpx.Client(headers=HEADERS, timeout=25.0, follow_redirects=True) as client:
        check_https(client)
        try:
            email = input("\nEmail для проверки отправки кода (Enter — пропустить): ").strip()
        except EOFError:
            email = ""
        if email:
            check_send_otp(client, email)
    print("\nГотово. Пришлите этот вывод целиком (email в нём не выводится).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
