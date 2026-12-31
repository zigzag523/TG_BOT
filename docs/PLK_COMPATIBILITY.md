# Проверка ключа PLK · PlayerokAPI 0.6.1

Вход подтвердил владелец. Остальные результаты ниже получены офлайн.
«Публичное» означает, что SDK не требует ключ для самого чтения. Менеджер
работает через подключённый аккаунт. Права на операции определяет Playerok.

| Методы менеджера | Контракт SDK и границы | Что проверено офлайн |
|---|---|---|
| Фабрика, whoami, get_account_snapshot, close | Ключ, get_me, закрытие контекста | HTTP-фикстуры полного и краткого viewer, 401/403/429. Отсутствующие поля неизвестны |
| get_user_profile, list_my_reviews, get_item_testimonial_stats | Публичные viewer.get_user по ID покупателя и testimonials.search по userId продавца | Сигнатуры, страницы отзывов через HTTP. items.testimonial_stat удалён. По товару только частичная локальная история по точным ID сделки и товара в аккаунте |
| get_balance, list_transactions | Ключ, get_balance и transactions.search с userId владельца | HTTP, курсор, отказы доступа. Вывод средств не используется |
| search_catalog_games, get_catalog_game, get_catalog_category, get_catalog_obtaining_types, get_catalog_data_fields | Публичные games.search/get/get_category, ключ для obtaining_types/data_fields | Сигнатуры и локальные сценарии. Доступность полей конкретной категории требует проверки |
| list_my_items, get_item, get_public_item_summary, get_item_approval_date, get_item_structure, get_recreate_snapshot | Публичные items.search/get/top/official, собственная выдача по ID продавца, расширенные запросы с ключом | HTTP для выдачи и карточек, чужой продавец по ID/slug. Расширенные метрики и структура зависят от сервера |
| create_item, create_recreated_item, edit_item, remove_item, publish_item | Ключ, items.create/update/remove/publish | Сигнатуры, локальные ограничения и запрет повтора. Для количественных карточек нет копирования и изменения скалярной цены |
| free_priority_status, get_promotion_options, purchase_promotion | Ключ, items.priority_statuses/promote | Сигнатуры и запрет повтора покупки. Ни списание, ни публикация не проверены на площадке |
| list_my_deals, get_deal, list_deal_problem_templates | Ключ, deals.search/get/problem_types и расширенный updatedAt | HTTP для сделок, OUT с userId, first ≤ 24 и after. Резервная история по чатам при 403 может быть неполной |
| report_deal_problem, mark_deal_sent, confirm_deal, rollback_deal | Ключ, deals.report_problem/update | Сигнатуры и локальные проверки без записи на площадке. Автоматические переходы PAID/SENT приостановлены до проверки прав; количественная выдача вручную в Playerok |
| list_chats, list_chats_raw, get_chat, count_unread_chats, mark_chat_read, mark_all_chats_read | Ключ, chats.search/get/messages/mark_read, get_me | HTTP, пропущенный счётчик, проверка ID и нуля, остановка при отказе, защита от повторного курсора |
| send_message, send_message_with_image | Ключ, chats.send, загрузка перед отправкой | Mini App и ручной ответ бота учитывают isTextingAllowed=false. HTTP-отказ загрузки WebP, нет повтора. Право на реальную отправку неизвестно |
| run_deal_events | Ключ, listener и WS v2, NEW_DEAL, DEAL_UPDATED, NEW_MESSAGE | Подмена подписки, реальный поиск чата SDK, пропуск своих, системных и неразрешённых событий. Реальная доставка и ответ не проверялись |

Фабрика отключает повторы SDK. ApiGate и политика пауз чтения сохранены.
401 требует замены ключа, 403 означает ограничение доступа, 429 требует паузы.
Успех чтения не подтверждает права на запись. Подмена HTTP не проверяет
серверную схему расширенных запросов из playerok/client.py.

## Воспроизведение

```sh
python -m pytest -q tests/test_ports_contract.py tests/test_api_key_sdk.py tests/test_miniapp_chat_service_stage83.py tests/test_profile_screens.py
```

Тесты сверяют 26 методов порта чтения и 15 дополнительных методов второго порта,
два отдельных метода адаптера, сигнатуры SDK и флаги повторов записей через AST.
Для отдельной проверки чтения владельцем есть `python -m tools.smoke_playerok_live`
со скрытым вводом тестового ключа в терминале. Он не проверяет подписки и запись.

## Исходники 0.6.1

[Авторизация](https://github.com/th1ks/PlayerokAPI/blob/73b684fee0991e2e1479cbd5b718bbdcc5bf3793/docs/guide/auth.md) ·
[Методы](https://github.com/th1ks/PlayerokAPI/tree/73b684fee0991e2e1479cbd5b718bbdcc5bf3793/PlayerokAPI/methods) ·
[Поля](https://github.com/th1ks/PlayerokAPI/blob/73b684fee0991e2e1479cbd5b718bbdcc5bf3793/PlayerokAPI/methods/fields.py) ·
[Типы и значения по умолчанию](https://github.com/th1ks/PlayerokAPI/blob/73b684fee0991e2e1479cbd5b718bbdcc5bf3793/PlayerokAPI/types.py) ·
[Поиск чата](https://github.com/th1ks/PlayerokAPI/blob/73b684fee0991e2e1479cbd5b718bbdcc5bf3793/PlayerokAPI/updater/chat_lookup.py) ·
[Удалённая статистика](https://github.com/th1ks/PlayerokAPI/releases/tag/v0.6.0) ·
[Ограничения проверки сообщений](https://github.com/th1ks/PlayerokAPI/releases/tag/v0.6.1)

### Автоматическое завершение сделок — ограничение до проверки прав (#28)

Согласно [условиям продажи Playerok](https://playerok.com/terms-of-sale) получение
подтверждает покупатель; гарантия связана с этим подтверждением. В публикации
[официального канала продавцов от 27.12.2026](https://t.me/s/playerok_merchants)
действие продавца по завершению заказа связано с его фактическим выполнением.
Проверено 31.12.2026. Эти источники не подтверждают право автоматизации
действовать за покупателя; SDK-сигнатура не является таким разрешением. Отдельная
проверка допустимости автоматической отметки продавца и источника точного
доказательства выполнения ещё не завершена.

Поэтому `AutoConfirm` временно только проверяет состояние. Он не вызывает
`mark_deal_sent` или `confirm_deal`: оплата, отсутствие внешнего провайдера,
текст шаблона, вызов `handle_delivered`, локальные отметки отправки и SENT не
доказывают ни получение товара покупателем, ни разрешение перехода. PAID/SENT
нужно сверить вручную в Playerok. При уже наблюдаемом CONFIRMED менеджер может
синхронизировать фактический статус. Старые настройки, записи выдачи и маркеры
неизвестного исхода не удаляются. Ручные сценарии покупателя не менялись.

Приёмка: подставные клиенты никогда не получают вызовы изменения статуса,
включая старые метки выдачи, повторные события и восстановление после рестарта.
Реальные действия площадки при проверке не выполнялись.
