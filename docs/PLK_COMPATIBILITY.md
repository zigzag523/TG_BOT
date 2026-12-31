# Проверка ключа PLK · PlayerokAPI 0.6.1

**Снимок 31.12.2026:** staging `22eeb3169d5ded48057e372f45f21b14bafbf3c0`,
SDK зафиксирован в `requirements.txt`. Вход ранее подтвердил владелец; остальные
результаты ниже — статический анализ и офлайн-фикстуры, не проверка реальной
торговой авторизации. SDK-метод ≠ разрешение площадки ≠ подтверждённый доступ.
«Публичное» относится к техническому контракту чтения, а не разрешению на
массовый сбор/использование данных. Права определяет Playerok.

## Матрица методов и границы релиза

| Методы менеджера | Контракт SDK и границы | Статус / доказательства |
|---|---|---|
| Фабрика, whoami, get_account_snapshot, close, verified_account_id | Ключ, get_me/viewer; закрытие контекста и локальная проверенная identity без I/O | Вход ранее подтвердил владелец, HTTP-фикстуры viewer, 401/403/429; остальные права unknown. `close` и `verified_account_id` локальные |
| get_user_profile, list_my_reviews, get_item_testimonial_stats | viewer.get_user и testimonials.search; удалённый items.testimonial_stat | Conditional authorized read; история отзывов частична, совпадение по точным scoped ID; удалённая статистика недоступна, не подставлять локальный рейтинг как серверный |
| get_balance, list_transactions | get_balance и transactions.search по userId продавца | Conditional read; HTTP, курсор, отказы; отсутствие точной связи кошелёк↔сделка, actual fee/refund/currency/hold остаётся unknown. Вывод средств не используется |
| search_catalog_games, get_catalog_game, get_catalog_category, get_catalog_obtaining_types, get_catalog_data_fields | games.search/get/get_category; ключ для obtaining_types/data_fields | Публичный/conditional scoped read, сигнатуры и фикстуры; поля конкретной категории требуют проверки |
| list_my_items, get_item, get_public_item_summary, get_item_approval_date, get_item_structure, get_recreate_snapshot | items.search/get/top/official, проверка собственных карточек и расширенных полей | Conditional read; фактическая полнота, количество, цена, поля, 403/429 неизвестны. Чужая публичная структура не разрешает копирование/создание |
| create_item, create_recreated_item, remove_item | SDK имеет items.create/remove, но [правила продажи](https://playerok.com/terms-of-sale) запрещают программное создание/удаление карточек | **Prohibited**, адаптер отказывает до чтений/записей. Локальные черновики допустимы, удалённый черновик — создание. Входы Excel, повторные правила, recreate и legacy recovery ещё требуют workflow stop (#28); не считать адаптер полной защитой |
| edit_item | items.update собственных карточек, строго ограниченные поля | Conditional authorized write только по правилам и явному согласию; запрет роста опубликованной цены/обхода модерации, quantity — отдельный контракт. Без live proof |
| free_priority_status, get_promotion_options | items.priority_statuses, наблюдаемая текущая цена/вариант | Conditional read; бесплатный вариант в ответе не гарантирует неизменную цену следующей операции |
| purchase_promotion, publish_item | items.promote/publish, keepInSale отдельный update | **Paid/conditional, release gate:** текущий SDK/порт не подтверждают атомарный предел списания. Текущий код ещё может принять более дорогой вариант после подтверждения и keepInSale без доказанного cap (#39/#51). До устранения не включать paid lane; не обещать «точную сумму» из предварительной цены. Не продолжать запретное программное создание вызовом publish; допустимость публикации уже вручную созданного черновика отдельно не доказана. Разрешённое повторное выставление собственной проданной карточки проверяется отдельно, не смешивается с create/delete |
| list_my_deals, get_deal, list_deal_problem_templates | deals.search/get/problem_types, явный OUT/userId, first ≤ 24 и after | Conditional read. `completedAt`/`updatedAt` не доказаны как время оплаты; текущий fallback PAID требует provenance gate #45/#49. История по чатам после 403 не доказывает право/полноту, не использовать как обход отказа |
| report_deal_problem, mark_deal_sent, confirm_deal, rollback_deal | deals.report_problem/update | Conditional/financial-sensitive write, отдельное ручное согласие и actual permission. Автопереходы PAID/SENT приостановлены (#28); количественная выдача вручную. Не повторять unknown outcome |
| list_chats, list_chats_raw, get_chat, count_unread_chats | chats.search/get/messages/get_me | Conditional read, HTTP, счётчик пропущен ≠ 0, ID/курсор, остановка при отказе. Текст/вложения/направление и история не полны |
| list_chat_observation_page | Одна ограниченная GraphQL-страница Chats без вложенных deals/text, только явный участник-продавец, verified warm client; #125 | Conditional read, офлайн SDK wire fixture: 2–3 выбранных владельцем магазина, timeout, 429 без retry на этом вызове, исключённые/неизвестные строки, не полный inbox и не SLA. Без live подтверждения |
| mark_chat_read, mark_all_chats_read | chats.mark_read | Conditional write с согласия, реальное чтение покупателем не установлено, no repeat unknown; обзор #125 их не вызывает |
| send_message, send_message_with_image | chats.send и загрузка перед отправкой | Conditional write с явным согласием, isTextingAllowed и scoped conversation; HTTP-отказ загрузки, нет повтора. Не доказывает получение/прочтение |
| run_deal_events | listener и WS v2, NEW_DEAL, DEAL_UPDATED, NEW_MESSAGE | Conditional read/subscribe, подмена подписки, поиск чата SDK, фильтр своих/системных событий. Реальная доставка событий, полнота и ответ не проверялись |

Фабрика отключает повторы SDK. ApiGate и bounded retries чтения сохранены.
401 требует замены ключа, 403 означает отказ доступа (не обходить другим
endpoint без отдельно подтверждённого права), 429 требует паузы. Любая
неопределённая мутация остаётся unknown и не повторяется автоматически.
Успех чтения не подтверждает права на запись; HTTP-фикстура не подтверждает
схему расширенных запросов или доступность серверных полей.

## SaaS и проверка доступа — обязательный release gate (#27)

[Официальный переход на API-ключи](https://t.me/playerok_merchants/221):
браузерные токены перестают работать с 01.02.2027; API-ключи имеют отдельные
сроки/отзыв, лимит 5 активных ключей на аккаунт, правила предупреждают не
передавать ключ третьим лицам. [Сервисное соглашение](https://playerok.com/service-agreement)
не является самостоятельным разрешением передать ключ в hosted SaaS.
Шифрование SecretStore не доказывает разрешённость этой модели. До проверки
допустимой модели владельцем и площадкой **не принимать ключи сторонних
продавцов в hosted onboarding**, не просить ключ для проверки, не выводить его
в чат/логи/issue. Исторический локальный вход владельца не устанавливает
коммерческое hosted разрешение. Для 0.3.0 документация историческая, не база
реализации. Ответственные вопросы и источник доказательств ведутся в [#27](https://github.com/zigzag523/TG_BOT/issues/27).

## Воспроизведение (офлайн)

```sh
PA_MOCK_MODE=1 python -m pytest -q tests/test_ports_contract.py tests/test_api_key_sdk.py tests/test_miniapp_chat_service_stage83.py tests/test_multi_store_inbox.py tests/test_profile_screens.py
```

Тесты сверяют 27 async-методов порта чтения и 15 дополнительных async-методов
второго порта, отдельный sync `verified_account_id`, два метода адаптера,
сигнатуры SDK и флаги повторов записей, прямой запрет `items.create/remove`.
Отдельный `python -m tools.smoke_playerok_live` допускается **только** после
подтверждения модели доступа и отдельного разрешения владельца на собственную
тестовую среду; он использует скрытый ввод тестового ключа в терминале, не
проверяет подписки или запись. Не запускать в текущем офлайн-релизе и не
принимать чужой ключ. Все операции с товарами/сделками/балансом требуют
отдельного разрешения; этот документ его не даёт.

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
