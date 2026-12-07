"""Пакетная синхронизация каталога из учётной системы по `xml_id` товара.

Ключ товара — `XML_ID` (в учётной системе — идентификатор номенклатуры). Пресет
передаёт строки в канонической форме, коннектор сопоставляет их с каталогом одной
выборкой и пишет только изменения:

- `product_sync` — карточка: наименование, артикул, единица (по коду ОКЕИ), НДС, активность;
- `price_sync` — базовая цена (тип цены `price_type_id` конфига);
- `stock_sync` — остаток склада коробки = доступно (`available`, отрицательное → 0)
  и свойства товара «Наличие» / «Резерв» — суммы по строкам товара.

Ответ — счётчики, списки для задач и строка для сводки (`line`).
"""

from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
from typing import Any

from intelbit_bitrix24_client import Bitrix24Client

from intelbit_floweon_connector_bitrix24.domains.catalog import CatalogDomain
from intelbit_floweon_connector_bitrix24.domains.properties import (
    ProductProperties,
    property_value,
)
from intelbit_floweon_connector_bitrix24.domains.sources import decimal_str, is_uuid
from intelbit_floweon_connector_bitrix24.domains.stock import StockDomain

_CHUNK = 50
_PRODUCT_SELECT = ["id", "iblockId", "name", "xmlId", "active", "measure", "vatId"]


def _key(item: dict[str, Any]) -> str:
    return str(item.get("xml_id") or "").strip()


def _flag(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "y", "on")
    return bool(value)


def _unique(values: list[str]) -> list[str]:
    return list(dict.fromkeys(values))


class CatalogSync:
    """Товары, цены и остатки по `xml_id`."""

    def __init__(
        self,
        client: Bitrix24Client,
        catalog: CatalogDomain,
        stock: StockDomain,
        properties: ProductProperties,
        warehouse_stores: dict[str, str],
    ) -> None:
        self._client = client
        self._catalog = catalog
        self._stock = stock
        self._properties = properties
        self._stores = warehouse_stores

    async def _by_xml_id(
        self, xml_ids: list[str], extra: list[str] | None = None
    ) -> dict[str, dict[str, Any]]:
        """Товары каталога по списку `xml_id` (пачками; совпадение перепроверяется)."""
        wanted = sorted(set(xml_ids))
        found: dict[str, dict[str, Any]] = {}
        select = [*_PRODUCT_SELECT, *(extra or [])]
        for start in range(0, len(wanted), _CHUNK):
            chunk = wanted[start : start + _CHUNK]
            for row in await self._catalog.list_records({"xml_id": chunk}, select):
                xml_id = str(row.get("xml_id") or "")
                if xml_id in chunk and xml_id not in found:
                    found[xml_id] = row
        return found

    # --- карточки --------------------------------------------------------- #

    async def _measures(self) -> tuple[dict[str, int], int | None]:
        by_code: dict[str, int] = {}
        default: int | None = None
        async for row in self._client.list_all("catalog.measure.list", {}, result_key="measures"):
            if row.get("code") not in (None, ""):
                by_code[str(row["code"]).strip()] = int(row["id"])
            if str(row.get("isDefault") or "").upper() == "Y":
                default = int(row["id"])
        return by_code, default

    async def _vats(self) -> dict[str, int]:
        """Ставка (`"20"`, `"none"` — без НДС) → id ставки коробки."""
        vats: dict[str, int] = {}
        async for row in self._client.list_all("catalog.vat.list", {}, result_key="vats"):
            rate = row.get("rate")
            key = "none" if rate in (None, "") else decimal_str(rate)
            vats.setdefault(key, int(row["id"]))
        return vats

    async def product_sync(self, items: list[dict[str, Any]]) -> dict[str, Any]:
        sku_field = self._properties.optional_field("sku")
        products = await self._by_xml_id(
            [_key(i) for i in items if _key(i)], [sku_field] if sku_field else []
        )
        measures, default_measure = await self._measures()
        vats = await self._vats()
        counts = {"created": 0, "updated": 0, "deactivated": 0, "unchanged": 0}
        unknown_units: list[str] = []
        for item in items:
            xml_id = _key(item)
            if not xml_id:
                continue
            product = products.get(xml_id)
            archived = _flag(item.get("archived"))
            if archived:
                if product is not None and str(product.get("active") or "Y").upper() != "N":
                    await self._catalog.update(int(product["id"]), {"active": "N"})
                    counts["deactivated"] += 1
                elif product is not None:
                    counts["unchanged"] += 1
                continue
            fields: dict[str, Any] = {"name": str(item.get("name") or "").strip(), "active": "Y"}
            code = str(item.get("measure_code") or "").strip()
            measure = measures.get(code) if code else None
            if measure is None:
                if code or item.get("unit_name"):
                    unit = str(item.get("unit_name") or "").strip()
                    unknown_units.append(f"ОКЕИ {code or '—'}" + (f" ({unit})" if unit else ""))
                measure = default_measure
            if measure is not None:
                fields["measure"] = measure
            vat_rate = str(item.get("vat_rate") or "").strip()
            if vat_rate:
                vat_key = "none" if vat_rate.lower() == "none" else decimal_str(vat_rate)
                if vat_key in vats:
                    fields["vat_id"] = vats[vat_key]
            sku = str(item.get("sku") or "").strip()
            if product is None:
                record = {**_api(fields), "xmlId": xml_id}
                if sku_field and sku:
                    record[sku_field] = {"value": sku}
                await self._catalog.add(record)
                counts["created"] += 1
                continue
            changes = {k: v for k, v in _api(fields).items() if str(product.get(k, "")) != str(v)}
            if sku_field and property_value(product.get(sku_field)) != sku:
                changes[sku_field] = {"value": sku}
            if changes:
                await self._catalog.update(int(product["id"]), changes)
                counts["updated"] += 1
            else:
                counts["unchanged"] += 1
        return {
            **counts,
            "unknown_units": _unique(unknown_units),
            "line": (
                f"Номенклатура 1С: создано {counts['created']}, обновлено {counts['updated']}, "
                f"деактивировано {counts['deactivated']}, без изменений {counts['unchanged']}"
            ),
        }

    # --- цены ------------------------------------------------------------- #

    async def price_sync(self, items: list[dict[str, Any]]) -> dict[str, Any]:
        products = await self._by_xml_id([_key(i) for i in items if _key(i)])
        created = updated = unchanged = 0
        skipped_null: list[str] = []
        without_card: list[str] = []
        for item in items:
            xml_id = _key(item)
            if not xml_id:
                continue
            if item.get("price") in (None, ""):
                skipped_null.append(xml_id)
                continue
            product = products.get(xml_id)
            if product is None:
                without_card.append(xml_id)
                continue
            price = Decimal(decimal_str(item["price"]))
            fields: dict[str, Any] = {"price": float(price)}
            if item.get("currency"):
                fields["currency"] = str(item["currency"])
            prices = await self._catalog.list_prices(int(product["id"]))
            if prices:
                old = prices[0]
                if Decimal(str(old.get("price") or 0)) == price and str(
                    old.get("currency") or ""
                ) == str(fields.get("currency", old.get("currency") or "")):
                    unchanged += 1
                    continue
                await self._catalog.update_price(int(old["id"]), fields)
                updated += 1
            else:
                await self._catalog.add_price({"product_id": int(product["id"]), **fields})
                created += 1
        return {
            "created": created,
            "updated": updated,
            "unchanged": unchanged,
            "skipped_null": _unique(skipped_null),
            "without_card": _unique(without_card),
            "line": (
                f"Цены 1С: обновлено {updated}, добавлено {created}, без изменений {unchanged}, "
                f"цена снята в 1С {len(set(skipped_null))}, нет карточки {len(set(without_card))}"
            ),
        }

    # --- остатки ---------------------------------------------------------- #

    async def stock_sync(
        self,
        items: list[dict[str, Any]],
        scope: list[str] | None = None,
        full: bool = False,
    ) -> dict[str, Any]:
        """Остатки по `xml_id`.

        `scope` — товары, которые `items` описывают полностью: склад из `warehouse_stores`
        без строки в `items` доводится до 0, свойства — суммы по строкам (нет строк — 0).
        Нужен потому, что выгрузка остатков 1С не выводит пары с нулём во всех полях:
        распроданный товар из неё пропадает. `full` — полная выгрузка: в scope входят и все
        товары 1С (`xmlId` — UUID) с ненулевым остатком на сопоставленных складах коробки.
        """
        on_hand_field = self._properties.optional_field("onec_on_hand")
        reserved_field = self._properties.optional_field("onec_reserved")
        extra = [f for f in (on_hand_field, reserved_field) if f]
        by_product: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for item in items:
            if _key(item):
                by_product[_key(item)].append(item)
        scoped = {str(x).strip() for x in scope or [] if str(x or "").strip()}
        if full:
            scoped |= set(by_product) | await self._stocked_xml_ids()
        keys = list(dict.fromkeys([*by_product, *sorted(scoped - set(by_product))]))
        products = await self._by_xml_id(keys, extra)
        written = unchanged = zeroed = 0
        negative: list[str] = []
        unmapped: list[str] = []
        without_card: list[str] = []
        for xml_id in keys:
            rows = by_product.get(xml_id, [])
            name = str(rows[0].get("name") or "").strip() if rows else ""
            product = products.get(xml_id)
            if product is None:
                without_card.append(f"{name} ({xml_id})" if name else xml_id)
                continue
            product_id = int(product["id"])
            label = name or str(product.get("name") or xml_id)
            on_hand_sum = Decimal(0)
            reserved_sum = Decimal(0)
            covered: set[str] = set()
            for row in rows:
                on_hand = Decimal(decimal_str(row.get("on_hand")))
                reserved = Decimal(decimal_str(row.get("reserved")))
                available = Decimal(decimal_str(row.get("available")))
                on_hand_sum += on_hand
                reserved_sum += reserved
                warehouse = str(row.get("warehouse_id") or "").strip()
                store_id = self._stores.get(warehouse)
                if not store_id:
                    unmapped.append(warehouse or "—")
                    continue
                covered.add(str(store_id))
                if available < 0:
                    negative.append(
                        f"{label}: склад {warehouse} доступно {decimal_str(available)} "
                        f"(наличие {decimal_str(on_hand)}, резерв {decimal_str(reserved)})"
                    )
                result = await self._stock.set_amount(
                    int(store_id),
                    product_id,
                    max(available, Decimal(0)),
                    title=f"Фловеон: остаток {label}"[:255],
                )
                if result.get("op") == "noop":
                    unchanged += 1
                else:
                    written += 1
            if xml_id in scoped:
                for store_id in sorted(set(self._stores.values()) - covered):
                    if await self._zero(int(store_id), product_id, label):
                        zeroed += 1
            for field, total in ((on_hand_field, on_hand_sum), (reserved_field, reserved_sum)):
                # Пустое свойство равно нулю: ноль в пустое свойство не пишем.
                if field and (property_value(product.get(field)) or "0") != decimal_str(total):
                    await self._properties.write(
                        product_id, field, decimal_str(total), product.get(field)
                    )
        return {
            "written": written,
            "unchanged": unchanged,
            "zeroed": zeroed,
            "negative": negative,
            "unmapped_warehouses": _unique(unmapped),
            "without_card": _unique(without_card),
            "line": (
                f"Остатки 1С: записано {written}, обнулено {zeroed}, без изменений {unchanged}, "
                f"отрицательный доступный остаток {len(negative)}, "
                f"склады без соответствия {len(set(unmapped))}, "
                f"нет карточки {len(set(without_card))}"
            ),
        }

    async def _zero(self, store_id: int, product_id: int, label: str) -> bool:
        """Довести остаток до 0, если он не 0; True — остаток изменён."""
        rows = await self._stock.list_stock(store_id, product_id)
        if not rows or Decimal(str(rows[0].get("amount") or 0)) == 0:
            return False
        await self._stock.set_amount(
            store_id, product_id, 0, title=f"Фловеон: остаток {label}"[:255]
        )
        return True

    async def _stocked_xml_ids(self) -> set[str]:
        """`xml_id` товаров 1С с ненулевым остатком на сопоставленных складах коробки."""
        product_ids: set[int] = set()
        for store_id in sorted(set(self._stores.values())):
            for row in await self._stock.list_stock(int(store_id)):
                if Decimal(str(row.get("amount") or 0)) != 0:
                    product_ids.add(int(row["product_id"]))
        found: set[str] = set()
        wanted = sorted(product_ids)
        for start in range(0, len(wanted), _CHUNK):
            chunk = wanted[start : start + _CHUNK]
            for row in await self._catalog.list_records({"id": chunk}, ["id", "iblockId", "xmlId"]):
                if is_uuid(row.get("xml_id")):
                    found.add(str(row["xml_id"]).strip())
        return found


# Канонические ключи карточки ↔ поля API catalog.product.* (camelCase).
_API = {"name": "name", "active": "active", "measure": "measure", "vat_id": "vatId"}


def _api(fields: dict[str, Any]) -> dict[str, Any]:
    return {_API.get(k, k): v for k, v in fields.items()}
