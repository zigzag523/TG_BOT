# Правила автозакупки: внутренний контракт M3 (не активирован)

Правило относится к конкретному продавцу, проверенному подключению/аккаунту Playerok и объявлению, а не ко всем похожим названиям. Содержит структурированную идентичность (сумма, единица, регион, платформа, исполнение, вариант, условия), точные SKU и версии разрешённых операторских подключений, максимальную закупочную цену, минимальную прибыль, дневной бюджет/количество, максимальный возраст оплаченного события и fallback. Нет автоматического вывода идентичности из названия или предварительных ссылок сравнения. Без подтверждённой структурированной информации правило не утверждается.

Внутреннее сохранение создаёт immutable версию и отключённый слот. Продавец явно подтверждает digest точной версии после проверенного чтения своей карточки. Системный владелец отдельно подтверждает ту же версию и доказательства реальной идентичности предложений, прав поставщика и разрешённой дистрибуции, текущего собственного операторского подключения. Изменившаяся карточка, версия ключа, аккаунт, права или новая версия правила делают прежнее подтверждение неприменимым. Повтор точного request key не создаёт второй версии. Стоп действует на собственный слот независимо от подписки. Проверка фонового правила использует точный привязанный активный аккаунт, а не магазин, выбранный в интерфейсе.

Сейчас схема намеренно запрещает включение слота (CHECK stopped=1). Публичные подписанные методы сохранения и подтверждения создают только выключенное правило; методов включения, закупки по оплаченной сделке или выдачи пока нет. Проверенное правило возвращается с enabled=false. Подтверждение владельца является документируемым утверждением по реально проверенным источникам, а не доказательством разрешения перепродажи со стороны внешней площадки. Нужен отдельный подтверждённый адаптер фактических данных карточки, товара, действующих прав и ключа для каждого источника.

Чистый планировщик принимает только доверенные внутренние свидетельства текущего исходящего PAID и сохранённой явной цены/комиссии, точный магазин/карточку/покупателя/чат, время оплаты после утверждения правила, свежие реальные котировки с подтверждённым финансированием и полный RUB бюджет. Выбирается минимальная полная стоимость среди разрешённых эквивалентов, если проходит предел и минимальная прибыль. UNKNOWN/неизвестные расходы/старый ключ/другая сделка останавливают выбор. Fallback допускается только после доказанного окончательного отказа без оплаты или полного возврата по той же сделке; это план, can_submit=false. Перед будущим заказом нужны отдельная актуальная проверка и атомарный резерв/claim. Исторические ранее выданные ваучеры требуют явной карантинизации до любой будущей автовыдачи.

### Чтение исходной карточки

`PlayerokClient.get_procurement_listing_observation` читает одним
аутентифицированным GraphQL-запросом поля, уже используемые SDK 0.6.1:
точный UUID, MyItem, ID владельца/игры/категории/способа получения,
явное отсутствие quantity/deletedAt, структурированные SELECTOR/SWITCH.
Нужен заранее подтверждённый текущий аккаунт клиента. Пустые значения
SDK, публичный fallback, неизвестные типы опций и чужие карточки не
принимаются. Название/описание и все атрибуты участвуют только в
контрольной сумме ревизии; поля выдачи не запрашиваются. Изменение
APPROVED → SOLD само по себе не меняет ревизию. Это наблюдение
идентичности карточки, **не** доказательство эквивалентности SKU.
Для преобразования в `ListingProof` нужна реально подтверждённая
таблица соответствия значений категории/способа/опций и условий товара;
вывод по строкам названия/номинала не допускается.

### Проверенная привязка товара (084)

Ни YuPay Merchant v2, ни PlayerokAPI 0.6.1 не предоставляют общего
идентификатора соответствия между карточкой и SKU, а название ваучера
не является структурированным номиналом. Поэтому не угадываем комплектацию
по названию. Сначала продавец читает свою точную карточку через уже
подтверждённое подключение (до и после await проверяются права, версия
ключа и тот же объект клиента). Владелец сервиса читает точный SKU на
своём подтверждённом merchant, версию ключа до и после, регион, вид
выдачи и явно пустые поля получателя. Два чтения дают только наблюдения.

Для записи соответствия владелец явно подтверждает действительные
спецификации объявления и SKU с идентификаторами документов, а также
право поставщика и распространения. Структурированные количество,
единица, регион, платформа, разновидность и условия указываются из
проверенной спецификации, не из имени. Запись immutable, ограничена
сроком действия (не более 30 дней) и отзываема. В неё не попадают ключи,
код или текст описания карточки. Владелец не может изменить уже записанное
соответствие. Продление требует новых доказательств.

При подготовке правила повторно сверяются свежие наблюдения того же
продавца/карточки/merchant/SKU с текущей записью; изменившиеся ключи,
текст/структура карточки, спецификация SKU, истекшее подтверждение
или отозванная запись запрещают создание/использование нового доказательства.
Согласие продавца на конкретное правило остаётся отдельным шагом.
Существующие тестовые внутренние ссылки не считаются боевыми разрешениями.
До любого будущего включения обязательно требовать реальные действующие
mapping-ссылки для каждого разрешённого маршрута.

### Доказательство фактической оплаты: ограничение API

Проверенная установленная версия PlayerokAPI 0.6.1
(`methods/fields.py: DEAL/TRANSACTION`, `types.py: Deal/Transaction`)
запрашивает статус PAID, направление, ID сделки/карточки/покупателя/чата
и transaction.id/value/fee/status/operation. В этой проекции **нет**
явного paidAt, currency транзакции и ID владельца товара. Текущая
нормализация `_deal_dict` не сохраняет ID транзакции/paid_at, а схема
deals не хранит валюту и привязку к подтверждённой транзакции.
Нельзя заменить отсутствующий paidAt временем обработки или createdAt,
считать неуказанную валюту RUB либо автоматически подставлять ID продавца.

Внутренний `get_procurement_paid_evidence_availability` выполняет
только уже используемый аутентифицированный запрос по точному UUID
своей исходящей сделки/карточки на заранее подтверждённом аккаунте.
Возвращает булевы признаки и список отсутствующих свидетельств,
без идентификаторов покупателя, текста, сумм или платёжных данных.
Даже полный набор наблюдаемых полей ещё не устанавливает семантику
контракта: can_submit всегда false. Никакие дополнительные недокументированные
поля GraphQL не запрашиваются.

Планировщик требует явную валюту, продавца, одиночную сделку, SELL,
подтверждённый платёж и совпадающий ID транзакции в сохранённом
аутентифицированном платёжном свидетельстве. До проверки реального
источника такого свидетельства и хранения его связи с этой сделкой
M3 должен оставаться остановленным. Ручная закупка M2 от этого не зависит.

### Диагностика источника оплаты

В обычной Mini App подписанный POST `/api/procurement/evidence/payment`
принимает только `shop` (числовой ID выбранного магазина), `deal_id` и
`item_id` (точные UUID). Требует Origin, действующих прав владельца и
уже проверенного активного Playerok-клиента; не подключает и не меняет
учётные данные. Возвращает только признаки наличия полей и список
`missing`, без значений транзакции, покупателя или чата. Даже ответ
без пропусков не является доказательством семантики оплаты и всегда
содержит `can_submit=false`. Для диагностики требуется добровольно
выбранная продавцом собственная сделка; автоматических сетевых проверок нет.

Дополнительный документированный источник времени — SDK 0.6.1
`items.sales(item_id, "PAID", limit=1)` (BFF `GET /item/{id}/deals`, auth=True).
Диагностика читает только первую строку и отдельно сообщает точное
совпадение ID сделки, покупателя, статуса и пустого quantity, наличие
`ItemSale.raw.paidAt`, признак неполного покрытия. Не сопоставляет по
цене или названию и не считает ненайденную строку отсутствием оплаты.
`ItemSale.price/raw_price` относятся к товару и не подтверждают кредит
или валюту транзакции. Источник описан в
[SDK ItemsMethods.sales](https://playerok-api.readthedocs.io/ru/latest/_modules/PlayerokAPI/methods/items.html#ItemsMethods.sales)
и [ItemSale](https://playerok-api.readthedocs.io/ru/latest/_modules/PlayerokAPI/types.html#ItemSale.from_dict).
Реальная проверка exact join и RUB всё ещё нужна; покупка выключена.

Если MyItem содержит явный ID другого продавца, запрос отклоняется до
чтения ItemSale; отсутствие поля не считается доказательством ID. Статус транзакции
(известный enum SDK) и его значение CONFIRMED отображаются раздельно. PENDING,
PROCESSING, ROLLED_BACK и FAILED не считаются подтверждением; даже CONFIRMED
не разрешает закупку само по себе.

### Запрос точной привязки (без автозакупки)

В каталоге YuPay у актуального ваучера нажмите «Привязать к моей карточке
для автозакупки». Выберите собственную карточку из локального поиска и
укажите реальный номинал, единицу, платформу, вариант и условия. SKU,
регион и подключение сверяются на сервере; текст названия не считается
доказательством номинала. Подтверждение сохраняет неизменяемый запрос,
не резервирует деньги и не создаёт правило.

В «Закупки → Заказы → Мои привязки» продавец может увидеть статус или
отозвать ожидающий запрос. Владелец сервиса в «Привязки на проверку»
подтверждает только соответствие после проверки документов и точных
характеристик. При изменении карточки, SKU, ключа или прав запрос
не может быть одобрен. Запрос действует 24 часа, подтверждённая
привязка — выбранный владельцем срок 1–30 дней. Записи решения и
привязки атомарны и неразрешающие: проверенная привязка не включает
автозакупку и не подменяет доказательство оплаты Playerok.

Сетевые чтения — только по явным действиям; при повторе того же запроса
не создаётся новая привязка. В запросах и ответах нет API-ключей, кодов
выдачи, содержимого карточки или данных покупателя.

Продавец и владелец сервиса вправе явно отозвать уже одобренную привязку;
отзыв неизменяем и исключает её из дальнейшего применения. При смене
учётных данных состояние показывается как недоступное, даже если старое
решение о совпадении сохраняется для аудита. Повторный отзыв идемпотентен.

### Условия выключенного правила

После проверки привязки продавец может задать максимальную стоимость
закупки (в RUB), минимальную прибыль, суточный бюджет и количество заказов,
максимальный возраст оплаты. В интерфейсе первого проверенного маршрута
условие отказа — STOP; переключение на другой маршрут не обещается.
Подтверждение продавца атомарно с записью выключенной версии.
Владелец сервиса отдельно проверяет именно эту версию условий, свежую
карточку и точный SKU. Изменение условий создаёт новую версию, прежнее
подтверждение не переносится. Отзыв привязки или смена учётных данных
делает правило недоступным. Повтор сохранённого запроса не опрашивает
Playerok заново. Ни одна проверка или настройка не включает правило,
не создаёт заказ и не резервирует деньги: активация требует проверенного
источника оплаты и отдельного разрешения.

Проверка доступна сразу в «Закупки → Заказы → Проверка оплаты для
автозакупки»: вставьте ссылку Playerok или UUID своей сделки, выбор
карточки не нужен. Сервер принимает UUID, определяет item_id только из
того же аутентифицированного MyItem и сверяет текущий выбранный аккаунт
и право чтения статистики продаж. Старый параметр item_id, если передан,
должен совпадать. Статусы SENT и CONFIRMED допускаются только для
диагностики документированного списка продаж того же статуса; они не
считаются текущим PAID и не разрешают закупку.

### Ошибка дополнительной сверки

Если основной запрос сделки не завершился, результат указывает конкретный
этап без исходных сообщений API. Если получена собственная исходящая сделка,
но дополнительная сверка списка продаж вернула временную ошибку, 403, 429
или таймаут, отображаются только уже проверенные признаки сделки и причина
отсутствия второй сверки. Это не подтверждает дату оплаты или возможность
закупки. Ошибка авторизации либо изменение магазина/ключа отменяет весь
результат; повторной закупки и списаний нет.

### Единый захват маршрута исполнения

Для точного ID оплаченной сделки журнал закупки и существующая автовыдача
используют одну долговечную блокировку по продавцу, проверенному аккаунту
Playerok и сделке, независимо от повторного подключения магазина.
Атомарный резерв может перевести только собственный предварительный
захват listener в «закупка» в той же FULL-транзакции, что и денежный hold.
Предыдущая выдача/аренда, другой захват или необработанный исход запрещают
новый резерв; старый журнал выдачи лицензии владельца не привязан к магазину,
поэтому совпадение точного ID сделки также блокирует второй маршрут; созданный резерв запрещает новые записи старых маршрутов.
История не очищается при ретенции, переподключении или возврате.
Ручные несвязанные покупки остаются в отдельном namespace.
Это защита от двойного исполнения, не разрешение на запуск автозакупки:
правило и доказательство оплаты по-прежнему обязательны, активировать
списание или выдачу этим изменением невозможно.

### Atomic daily rule budget (internal ledger only)

The budget is calculated against the immutable hold journal in RUB, in a UTC
calendar day, across **all versions of the exact seller/account/card rule**.
A failed or refunded attempt still counts its original reserved cap and one
attempt on that day (the actual financial balance is reconciled separately).
An unresolved older hold continues to reduce available balance. Unattributed raw
paid holds make the budget unknown; manual/intent purchases affect available
balance but do not use a card's daily attempt budget.

A future paid executor can use the same durable reservation transaction to
check the current reviewed rule, its exact seller binding, daily amount/count
and per-order cap, insert the shared fulfillment marker, reserve seller funds,
and attribute the hold to that rule and exact destination digest. A competing
worker cannot spend the same residual budget. A replay with altered attribution
is rejected. This is an internal accounting guard, not an activation or a
supplier submission permission. The rules remain stopped; actual payment,
merchant funding, exact current SKU/price, rights and a separate live activation
are still required at the production boundary.

### Paid voucher receipt and delivery (YuPay Merchant v2)

A durable paid-sale claim can register a separate provider journal in the **same**
RUB hold transaction, tied to the original rule, exact SKU, merchant, USD cap,
target fingerprint and current funding policy. The target fingerprint v2 also
pins the exact verified RUB credit in kopecks; changing the amount for the
same transaction cannot release the previously procured code. Fractional
kopecks and older unversioned targets fail closed for manual review. The manual seller reveal path
cannot load these paid-sale vouchers. The merchant funding checkpoint now
includes both manual and paid order journals, so an ambiguous order on either
path blocks a new merchant charge until authenticated reconciliation.

The receipt sink uses the existing exact Merchant v2 authenticated GET, including
lost POST response recovery by the original operation ID. A 404, unrelated
merchant/order, partial refund or conflicting evidence remains UNKNOWN. A full
verified refund releases the hold; a delivered single voucher captures the actual
verified landed RUB cost (not necessarily the reserved maximum) and stores only
an encrypted artifact reference and digest.

The internal delivery handoff requires a trusted fresh payment observation,
the same approved rule, authenticated seller client and exact deal/chat/amount
and local PAID row. A FULL-synchronous one-time handoff claim is persisted before
the voucher is read or sent; the capture and absence of reversal are checked
again. The hold immutably pins the rule slot's monotonic STOP generation.
Every explicit STOP or rule replacement advances it, even in the same second
or with a regressing wall clock. The claim and final SDK dispatch require the
same generation; the actual Playerok adapter rechecks after awaited write
and rate admission, before invoking the chat SDK. A request already handed to
the SDK cannot be recalled. An ambiguous send, crash or changed target is never
automatically retried.
No buyer or voucher plaintext is stored in the delivery journal. A successful
chat send is not automatic Playerok deal confirmation; the marketplace status is
not guessed or mutated by this handoff.

The internal single-submission coordinator now links the verified plan to
the actual Merchant v2 transport: the exact rule, shop, current paid evidence,
authoritative other expenses, budget, route, funding policy and price are
rechecked inside the winning durable reservation; the final generation and
scope are rechecked immediately before provider POST. Credential, rule and
payment scope are also checked after key lookup and before/after each final
merchant brand/profile read; a revoked scope cannot start a hold. The same
guard covers ordinary manual checkout, including after the durable hold: no
POST on revocation, exactly one local no-send release. Receipt reconciliation
re-checks the current seller and operator credential before/after profile and
order GET, including before persisting the receipt. An intentional rotation
before a retry may recover only the same verified merchant; a rotation during
I/O leaves the hold unresolved, never retries POST. The acknowledged
provider pin is persisted before receipt reconciliation. A documented
price refusal or local pre-dispatch denial releases the hold exactly once;
any ambiguous submission stays UNKNOWN and is reconciled by the original
operation ID, never submitted again.

The trusted production payment/expense adapters, explicit activation and
listener entrypoint are **not installed**. The existing rule loader and schema
keep all rules stopped, so enabling manual purchases cannot enable automatic
ones. The private transport bridge is tested with synthetic guards and
HTTP MockTransport only; no live orders.


### Проверка цены и баланса перед автозакупкой

В «Закупки → Заказы → Мои правила автозакупки» у проверенного
выключенного правила нажмите «Проверить цену и баланс». Выбранный
магазин, версия правила, обе стороны привязки и права сверяются до
и после чтения. Для YuPay читается реальный точный SKU и профиль
операторского merchant, а не справочная цена каталога; номинал,
регион, наличие и поля выдачи не должны расходиться с утверждённым
соответствием. Финансирование и полная стоимость в RUB используют
последнюю действующую подтверждённую политику и сверенный депозит.
Если поставщик недоступен, баланс не сверяется или изменились
условия/ключ, предложение не выдаётся за готовое.

Показан доступный баланс продавца в TG_BOT и использованный суточный
бюджет (по UTC), с учётом зарезервированных средств, независимо от
версий правила. Проверяется предел заказа, дневная сумма/количество
и наличие средств у поставщика; неизвестный бюджет не считается
достаточным. Результат относится к моменту проверки, не разрешает
списание. Если текущая карточка содержит цену и продавец явно указал
комиссии продажи и вывода, отдельно показывается прогноз маржи:
комиссия продажи от цены, вывод от остатка после комиссии, затем
подтверждённая полная стоимость закупки. Это прогноз по текущим
настройкам, не фактическая прибыль и не доказательство оплаты.
Изменение цены не меняет идентичность карточки, но обновляет прогноз.
Без точного подтверждённого оплаченного заказа нет фактической прибыли
по сделке, а кнопки включения и закупки отсутствуют. Проверка только
читает данные, не резервирует деньги и не отправляет товар.

### История автоматических заказов

В «Закупки → Заказы → История автозакупок YuPay» отдельно показаны
финансовый журнал, состояние заказа у поставщика и состояние отправки.
Владелец сервиса видит сводку по продавцам, продавец — только собственные
заказы. Сумма резерва и фактическое списание не смешиваются; неизвестный
исход, остановленная выдача и отмена покупки отображаются явно.
История читает только сохранённые записи, не опрашивает поставщика,
не раскрывает код, не повторяет покупку/отправку и не меняет баланс.
