"""Приём исходящих вебхуков коробки Bitrix24 → канонический Event.

Коробка шлёт события CRM как `application/x-www-form-urlencoded`::

    event=ONCRMDEALUPDATE&data[FIELDS][ID]=42&ts=1700000000
    &auth[application_token]=TOKEN&auth[domain]=portal.bitrix24.ru

`ts` — в секундах: две правки одной сущности в одну секунду дают одинаковые тела. Модуль
коробки `intelbit.floweon` (0.1.2+) добавляет `floweon_event_id` — уникальный ID события,
одинаковый при повторе доставки; без него такие правки не различить.

Каталог/остатки надёжных событий не имеют → синхронизация pull (по расписанию
в пресете). Здесь — company/deal/contact/lead и реквизиты (requisite, bankdetail).
"""

from __future__ import annotations

import hmac
import re
from typing import Any
from urllib.parse import parse_qsl

# ID события от модуля коробки; иное значение не используем (ключ — по ts).
_EVENT_ID_RE = re.compile(r"[A-Za-z0-9-]{8,64}")

# Событие коробки → (каноническая сущность, действие).
_EVENT_MAP: dict[str, tuple[str, str]] = {
    "ONCRMCOMPANYADD": ("company", "add"),
    "ONCRMCOMPANYUPDATE": ("company", "update"),
    "ONCRMCOMPANYDELETE": ("company", "delete"),
    "ONCRMDEALADD": ("deal", "add"),
    "ONCRMDEALUPDATE": ("deal", "update"),
    "ONCRMDEALDELETE": ("deal", "delete"),
    "ONCRMLEADADD": ("lead", "add"),
    "ONCRMLEADUPDATE": ("lead", "update"),
    "ONCRMREQUISITEADD": ("requisite", "add"),
    "ONCRMREQUISITEUPDATE": ("requisite", "update"),
    "ONCRMBANKDETAILADD": ("bankdetail", "add"),
    "ONCRMBANKDETAILUPDATE": ("bankdetail", "update"),
    "ONCRMCONTACTADD": ("contact", "add"),
    "ONCRMCONTACTUPDATE": ("contact", "update"),
}


class ConfigurationError(ValueError):
    """Конфигурация коннектора неполна или небезопасна (fail-closed на инициализации)."""


class WebhookValidationError(RuntimeError):
    """Исходящий вебхук не прошёл проверку secret (application_token)."""


def _unflatten(pairs: list[tuple[str, str]]) -> dict[str, Any]:
    """`data[FIELDS][ID]=42` → {"data": {"FIELDS": {"ID": "42"}}}."""
    root: dict[str, Any] = {}
    for raw_key, value in pairs:
        head, _, rest = raw_key.partition("[")
        keys = [head]
        if rest:
            keys += [seg.rstrip("]") for seg in rest.split("[")]
        node = root
        for key in keys[:-1]:
            node = node.setdefault(key, {})
        node[keys[-1]] = value
    return root


class Bitrix24WebhookReceiver:
    """Парсинг и валидация исходящих вебхуков коробки Bitrix24."""

    def __init__(self, event_secret: str | None) -> None:
        # Fail-closed: без секрета приём вебхуков не стартует (иначе принимался бы
        # любой POST). Значение секрета в текст ошибки не попадает.
        if not event_secret:
            raise ConfigurationError(
                "event_secret не задан: приём исходящих вебхуков Bitrix24 без секрета запрещён"
            )
        self._secret = event_secret

    def parse_event(self, body: bytes) -> dict[str, Any]:
        """Form-тело события → канонический Event с детерминированным idempotency-key."""
        parsed = _unflatten(parse_qsl(body.decode("utf-8")))

        event_name = str(parsed.get("event", "")).upper()
        self._verify_secret(parsed)
        if event_name not in _EVENT_MAP:
            # Подлинное, но не поддерживаемое событие (админ добавил в вебхук лишнее, напр.
            # ONCRMLEADDELETE): 4xx коробка повторяет, а очередь модуля intelbit.floweon
            # досылает строго по порядку — один отказ остановил бы все события за ним.
            # Шина отвечает 200 и событие не публикует.
            return {"ignored": True, "event": event_name}

        entity, action = _EVENT_MAP[event_name]
        data = parsed.get("data")
        fields = data.get("FIELDS", {}) if isinstance(data, dict) else {}
        entity_id = str(fields.get("ID", ""))
        key = f"bitrix24:{event_name}:{entity_id}:{parsed.get('ts', '')}"
        # Непригодный ID — не отказ: на 4xx отправитель не повторяет, событие пропало бы.
        event_id = parsed.get("floweon_event_id")
        if isinstance(event_id, str) and _EVENT_ID_RE.fullmatch(event_id):
            key = f"{key}:{event_id}"

        return {
            "event": event_name,
            "entity": entity,
            "action": action,
            "entity_id": entity_id,
            "idempotency_key": key,
            # Ядро хранит событие в базе: auth (application_token, токены доступа) не отдаём.
            "raw": {name: value for name, value in parsed.items() if name != "auth"},
        }

    def _verify_secret(self, parsed: dict[str, Any]) -> None:
        auth = parsed.get("auth", {}) if isinstance(parsed.get("auth"), dict) else {}
        token = str(auth.get("application_token", ""))
        # Сравнение за постоянное время — без утечки секрета по таймингу.
        if not hmac.compare_digest(token.encode("utf-8"), self._secret.encode("utf-8")):
            raise WebhookValidationError("Неверный application_token в исходящем вебхуке")
