# Changelog

## [Unreleased]

## [0.6.2] — 2026-12-24 — события в одну секунду и токен вебхука

### Исправлено

- Вторая правка сущности в ту же секунду терялась: ключ идемпотентности строился по `ts`
  (в секундах), ядро принимало её за повтор. Если модуль коробки `intelbit.floweon` (0.1.2+)
  передал `floweon_event_id`, он входит в ключ; повтор доставки несёт тот же ID. Без поля
  (модуль старше, доставка через облако) ключ и ограничение прежние.

### Безопасность

- `raw` события больше не содержит раздел `auth`: `application_token` исходящего вебхука
  попадал в базу шины открытым текстом. Ранее сохранённые записи обновление не чистит.

## [0.6.1] — 2026-12-15 — версия манифестов плагинов

### Исправлено

- Манифесты плагинов (`Bitrix24Connector`, `Bitrix24TasksNotifier`) и
  `manifest/connector-manifest.yaml` в 0.6.0 остались с версией `0.5.0` — ядро показывало её.
  Версия манифестов берётся из `__version__` (модуль `_version`), YAML сверяется тестом.

## [0.6.0] — 2026-12-15 — SDK v0.4.0 и уровни health_check

### Изменено

- SDK `intelbit-floweon-sdk` `v0.3.1` → `v0.4.0`: ядро и коннектор 1С уже на нём, общий
  пресет ставится в одно окружение без обходов.
- `health_check` коннектора и уведомителя отдаёт уровень SDK 0.4.0 и причины:
  без `webhook_base_url` — `blocked` с `not_configured`; уведомитель, который пишет
  комментарии в форум задачи, — `warning` с `comments_forum` (раньше — `healthy`
  с текстом в `message`; текст `message` прежний). Портал в проверке не опрашивается.

## [0.5.0] — 2026-12-09

Под пресет интеграции 1С ↔ Bitrix24: контрагент из компании, заказ из сделки, каталог,
цены и остатки по `XML_ID` товара.

### Добавлено

- Чтение `counterparty_source` (`company_id` или `id`): компания, реквизит с ИНН, правовая
  форма и страна — из шаблона реквизита (`requisite_presets` конфига: ID шаблона → форма;
  страна — `COUNTRY_ID` шаблона через `crm.requisite.preset.countries`), юридический адрес
  (`crm.address.list`), банковские счета; `problems` — чего не хватает, по-русски.
- Чтение `deal_order_source` (`deal_id` или `id`): сделка и товарные строки с `xml_id` товара
  (вариации — `catalog.product.offer.list`), цена до скидки (`PRICE_BRUTTO`) и процент скидки
  (`DISCOUNT_RATE`); числа — строками Decimal; `problems` и `subject` (привязка задачи к сделке).
- Пакетная запись по `xml_id`: `product_sync` (наименование, артикул в свойство `sku`, единица
  по коду ОКЕИ — `catalog.measure.list`, НДС — `catalog.vat.list`, архив → `active=N`;
  неизвестные единицы — в `unknown_units`), `price_sync` (базовая цена; `price=null` не
  обнуляет цену), `stock_sync` (остаток склада коробки = доступно, отрицательное → 0 и строка
  в `negative`; склады по `warehouse_stores`; свойства товара `onec_on_hand`, `onec_reserved`
  — суммы по строкам товара). У каждой — строка сводки `line`.
- `stock_sync`: `scope` (товары, которые `items` описывают полностью — склад без строки
  доводится до 0, свойства — до сумм, нет строк — 0) и `full` (полная выгрузка: в scope
  входят все товары 1С с ненулевым остатком на сопоставленных складах); в ответе `zeroed`.
  Нужно потому, что выгрузка остатков 1С не выводит пары с нулём во всех полях.
- `custom_fields` конфига: канонические имена пользовательских полей компании и сделки ↔
  `UF_CRM_*` при чтении и записи.
- Мок: шаблоны реквизитов и страны, адреса, единицы, ставки НДС, фильтр-массив (IN), набор
  данных пресета 1С ↔ Bitrix24 (см. docstring `tests/mock_bitrix24.py`).

### Изменено

- `StockDomain.set_amount` считает разницу остатка в `Decimal` (принимает строку, Decimal или
  число); в API уходит целое число или float.

## [0.4.1] — 2026-12-06

Публичный перевыпуск с новой историей: из документации и комментариев убраны сведения о заказчиках. Код и поведение — как в 0.4.0.

## [0.4.0] — 2026-10-29

Под пресет интеграции Bitrix24 ↔ SAP: клиент SAP из успешного лида, товар по REF,
«текущий материал».

### Добавлено

- Чтение `lead` (с семантикой стадии `S`/`F`/`P` из `crm.status.list` `ENTITY_ID=STATUS`, а
  не по ID стадии), `bank_detail` (банковские реквизиты реквизита с ИНН) и `subject` —
  событие лида/компании/реквизита/банковского реквизита → компания (`company_id`,
  `lead_id`, `lead_semantics`, карточка для привязки задачи).
- Вебхуки `ONCRMLEADADD/UPDATE`, `ONCRMREQUISITEADD/UPDATE`, `ONCRMBANKDETAILADD/UPDATE`.
- Пакетные операции товаров по свойству инфоблока (конфиг `product_properties`, псевдонимы
  пресета → `PROPERTY_<ID>`): `product_property_sync` (запись только изменившихся значений;
  отчёт `changed`/`without_value`/`missing`), `store_product_sync` (остаток по ключевому
  свойству), `product_by_property` (карточка без дублей). Запись свойства — объектом
  `{value, valueId}` с проверкой чтением (`property_write_lost`): строку коробка молча
  обнуляет.

### Изменено

- Мок: лиды, стадии, банковские реквизиты, товары со свойствами, `crm.requisite.update`
  действительно меняет реквизит.
- Неподдерживаемое событие с верным `application_token` (напр. `ONCRMLEADDELETE`, лишнее в
  исходящем вебхуке) — не отказ, а `{"ignored": true, "event": …}`: шина отвечает 200 и не
  публикует. Отказ 4xx останавливал очередь модуля `intelbit.floweon` (досылка по порядку)
  — стенд 30.10. Токен проверяется до имени события.

## [0.3.1] — 2026-10-25

Расхождения мока с реальной коробкой «Корпоративный портал» 26.800 (BitrixVM, стенд
4-17-28). Коннектор приведён к коробке, мок — к коннектору и коробке.

### Исправлено

- `catalog.product.list`: коробка требует `id` и `iblockId` в `select` («Required select
  fields») — upsert по `code` падал на поиске товара. Select по умолчанию — стандартные
  поля, обязательные добавляются всегда. Поле `xml_id` ↔ `xmlId`.
- `catalog.price.add/update` отвечают под ключом `price`, а не `element` — id записи
  берётся из любой обёртки ответа.
- Остатки: `catalog.storeproduct.add/update` на коробке нет. При складском учёте
  (`catalog.document.mode.status` = `Y`) upsert `store_product` доводит остаток
  документом: разница с текущим → оприходование `S` или списание `D`, проведение
  `conduct`, при сбое непроведённый документ удаляется; без изменений — `noop`. Без
  учёта — `quantity` товара. Новые ключи конфига: `documents_responsible_id`
  (обязателен для документов, иначе «Required fields: responsibleId»),
  `document_currency` (по умолчанию RUB). Заголовок документа — «Фловеон: остаток <code>».
- Upsert `store_product`: пустой `amount` — ошибка (раньше 0 → документ списания обнулял
  склад); товар без карточки — `ValueError` с меткой `product_not_found: …` (для
  `on_error_match` пресета). Откат непроведённого документа — при любом исключении,
  включая отмену. `select` товара по умолчанию — все поля `fieldmaps.PRODUCT`.
- Реквизиты: коробка сама создаёт пустой реквизит вместе с компанией — `read requisite`
  отдаёт реквизиты с ИНН первыми.
- Нотификатор: v3-чат задачи при вебхуке без scope `tasks`
  (`…INSUFFICIENTSCOPEEXCEPTION` или `insufficient_scope`; `tasks.task.*` v2 при этом работают со scope `task`)
  откатывается на форум задачи с причиной в health (`comments_channel=forum (…)`) и предупреждением в лог при первом откате (health наружу не виден).

### Мок

- `catalog.product.list` без `select` — ошибка коробки; `catalog.price.*` → `price`;
  `catalog.storeproduct.add/update` — ошибка 22002; документы `catalog.document.*`
  (`create_app(inventory_mode=True)` по умолчанию); `crm.company.add` и e2e-сид — с пустым
  «автоматическим» реквизитом; `create_app(v3_scope=False)`; `/_fail` для любого метода.

## [0.3.0] — 2026-10-02

### Добавлено

- Идемпотентное создание задач: тег `fl-<sha1(ключа дедупа)[:10]>` и `find(dedup_key)` —
  если ответ на `tasks.task.add` потерян (502 прокси, таймаут), ядро находит уже созданную
  задачу вместо дубля. Мок: фильтр `tasks.task.list` по `TAG`, хук `POST /_fail`
  (`after_store` — задача сохранена, ответ 502).

- Нотификатор `Bitrix24TasksNotifier` (entry point `floweon.notifiers` →
  `intelbit.notifier.bitrix24_tasks`): проблемы шины Фловеона — задачами Bitrix24 (4-17-27).
  - `notify(mode=create)` — `tasks.task.add`: `TITLE` (≤ 250), `DESCRIPTION` (BBCode
    экранирован), `RESPONSIBLE_ID`, `GROUP_ID`, `DEADLINE` (now + `deadline_hours`, ISO с
    таймзоной), `TAGS` (`floweon`, пресет), `UF_CRM_TASK` (привязка к карточке CRM),
    `PRIORITY` 2 для ошибок;
  - `notify(mode=comment)` — сообщение в чат задачи REST v3
    `tasks.task.chat.message.send` (ZWSP-экранирование); без v3 — запасной
    `task.comment.add` (форум, в интерфейсе задачи не виден) и `comments_channel=forum`
    в health;
  - `notify(mode=send)` — `im.message.add` (сводка, ≤ 4000 символов);
  - `status(task_id)` — `tasks.task.get` (`select` ЗАГЛАВНЫМИ), открыта при статусе 2/3/4/6.
- Мок Bitrix24: `tasks.task.add/get/update/list`, `task.comment.add`, `im.message.add`,
  REST v3 `/rest/api/…/tasks.task.chat.message.send`, `create_app(v3_enabled=False)`, хук
  `POST /_tasks/{id}/status`; `/_state` — `tasks`, `task_chat`, `task_forum`, `im_messages`.

### Изменено

- SDK `v0.3.1` (`NotifierPlugin.notify/status`), `intelbit-bitrix24-client` `v0.3.0`
  (`call_v3`, `bbcode`).

## [0.2.2] — 2026-10-02

### Добавлено

- TLS к порталу: `ca_bundle` (корпоративный CA), `verify_ssl`, `allow_insecure_tls` — по
  образцу коннектора SAP; `verify_ssl=false` без `allow_insecure_tls` и отсутствующий файл
  CA → `ConfigurationError`. Зависимость `intelbit-bitrix24-client` `v0.2.0` (параметры
  `verify` / `ca_bundle`). Заметка README «ожидает v0.2» снята (4-17-26).

## [0.2.1] — 2026-10-02

### Изменено

- SDK `intelbit-floweon-sdk` `v0.3.0` (PluginRunner с долгоживущим loop — состояние клиентского
  rate limiter сохраняется между вызовами, фактический rps не замерялся; PluginEntrypoint в SDK) (4-17-25).
- Upsert по `code` для `product`, `price`, `store_product` (запись из маппинга пресета без
  `fields` и без `op`); склад остатков — настройка `store_id`. Явный `op` (`delete`/`update`
  без `fields`) — прежний контракт.
- Мок Bitrix24: фильтры каталога/цен/остатков, `create_app(extended=True)` (4 компании
  для сценариев потока A), `GET /_state`; dev-зависимость `python-multipart`.

## [0.2.0] — 2026-10-02

### Добавлено

- Entry point `intelbit.connector.bitrix24` группы `floweon.connectors`: ядро (`floweon run`)
  находит коннектор по `type` из `connectors/*.yaml` пресета (4-17-24).

### Изменено

- Переименование river → floweon (имя продукта Интелбит.Фловеон, D-1 от 21.07.2026):
  пакет `intelbit_river_connector_bitrix24` → `intelbit_floweon_connector_bitrix24`, dist-имя
  `intelbit-river-connector-bitrix24` → `intelbit-floweon-connector-bitrix24`, репозиторий
  `intelbit-river-connector-bitrix24` → `intelbit-floweon-connector-bitrix24`. Прежнее имя продукта — Интелбит:Река.
- Зависимость `intelbit-floweon-sdk` по git-тегу `v0.2.0` (пакет `floweon_sdk`).
- Зависимость `intelbit-bitrix24-client` — по git-тегу `v0.1.0` вместо path `../intelbit-bitrix24-client`;
  CI больше не делает checkout соседнего репозитория.
