"""Bitrix24Connector — коннектор Bitrix24 (коробка) для Интелбит.Фловеон (ADR-006).

Композиция четырёх доменных адаптеров поверх общего Bitrix24Client. Реализует
контракт `ConnectorPlugin` из floweon-sdk: lifecycle (init/start/stop/health_check/
reload) + read/write. Дополнительно — subscribe (приём исходящих вебхуков коробки).

Все методы idempotent относительно retry; in-memory state между вызовами не держим
(клиент открывает/закрывает соединение на каждый запрос).
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import httpx
from floweon_sdk import ConnectorPlugin, PluginManifest, PluginType
from floweon_sdk.connector import PluginContext, PluginHealth
from intelbit_bitrix24_client import Bitrix24Client

from intelbit_floweon_connector_bitrix24._version import __version__
from intelbit_floweon_connector_bitrix24.domains.catalog import CatalogDomain
from intelbit_floweon_connector_bitrix24.domains.companies import CompaniesDomain
from intelbit_floweon_connector_bitrix24.domains.deals import DealsDomain
from intelbit_floweon_connector_bitrix24.domains.leads import LeadsDomain
from intelbit_floweon_connector_bitrix24.domains.properties import ProductProperties
from intelbit_floweon_connector_bitrix24.domains.sources import SourcesDomain, parse_pairs
from intelbit_floweon_connector_bitrix24.domains.stock import StockDomain
from intelbit_floweon_connector_bitrix24.domains.sync import CatalogSync
from intelbit_floweon_connector_bitrix24.webhooks import (
    Bitrix24WebhookReceiver,
    ConfigurationError,
)

_UPSERT_ENTITIES = frozenset({"product", "price", "store_product"})
# Пакетные операции над товарами по значению свойства (4-17-30).
_PROPERTY_ENTITIES = frozenset(
    {"product_property_sync", "store_product_sync", "product_by_property"}
)
# Пакетная синхронизация каталога по xml_id из учётной системы.
_XML_SYNC_ENTITIES = frozenset({"product_sync", "price_sync", "stock_sync"})
PRODUCT_NOT_FOUND = "product_not_found"

logger = logging.getLogger(__name__)

_MANIFEST = PluginManifest(
    id="intelbit.floweon.connector.bitrix24",
    version=__version__,
    plugin_type=PluginType.CONNECTOR,
    name="Bitrix24 Connector",
    description="Коннектор Bitrix24 (CRM + Торговый каталог) для Интелбит.Фловеон",
    author="ООО Интелбит",
    license="Apache-2.0",
)


def _flag(value: Any, default: bool) -> bool:
    """Булево из конфига: после подстановки ${ENV} значения приходят строками."""
    if value is None or value == "":
        return default
    if isinstance(value, str):
        return value.strip().lower() not in ("0", "false", "no", "off")
    return bool(value)


def _resolve_tls(cfg: dict[str, Any]) -> tuple[bool, str | None]:
    """(verify, ca_bundle) для клиента — по образцу коннектора SAP (4-17-23).

    Непустой `ca_bundle` важнее `verify_ssl`; пустая строка (`${BITRIX_CA_BUNDLE:-}`
    без значения) — «не задан». Отключение проверки — только с `allow_insecure_tls`.

    Raises:
        ConfigurationError: файла CA нет или `verify_ssl=false` без `allow_insecure_tls`.
    """
    ca_bundle = str(cfg.get("ca_bundle") or "").strip() or None
    if ca_bundle is not None:
        if not Path(ca_bundle).is_file():
            raise ConfigurationError(f"ca_bundle: файл корпоративного CA не найден: {ca_bundle}")
        return True, ca_bundle
    if not _flag(cfg.get("verify_ssl"), True):
        if not _flag(cfg.get("allow_insecure_tls"), False):
            raise ConfigurationError(
                "verify_ssl=false запрещён без allow_insecure_tls=true "
                "(или укажите ca_bundle с корпоративным CA)"
            )
        logger.warning(
            "Bitrix24: проверка TLS-сертификата ОТКЛЮЧЕНА (allow_insecure_tls=true) — "
            "допустимо только для LAN-стенда"
        )
        return False, None
    return True, None


class Bitrix24Connector(ConnectorPlugin):
    """Коннектор Bitrix24-коробки: контрагенты, материалы+цены, остатки, сделки."""

    manifest = _MANIFEST

    def __init__(
        self,
        config: dict[str, Any],
        _transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.config = config
        self._transport = _transport
        self._build()

    def _build(self) -> None:
        cfg = self.config
        verify, ca_bundle = _resolve_tls(cfg)
        self._client = Bitrix24Client(
            str(cfg["webhook_base_url"]),
            rps=float(cfg.get("rate_limit_rps", 2.0)),
            timeout=float(cfg.get("timeout", 30.0)),
            verify=verify,
            ca_bundle=ca_bundle,
            _transport=self._transport,
        )
        self.companies = CompaniesDomain(self._client)
        self.catalog = CatalogDomain(
            self._client,
            iblock_id=cfg.get("iblock_id"),
            price_type_id=cfg.get("price_type_id"),
        )
        responsible = str(cfg.get("documents_responsible_id") or "").strip()
        self.stock = StockDomain(
            self._client,
            document_currency=str(cfg.get("document_currency") or "RUB"),
            documents_responsible_id=int(responsible) if responsible else None,
        )
        self.deals = DealsDomain(self._client)
        self.leads = LeadsDomain(self._client)
        self.properties = ProductProperties(
            self.catalog, self.stock, dict(cfg.get("product_properties") or {})
        )
        self.webhooks = Bitrix24WebhookReceiver(cfg.get("event_secret"))
        self.sources = SourcesDomain(
            self._client,
            self.companies,
            parse_pairs(cfg.get("requisite_presets")),
            iblock_id=cfg.get("iblock_id"),
        )
        self.sync = CatalogSync(
            self._client,
            self.catalog,
            self.stock,
            self.properties,
            parse_pairs(cfg.get("warehouse_stores")),
        )
        self._custom_fields = _custom_fields(cfg.get("custom_fields"))

    # --- lifecycle (ADR-006) --------------------------------------------- #

    async def init(self, context: PluginContext) -> None:
        self.config = context.config
        self._build()

    async def start(self) -> None:
        """Ресурсы создаются лениво на каждый вызов клиента — стартовать нечего."""

    async def stop(self) -> None:
        """Соединения не держим между вызовами — освобождать нечего."""

    async def health_check(self) -> PluginHealth:
        """Вердикт по конфигу: без `webhook_base_url` — `blocked`, иначе `ok`.

        Портал не опрашивается: у клиента таймаут и повторы больше бюджета проверки ядра.
        """
        if not self.config.get("webhook_base_url"):
            return PluginHealth(
                healthy=False,
                message="webhook_base_url не задан",
                level="blocked",
                reasons=[{"code": "not_configured", "message": "webhook_base_url не задан"}],
            )
        return PluginHealth(healthy=True, message="", level="ok")

    # --- read / write (ConnectorPlugin) ---------------------------------- #

    async def read(self, entity: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        """Прочитать записи сущности. `params.id` → одиночный get, иначе list."""
        params = params or {}
        entity_id = params.get("id")
        filter_ = params.get("filter")
        select = params.get("select")

        if entity == "company":
            if entity_id is not None:
                return [self._alias_in("company", await self.companies.get(entity_id))]
            rows = await self.companies.list_records(self._alias_out("company", filter_), select)
            return [self._alias_in("company", r) for r in rows]
        if entity == "counterparty_source":
            company_id = params.get("company_id", entity_id)
            return [await self.sources.counterparty_source(str(company_id or ""))]
        if entity == "deal_order_source":
            deal_id = params.get("deal_id", entity_id)
            return [await self.sources.deal_order_source(str(deal_id or ""))]
        if entity == "requisite":
            return await self.companies.list_requisites(params["company_id"])
        if entity == "bank_detail":
            return await self.companies.list_bank_details(params["company_id"])
        if entity == "lead":
            return [await self.leads.get(str(entity_id or ""))]
        if entity == "subject":
            return [await self._subject(str(params.get("entity", "")), params.get("entity_id"))]
        if entity == "product":
            if entity_id is not None:
                return [await self.catalog.get(entity_id)]
            return await self.catalog.list_records(filter_, select)
        if entity == "price":
            return await self.catalog.list_prices(params.get("product_id"))
        if entity == "store":
            if entity_id is not None:
                return [await self.stock.get_store(entity_id)]
            return await self.stock.list_stores(filter_)
        if entity == "store_product":
            return await self.stock.list_stock(params.get("store_id"), params.get("product_id"))
        if entity == "deal":
            if entity_id is not None:
                return [self._alias_in("deal", await self.deals.get(entity_id))]
            rows = await self.deals.list_records(self._alias_out("deal", filter_), select)
            return [self._alias_in("deal", r) for r in rows]
        if entity == "deal_productrows":
            return await self.deals.get_productrows(params["deal_id"])
        raise ValueError(f"Неизвестная сущность для read: {entity!r}")

    async def write(self, entity: str, data: dict[str, Any]) -> dict[str, Any]:
        """Записать сущность.

        Два контракта:
        - `data.op` ∈ {add, update, delete}, поля — в `data.fields` (прежний);
        - каноническая запись маппинга пресета (без ключей `fields` и `op`) для
          `product`, `price`, `store_product` — upsert по `code` товара.
          Явный `op` (например, `{"op": "delete", "id": 5}`) — всегда прежний контракт.
        """
        if "fields" not in data and "op" not in data and entity in _UPSERT_ENTITIES:
            return await self._upsert(entity, data)
        if entity in _PROPERTY_ENTITIES:
            return await self._by_property(entity, data)
        if entity in _XML_SYNC_ENTITIES:
            items = [i for i in list(data.get("items") or []) if isinstance(i, dict)]
            if entity == "product_sync":
                return await self.sync.product_sync(items)
            if entity == "price_sync":
                return await self.sync.price_sync(items)
            scope = data.get("scope")
            return await self.sync.stock_sync(
                items,
                scope=[str(x) for x in scope] if isinstance(scope, list) else None,
                full=_flag(data.get("full"), False),
            )
        op = data.get("op", "add")
        fields = data.get("fields", {})
        entity_id: Any = data.get("id")

        if entity == "company":
            fields = self._alias_out("company", fields) or {}
            return await self._crud(self.companies, op, entity_id, fields)
        if entity == "requisite":
            if op == "add":
                return {"id": await self.companies.add_requisite(fields)}
            if op == "update":
                return {"updated": await self.companies.update_requisite(entity_id, fields)}
            raise ValueError(f"requisite не поддерживает op={op!r}")
        if entity == "product":
            return await self._catalog_write(op, entity_id, fields)
        if entity == "price":
            if op == "add":
                return {"id": await self.catalog.add_price(fields)}
            if op == "update":
                return {"updated": await self.catalog.update_price(entity_id, fields)}
            raise ValueError(f"price не поддерживает op={op!r}")
        if entity == "store_product":
            if op == "add":
                return {"id": await self.stock.add_stock(fields)}
            if op == "update":
                return {"updated": await self.stock.update_stock(entity_id, fields)}
            raise ValueError(f"store_product не поддерживает op={op!r}")
        if entity == "deal":
            fields = self._alias_out("deal", fields) or {}
            return await self._crud(self.deals, op, entity_id, fields)
        if entity == "deal_productrows":
            return {"updated": await self.deals.set_productrows(data["deal_id"], data["rows"])}
        raise ValueError(f"Неизвестная сущность для write: {entity!r}")

    async def subscribe(self, headers: dict[str, str], body: bytes) -> dict[str, Any]:
        """Приём исходящего вебхука коробки → канонический Event с idempotency-key."""
        return self.webhooks.parse_event(body)

    # --- субъект события и товары по свойству (4-17-30) ------------------ #

    async def _subject(self, entity: str, entity_id: Any) -> dict[str, Any]:
        """Карточка CRM, к которой относится событие: компания (или лид без компании).

        Событие лида, реквизита или банковского реквизита сводится к компании; для лида
        добавляется семантика стадии. Сущность не найдена/не компании → company_id пуст.
        """
        entity_id = str(entity_id or "")
        result: dict[str, Any] = {"source": entity, "company_id": "", "lead_id": ""}
        if entity == "lead":
            lead = await self.leads.get(entity_id)
            result.update(
                lead_id=entity_id,
                lead_semantics=lead["status_semantics"],
                company_id=lead["company_id"],
            )
        elif entity == "company":
            result["company_id"] = entity_id
        elif entity == "requisite":
            result["company_id"] = await self.companies.requisite_company_id(entity_id)
        elif entity == "bankdetail":
            result["company_id"] = await self.companies.bank_detail_company_id(entity_id)
        else:
            raise ValueError(f"subject: неизвестная сущность события {entity!r}")
        if result["company_id"]:
            result.update(entity="company", entity_id=result["company_id"])
        else:
            result.update(entity=entity, entity_id=entity_id)
        return result

    async def _by_property(self, entity: str, data: dict[str, Any]) -> dict[str, Any]:
        if entity == "product_property_sync":
            return await self.properties.sync(
                str(data["key_property"]),
                str(data["value_property"]),
                list(data.get("items") or []),
                str(data.get("key_field", "key")),
                str(data.get("value_field", "value")),
                int(data.get("sample_size", 20)),
            )
        if entity == "store_product_sync":
            store_id = self.config.get("store_id")
            if store_id is None or store_id == "":
                raise ValueError(
                    "store_product_sync: в конфиге коннектора не задан store_id (склад остатков)"
                )
            return await self.properties.sync_stock(
                str(data["key_property"]),
                list(data.get("items") or []),
                int(store_id),
                data.get("scope_property") or None,
            )
        # product_by_property
        return await self.properties.upsert(
            str(data["key_property"]),
            str(data.get("key") or ""),
            str(data.get("name") or ""),
            dict(data.get("properties") or {}),
        )

    # --- upsert по code (пресет b24-sap, 4-17-25) ------------------------- #

    async def _upsert(self, entity: str, data: dict[str, Any]) -> dict[str, Any]:
        # Служебные ключи ядра (_mode, _idempotency_key) и пустые значения не пишем.
        record = {k: v for k, v in data.items() if not k.startswith("_") and v is not None}
        code = record.get("code")
        if code in (None, ""):
            raise ValueError(f"upsert {entity}: поле code обязательно")
        code = str(code)
        if entity == "product":
            existing = await self.catalog.list_records({"code": code})
            if existing:
                product_id = int(existing[0]["id"])
                await self.catalog.update(product_id, record)
                return {"id": product_id, "op": "update", "code": code}
            return {"id": await self.catalog.add(record), "op": "add", "code": code}

        product_id = await self._product_id_by_code(code)
        if entity == "price":
            fields = {"product_id": product_id}
            fields.update({k: record[k] for k in ("price", "currency") if k in record})
            prices = await self.catalog.list_prices(product_id)
            if prices:
                price_id = int(prices[0]["id"])
                await self.catalog.update_price(price_id, fields)
                return {"id": price_id, "op": "update", "code": code}
            return {"id": await self.catalog.add_price(fields), "op": "add", "code": code}

        # store_product
        store_id = self.config.get("store_id")
        if store_id is None or store_id == "":
            raise ValueError(
                "upsert store_product: в конфиге коннектора не задан store_id (склад остатков)"
            )
        if record.get("amount") in (None, ""):
            # Пустое количество — не «ноль»: иначе документ списания обнулил бы склад.
            raise ValueError(f"upsert store_product: нет amount у товара {code!r}")
        result = await self.stock.set_amount(
            int(store_id),
            product_id,
            float(record["amount"]),
            title=f"Фловеон: остаток {code}",
        )
        return {**result, "code": code}

    async def _product_id_by_code(self, code: str) -> int:
        products = await self.catalog.list_records({"code": code})
        if not products:
            # Метка product_not_found — для on_error_match пресета: ветка ошибки данных
            # ловит только её, прочие ошибки — сбой шага.
            raise ValueError(
                f"{PRODUCT_NOT_FOUND}: товар с code {code!r} не найден в каталоге Bitrix24"
            )
        return int(products[0]["id"])

    # --- пользовательские поля (custom_fields) ---------------------------- #

    def _alias_in(self, entity: str, record: dict[str, Any]) -> dict[str, Any]:
        """UF_* ответа → канонические имена пресета."""
        inverse = {uf: canon for canon, uf in self._custom_fields.get(entity, {}).items()}
        return {inverse.get(k, k): v for k, v in record.items()}

    def _alias_out(self, entity: str, data: dict[str, Any] | None) -> dict[str, Any] | None:
        """Канонические имена пресета → UF_* для записи и фильтра."""
        if not data:
            return data
        aliases = self._custom_fields.get(entity, {})
        return {aliases.get(k, k): v for k, v in data.items()}

    # --- helpers ---------------------------------------------------------- #

    async def _crud(
        self,
        domain: CompaniesDomain | DealsDomain,
        op: str,
        entity_id: Any,
        fields: dict[str, Any],
    ) -> dict[str, Any]:
        if op == "add":
            return {"id": await domain.add(fields)}
        if op == "update":
            return {"updated": await domain.update(entity_id, fields)}
        if op == "delete":
            return {"deleted": await domain.delete(entity_id)}
        raise ValueError(f"Неизвестная операция write: {op!r}")

    async def _catalog_write(
        self, op: str, entity_id: Any, fields: dict[str, Any]
    ) -> dict[str, Any]:
        if op == "add":
            return {"id": await self.catalog.add(fields)}
        if op == "update":
            return {"updated": await self.catalog.update(entity_id, fields)}
        raise ValueError(f"product не поддерживает op={op!r}")


def _custom_fields(value: Any) -> dict[str, dict[str, str]]:
    """`custom_fields` конфига: {company|deal: {canon: UF_*}}; пустые UF пропускаются."""
    if not isinstance(value, dict):
        return {}
    result: dict[str, dict[str, str]] = {}
    for entity, aliases in value.items():
        if isinstance(aliases, dict):
            clean = {str(k): str(v).strip() for k, v in aliases.items() if str(v or "").strip()}
            if clean:
                result[str(entity)] = clean
    return result
