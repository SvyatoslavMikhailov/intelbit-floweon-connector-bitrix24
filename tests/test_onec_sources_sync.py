"""Contract-тесты сборок для учётной системы и синхронизации каталога по xml_id (0.5.0)."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import httpx
import pytest

from intelbit_floweon_connector_bitrix24 import Bitrix24Connector
from tests.conftest import MOCK_BASE, TEST_EVENT_SECRET
from tests.mock_bitrix24 import create_app

pytestmark = pytest.mark.contract

U1, U2, U3, U4 = (f"0e000000-0000-4000-8000-00000000000{i}" for i in range(1, 5))
W1, W2, W3 = (f"0b000000-0000-4000-8000-00000000000{i}" for i in range(1, 4))


@pytest.fixture
def transport() -> httpx.ASGITransport:
    return httpx.ASGITransport(app=create_app(extended=True))


def _connector(transport: httpx.ASGITransport, **extra: Any) -> Bitrix24Connector:
    config: dict[str, Any] = {
        "webhook_base_url": MOCK_BASE,
        "iblock_id": 14,
        "price_type_id": 1,
        "rate_limit_rps": 1000.0,
        "event_secret": TEST_EVENT_SECRET,
        "documents_responsible_id": "1",
        "requisite_presets": "1=legal_entity,2=individual_entrepreneur,3=individual",
        "warehouse_stores": f"{W1}=1,{W2}=2",
        "custom_fields": {
            "company": {"onec_counterparty_id": "UF_CRM_ONEC_ID"},
            "deal": {"onec_order_number": "UF_CRM_ORDER_NO", "onec_order_id": ""},
        },
        "product_properties": {
            "onec_on_hand": "PROPERTY_71",
            "onec_reserved": "PROPERTY_72",
            "sku": "PROPERTY_73",
        },
    }
    config.update(extra)
    return Bitrix24Connector(config, _transport=transport)


async def _state(transport: httpx.ASGITransport) -> dict[str, Any]:
    async with httpx.AsyncClient(transport=transport, base_url="http://mock-b24") as client:
        return dict((await client.get("/_state")).json())


def _product(state: dict[str, Any], xml_id: str) -> dict[str, Any]:
    found = [p for p in state["products"] if p.get("xmlId") == xml_id]
    assert len(found) == 1, found
    return dict(found[0])


class TestCounterpartySource:
    async def test_legal_entity_full(self, transport: httpx.ASGITransport) -> None:
        [src] = await _connector(transport).read("counterparty_source", {"id": 21})
        assert src["problems"] == []
        assert (src["legal_form"], src["country"]) == ("legal_entity", "RU")
        assert (src["inn"], src["kpp"], src["ogrn"]) == ("7705000001", "770501001", "1027705000001")
        assert src["legal_address"] == "101000, Москва, ул. Тестовая, 1, офис 2"
        assert src["bank_accounts"] == [
            {
                "bik": "044525225",
                "account": "40702810900000000051",
                "correspondent_account": "30101810400000000225",
                "bank_name": "ПАО Банк",
            }
        ]
        assert src["assigned_by_id"] == "7"

    async def test_entrepreneur_without_kpp(self, transport: httpx.ASGITransport) -> None:
        [src] = await _connector(transport).read("counterparty_source", {"company_id": "22"})
        assert src["problems"] == []
        assert src["legal_form"] == "individual_entrepreneur"
        assert (src["inn"], src["kpp"], src["legal_address"]) == ("500100000012", None, None)

    async def test_without_inn(self, transport: httpx.ASGITransport) -> None:
        [src] = await _connector(transport).read("counterparty_source", {"id": 23})
        assert src["problems"] == ["У компании нет реквизита с ИНН"]
        assert src["inn"] is None

    async def test_unmapped_preset(self, transport: httpx.ASGITransport) -> None:
        [src] = await _connector(transport).read("counterparty_source", {"id": 24})
        assert src["legal_form"] is None
        assert src["country"] == "DE"
        assert any("Иностранная организация" in p for p in src["problems"])

    async def test_bad_inn_length(self, transport: httpx.ASGITransport) -> None:
        connector = _connector(transport, requisite_presets="1=legal_entity,4=legal_entity")
        await connector.write("requisite", {"op": "update", "id": 44, "fields": {"PRESET_ID": "1"}})
        [src] = await connector.read("counterparty_source", {"id": 24})
        assert src["problems"] == ["ИНН «123456789» — не 10 и не 12 цифр"]

    def test_unknown_legal_form_in_config(self, transport: httpx.ASGITransport) -> None:
        with pytest.raises(ValueError, match="неизвестная правовая форма"):
            _connector(transport, requisite_presets="1=company")


class TestDealOrderSource:
    async def test_lines_decimal_and_discount(self, transport: httpx.ASGITransport) -> None:
        [src] = await _connector(transport).read("deal_order_source", {"deal_id": 401})
        assert src["problems"] == []
        assert src["subject"] == {"entity": "deal", "entity_id": "401"}
        assert src["deal"]["company_id"] == "21"
        assert src["deal"]["opportunity"] == "3800"
        assert src["deal"]["currency_id"] == "RUB"
        assert [
            (x["xml_id"], x["quantity"], x["price"], x["discount_percent"]) for x in src["lines"]
        ] == [(U1, "2", "1000", "0"), (U2, "1", "2000", "10")]

    async def test_row_not_from_onec(self, transport: httpx.ASGITransport) -> None:
        [src] = await _connector(transport).read("deal_order_source", {"id": 402})
        assert src["problems"] == ["Строка 1 «Услуга без 1С»: товар не из 1С"]
        assert [x["xml_id"] for x in src["lines"]] == [U1]

    async def test_without_rows_and_company(self, transport: httpx.ASGITransport) -> None:
        connector = _connector(transport)
        await connector.write("deal", {"op": "update", "id": 403, "fields": {"COMPANY_ID": "0"}})
        await connector.write("deal_productrows", {"deal_id": 403, "rows": []})
        [src] = await connector.read("deal_order_source", {"id": 403})
        assert src["problems"] == ["У сделки нет компании", "В сделке нет товарных строк"]


class TestCustomFields:
    async def test_company_alias_roundtrip(self, transport: httpx.ASGITransport) -> None:
        connector = _connector(transport)
        await connector.write(
            "company", {"op": "update", "id": 21, "fields": {"onec_counterparty_id": U1}}
        )
        assert (await _state(transport))["companies"][5]["UF_CRM_ONEC_ID"] == U1
        [company] = await connector.read("company", {"id": 21})
        assert company["onec_counterparty_id"] == U1

    async def test_empty_alias_skipped(self, transport: httpx.ASGITransport) -> None:
        connector = _connector(transport)
        await connector.write(
            "deal",
            {
                "op": "update",
                "id": 401,
                "fields": {"onec_order_number": "N1", "onec_order_id": "x"},
            },
        )
        deal = next(d for d in (await _state(transport))["deals"] if d["ID"] == "401")
        assert deal["UF_CRM_ORDER_NO"] == "N1"
        assert deal["onec_order_id"] == "x"  # алиас пуст — ключ уходит как есть
        [read] = await connector.read("deal", {"id": 401})
        assert read["onec_order_number"] == "N1"


class TestProductSync:
    async def test_create_update_deactivate_units(self, transport: httpx.ASGITransport) -> None:
        connector = _connector(transport)
        items = [
            {"xml_id": U1, "name": "Товар 1", "measure_code": "796", "vat_rate": "20"},
            {"xml_id": U2, "name": "Товар 2 новый", "measure_code": "166", "vat_rate": "10"},
            {
                "xml_id": U3,
                "name": "Товар 3",
                "measure_code": "778",
                "unit_name": "упак",
                "vat_rate": "none",
                "sku": "A-3",
            },
            {"xml_id": U4, "name": "Архив", "archived": True},
        ]
        result = await connector.write("product_sync", {"items": items, "_idempotency_key": "k"})
        assert (result["created"], result["updated"], result["unchanged"]) == (1, 1, 1)
        assert result["deactivated"] == 0  # архивного товара в каталоге нет — пропуск
        assert result["unknown_units"] == ["ОКЕИ 778 (упак)"]
        state = await _state(transport)
        assert _product(state, U2)["name"] == "Товар 2 новый"
        # form-кодирование: мок хранит записанные значения строками
        assert (_product(state, U2)["measure"], _product(state, U2)["vatId"]) == ("2", "2")
        new = _product(state, U3)
        assert (new["measure"], new["vatId"], new["active"]) == ("1", "4", "Y")
        assert new["property73"]["value"] == "A-3"
        archived = await connector.write(
            "product_sync", {"items": [{"xml_id": U1, "archived": "true"}]}
        )
        assert archived["deactivated"] == 1
        assert _product(await _state(transport), U1)["active"] == "N"
        assert archived["line"].startswith("Номенклатура 1С: создано 0")


class TestPriceSync:
    async def test_prices(self, transport: httpx.ASGITransport) -> None:
        connector = _connector(transport)
        items = [
            {"xml_id": U1, "price": "1000.50", "currency": "RUB"},
            {"xml_id": U2, "price": None, "currency": "RUB"},
            {"xml_id": U3, "price": "10", "currency": "RUB"},
        ]
        result = await connector.write("price_sync", {"items": items})
        assert (result["created"], result["updated"]) == (1, 0)
        assert (result["skipped_null"], result["without_card"]) == ([U2], [U3])
        again = await connector.write("price_sync", {"items": items[:1]})
        assert again["unchanged"] == 1
        prices = (await _state(transport))["prices"]
        assert [(p["productId"], p["price"]) for p in prices] == [("701", "1000.5")]


class TestStockSync:
    async def test_available_negative_unmapped_properties(
        self, transport: httpx.ASGITransport
    ) -> None:
        connector = _connector(transport)
        items = [
            {
                "xml_id": U1,
                "name": "Товар 1",
                "warehouse_id": W1,
                "on_hand": "10",
                "reserved": "2.5",
                "available": "7.5",
            },
            {
                "xml_id": U1,
                "name": "Товар 1",
                "warehouse_id": W3,
                "on_hand": 3,
                "reserved": 0,
                "available": 3,
            },
            {
                "xml_id": U2,
                "name": "Товар 2",
                "warehouse_id": W2,
                "on_hand": "1",
                "reserved": "4",
                "available": "-3",
            },
            {
                "xml_id": U4,
                "name": "Нет карточки",
                "warehouse_id": W1,
                "on_hand": "1",
                "reserved": "0",
                "available": "1",
            },
        ]
        result = await connector.write("stock_sync", {"items": items})
        assert result["written"] == 1  # Товар 2 на складе 2: 0 → 0 — без изменений
        assert result["unchanged"] == 1
        assert result["negative"] == [
            "Товар 2: склад 0b000000-0000-4000-8000-000000000002 доступно -3 (наличие 1, резерв 4)"
        ]
        assert result["unmapped_warehouses"] == [W3]
        assert result["without_card"] == [f"Нет карточки ({U4})"]
        state = await _state(transport)
        stock = {(s["storeId"], s["productId"]): s["amount"] for s in state["storeproducts"]}
        assert stock[(1, 701)] == 7.5
        p1 = _product(state, U1)
        assert (p1["property71"]["value"], p1["property72"]["value"]) == ("13", "2.5")
        p2 = _product(state, U2)
        assert (p2["property71"]["value"], p2["property72"]["value"]) == ("1", "4")
        again = await connector.write("stock_sync", {"items": items})
        assert (again["written"], again["unchanged"]) == (0, 2)


async def test_set_amount_decimal_fraction(transport: httpx.ASGITransport) -> None:
    """Дробные количества — разница в Decimal, без артефактов float (0.1 + 0.2)."""
    connector = _connector(transport)
    await connector.stock.set_amount(1, 701, "0.3", title="t")
    same = await connector.stock.set_amount(1, 701, "0.30", title="t")
    assert same["op"] == "noop"
    down = await connector.stock.set_amount(1, 701, "0.1", title="t")
    assert (down["doc_type"], down["delta"]) == ("D", -0.2)


def _row(xml_id: str, warehouse: str, on_hand: str, reserved: str = "0") -> dict[str, Any]:
    available = str(Decimal(on_hand) - Decimal(reserved))
    return {
        "xml_id": xml_id,
        "warehouse_id": warehouse,
        "on_hand": on_hand,
        "reserved": reserved,
        "available": available,
    }


def _stock(state: dict[str, Any]) -> dict[tuple[int, int], float]:
    return {
        (int(s["storeId"]), int(s["productId"])): float(s["amount"]) for s in state["storeproducts"]
    }


class TestStockSyncScope:
    """Выгрузка 1С не выводит нулевые пары: распроданное доводится до 0 через scope/full."""

    async def test_scope_zeroes_missing_store(self, transport: httpx.ASGITransport) -> None:
        connector = _connector(transport)
        await connector.write("stock_sync", {"items": [_row(U1, W1, "5", "1"), _row(U1, W2, "3")]})
        # Без scope пропавшая пара не трогается (прежнее поведение).
        plain = await connector.write("stock_sync", {"items": [_row(U1, W1, "5", "1")]})
        assert plain["zeroed"] == 0
        assert _stock(await _state(transport))[(2, 701)] == 3
        result = await connector.write(
            "stock_sync", {"items": [_row(U1, W1, "5", "1")], "scope": [U1, U4], "_x": 1}
        )
        assert result["zeroed"] == 1
        assert "обнулено 1" in result["line"]
        assert result["without_card"] == [U4]
        state = await _state(transport)
        assert _stock(state)[(2, 701)] == 0
        product = _product(state, U1)
        assert (product["property71"]["value"], product["property72"]["value"]) == ("5", "1")
        # Товар из scope без строк: все склады и свойства — 0.
        empty = await connector.write("stock_sync", {"items": [], "scope": [U1]})
        assert empty["zeroed"] == 1
        product = _product(await _state(transport), U1)
        assert (product["property71"]["value"], product["property72"]["value"]) == ("0", "0")
        again = await connector.write("stock_sync", {"items": [], "scope": [U1]})
        assert again["zeroed"] == 0

    async def test_full_zeroes_products_absent_from_items(
        self, transport: httpx.ASGITransport
    ) -> None:
        connector = _connector(transport)
        await connector.write("stock_sync", {"items": [_row(U1, W1, "5"), _row(U2, W1, "4", "1")]})
        await connector.stock.set_amount(1, 705, 9, title="t")  # товар не из 1С
        result = await connector.write("stock_sync", {"items": [_row(U1, W1, "6")], "full": "true"})
        assert (result["written"], result["zeroed"]) == (1, 1)
        state = await _state(transport)
        stock = _stock(state)
        assert (stock[(1, 701)], stock[(1, 702)], stock[(1, 705)]) == (6, 0, 9)
        product = _product(state, U2)
        assert (product["property71"]["value"], product["property72"]["value"]) == ("0", "0")
