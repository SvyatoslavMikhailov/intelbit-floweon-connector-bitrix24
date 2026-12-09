"""Сборка данных CRM для учётной системы: контрагент из компании и заказ из сделки.

Коннектор собирает всё, что нужно учётной системе, одним чтением и сам называет, чего
не хватает (`problems` — по-русски, для задачи ответственному). Решение «создавать или
ставить задачу» принимает процесс пресета.

- `counterparty_source` — компания + реквизит с ИНН + шаблон реквизита (правовая форма и
  страна) + юридический адрес + банковские счета;
- `deal_order_source` — сделка + товарные строки с `xml_id` товара каталога.

Числа сделки и строк — строками `Decimal`: float из JSON коробки не годится для сумм.
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Any

from intelbit_bitrix24_client import Bitrix24Client, Bitrix24Error

from intelbit_floweon_connector_bitrix24 import fieldmaps
from intelbit_floweon_connector_bitrix24.domains.companies import CompaniesDomain

LEGAL_FORMS = frozenset({"legal_entity", "individual_entrepreneur", "individual", "foreign"})
# CRM: тип сущности «реквизит» для адресов и тип адреса «юридический».
_REQUISITE_ENTITY_TYPE = 8
_LEGAL_ADDRESS_TYPE = 6
_UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_DIGITS = re.compile(r"\D")


def parse_pairs(value: Any) -> dict[str, str]:
    """`"a=1,b=2"` или dict → {a: "1", b: "2"}; пустые ключи и значения пропускаются."""
    if isinstance(value, dict):
        pairs = [(str(k), str(v)) for k, v in value.items()]
    else:
        pairs = []
        for part in str(value or "").split(","):
            key, sep, val = part.partition("=")
            if sep:
                pairs.append((key, val))
    return {k.strip(): v.strip() for k, v in pairs if k.strip() and v.strip()}


def decimal_str(value: Any, default: str = "0") -> str:
    """Число коробки (строка/число/None) → строка Decimal без артефактов float."""
    if value is None or value == "":
        return default
    try:
        number = Decimal(str(value).strip())
    except InvalidOperation as exc:
        raise ValueError(f"не число: {value!r}") from exc
    if not number.is_finite():
        raise ValueError(f"не число: {value!r}")
    # Нормализация без экспоненты: 1E+3 → 1000, 12.50 → 12.5.
    text = format(number.normalize(), "f")
    return text if text != "-0" else "0"


def is_uuid(value: Any) -> bool:
    return bool(_UUID.match(str(value or "").strip()))


def _blank(value: Any) -> str | None:
    text = str(value or "").strip()
    return text or None


class SourcesDomain:
    """Чтения-сборки для учётной системы."""

    def __init__(
        self,
        client: Bitrix24Client,
        companies: CompaniesDomain,
        requisite_presets: dict[str, str],
        iblock_id: Any = None,
    ) -> None:
        self._client = client
        self._iblock_id = iblock_id
        self._companies = companies
        bad = sorted(v for v in requisite_presets.values() if v not in LEGAL_FORMS)
        if bad:
            raise ValueError(
                f"requisite_presets: неизвестная правовая форма {bad} "
                f"(допустимы: {', '.join(sorted(LEGAL_FORMS))})"
            )
        self._presets = requisite_presets

    # --- контрагент ------------------------------------------------------- #

    async def counterparty_source(self, company_id: str) -> dict[str, Any]:
        company = await self._companies.get(company_id)
        result: dict[str, Any] = {
            "company_id": str(company_id),
            "title": str(company.get("title") or ""),
            "assigned_by_id": _blank(company.get("assigned_by_id")),
            "legal_form": None,
            "country": None,
            "inn": None,
            "kpp": None,
            "ogrn": None,
            "legal_address": None,
            "bank_accounts": [],
            "problems": [],
        }
        problems: list[str] = result["problems"]
        requisites = await self._companies.list_requisites(company_id)
        requisite = requisites[0] if requisites and requisites[0].get("inn") else None
        if requisite is None:
            problems.append("У компании нет реквизита с ИНН")
            return result
        inn = _DIGITS.sub("", str(requisite.get("inn") or ""))
        result.update(
            inn=inn,
            kpp=_blank(requisite.get("kpp")),
            ogrn=_blank(requisite.get("ogrn")),
        )
        await self._preset(requisite, result)
        if result["country"] == "RU" and len(inn) not in (10, 12):
            problems.append(f"ИНН «{requisite.get('inn')}» — не 10 и не 12 цифр")
        result["legal_address"] = await self._legal_address(requisite["id"])
        result["bank_accounts"] = await self._bank_accounts(company_id, problems)
        return result

    async def _preset(self, requisite: dict[str, Any], result: dict[str, Any]) -> None:
        preset_id = str(requisite.get("preset_id") or "").strip()
        preset: dict[str, Any] = {}
        if preset_id:
            env = await self._client.call("crm.requisite.preset.get", {"id": preset_id})
            preset = env.get("result") or {}
        name = str(preset.get("NAME") or preset_id or "—")
        form = self._presets.get(preset_id)
        if form is None:
            result["problems"].append(
                f"Шаблон реквизита «{name}» не сопоставлен правовой форме "
                "(настройка коннектора requisite_presets)"
            )
        result["legal_form"] = form
        country_id = str(preset.get("COUNTRY_ID") or "").strip()
        country = None
        if country_id:
            env = await self._client.call("crm.requisite.preset.countries", {})
            for row in env.get("result") or []:
                if str(row.get("ID")) == country_id:
                    country = _blank(row.get("CODE"))
        if country is None or len(country) != 2:
            result["problems"].append(f"Страна шаблона реквизита «{name}» не определена")
            country = None
        result["country"] = country

    async def _legal_address(self, requisite_id: Any) -> str | None:
        params = {
            "filter": {
                "ENTITY_TYPE_ID": _REQUISITE_ENTITY_TYPE,
                "ENTITY_ID": requisite_id,
                "TYPE_ID": _LEGAL_ADDRESS_TYPE,
            }
        }
        rows = [row async for row in self._client.list_all("crm.address.list", params)]
        if not rows:
            return None
        row = rows[0]
        parts = [
            str(row.get(key) or "").strip()
            for key in ("POSTAL_CODE", "CITY", "ADDRESS_1", "ADDRESS_2")
        ]
        return ", ".join(p for p in parts if p) or None

    async def _bank_accounts(self, company_id: str, problems: list[str]) -> list[dict[str, Any]]:
        accounts: list[dict[str, Any]] = []
        for bank in await self._companies.list_bank_details(company_id):
            bik = _DIGITS.sub("", str(bank.get("bik") or ""))
            account = _DIGITS.sub("", str(bank.get("account") or ""))
            corr = _DIGITS.sub("", str(bank.get("corr_account") or ""))
            if len(bik) != 9 or len(account) != 20 or (corr and len(corr) != 20):
                problems.append(
                    f"Банковский счёт «{bank.get('name') or account}» неполный "
                    "(БИК — 9 цифр, счёт и корр. счёт — 20) — не передан"
                )
                continue
            accounts.append(
                {
                    "bik": bik,
                    "account": account,
                    "correspondent_account": corr or None,
                    "bank_name": _blank(bank.get("bank_name")),
                }
            )
        return accounts

    # --- заказ из сделки -------------------------------------------------- #

    async def deal_order_source(self, deal_id: str) -> dict[str, Any]:
        env = await self._client.call("crm.deal.get", {"id": deal_id})
        raw = env.get("result") or {}
        deal = fieldmaps.to_canonical(raw, fieldmaps.DEAL)
        company_id = str(deal.get("company_id") or "").strip()
        result: dict[str, Any] = {
            "deal": {
                "id": str(deal.get("id") or deal_id),
                "title": str(deal.get("title") or ""),
                "stage_id": str(deal.get("stage_id") or ""),
                "category_id": str(deal.get("category_id") or "0"),
                "company_id": "" if company_id == "0" else company_id,
                "assigned_by_id": _blank(deal.get("assigned_by_id")),
                "currency_id": str(deal.get("currency_id") or ""),
                "opportunity": decimal_str(deal.get("opportunity")),
            },
            "lines": [],
            "problems": [],
            "subject": {"entity": "deal", "entity_id": str(deal_id)},
        }
        problems: list[str] = result["problems"]
        if not result["deal"]["company_id"]:
            problems.append("У сделки нет компании")
        env = await self._client.call("crm.deal.productrows.get", {"id": deal_id})
        rows = env.get("result") or []
        if not rows:
            problems.append("В сделке нет товарных строк")
            return result
        product_ids = sorted(
            {int(r["PRODUCT_ID"]) for r in rows if str(r.get("PRODUCT_ID") or "0") != "0"}
        )
        xml_ids = await self._xml_ids(product_ids)
        for number, row in enumerate(rows, start=1):
            name = str(row.get("PRODUCT_NAME") or "")
            product_id = int(row.get("PRODUCT_ID") or 0)
            if not product_id:
                problems.append(f"Строка {number} «{name}» без товара каталога")
                continue
            xml_id = xml_ids.get(product_id, "")
            if not is_uuid(xml_id):
                problems.append(f"Строка {number} «{name}»: товар не из 1С")
                continue
            price = row.get("PRICE_BRUTTO")
            if price is None:
                price = row.get("PRICE")  # старые коробки без PRICE_BRUTTO: цена строки
            result["lines"].append(
                {
                    "row_id": str(row.get("ID") or ""),
                    "product_id": str(product_id),
                    "xml_id": xml_id,
                    "product_name": name,
                    "quantity": decimal_str(row.get("QUANTITY")),
                    "price": decimal_str(price),
                    "discount_percent": decimal_str(row.get("DISCOUNT_RATE")),
                }
            )
        return result

    async def _xml_ids(self, product_ids: list[int]) -> dict[int, str]:
        """`xml_id` товаров каталога и вариаций (вариации — `catalog.product.offer.list`)."""
        if not product_ids:
            return {}
        found: dict[int, str] = {}
        for method, key in (
            ("catalog.product.list", "products"),
            ("catalog.product.offer.list", "offers"),
        ):
            wanted = [p for p in product_ids if p not in found]
            if not wanted:
                break
            filter_: dict[str, Any] = {"id": wanted}
            if key == "products" and self._iblock_id not in (None, ""):
                filter_["iblockId"] = self._iblock_id
            params = {"filter": filter_, "select": ["id", "iblockId", "xmlId", "name"]}
            try:
                async for row in self._client.list_all(method, params, result_key=key):
                    found[int(row["id"])] = str(row.get("xmlId") or "")
            except Bitrix24Error:
                if key == "products":
                    raise
                # Каталог без торговых предложений: вариаций нет — строка станет проблемой.
        return found
