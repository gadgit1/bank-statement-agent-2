import csv
import hashlib
import json
from collections import defaultdict
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

Category = Literal["taxi", "food", "transfer", "subscription", "other"]


class ToolFault(Exception):
    def __init__(self, kind, message, hint=""):
        self.kind, self.message, self.hint = kind, message, hint
        super().__init__(kind)


class Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Spending(Arguments):
    date_from: date = Field(description="Начало периода YYYY-MM-DD")
    date_to: date = Field(description="Конец периода включительно YYYY-MM-DD")
    category: Category | None = Field(default=None, description="Категория расходов; можно опустить")

    @model_validator(mode="after")
    def ordered(self):
        if self.date_from > self.date_to:
            raise ValueError("Начало периода позже конца")
        return self


class Recurring(Arguments):
    min_months: int = Field(
        default=3, ge=2, le=12, strict=True, description="Количество разных месяцев, от 2 до 12; обычно 3"
    )


class Flag(Arguments):
    subscription_id: str = Field(
        pattern=r"^sub_[a-f0-9]{16}$", description="subscription_id из find_recurring_payments"
    )


def subscription_id(merchant, amount):
    key = f"{merchant}|{amount:.2f}"
    return "sub_" + hashlib.sha256(key.encode()).hexdigest()[:16]


def load_operations(path: Path, account):
    if path.stat().st_size > 2_000_000:
        raise ToolFault("data_limit", "Выписка слишком большая")
    operations = []
    with path.open(encoding="utf-8-sig", newline="") as file:
        for number, row in enumerate(csv.DictReader(file), 1):
            if number > 10000:
                raise ToolFault("data_limit", "Слишком много операций")
            if row["account_id"] != account:
                continue
            amount = Decimal(row["amount_rub"])
            if not amount.is_finite() or amount.as_tuple().exponent < -2 or abs(amount) > 10**12:
                raise ValueError("amount_rub")
            if len(row["merchant"]) > 2000 or row["category"] not in Category.__args__:
                raise ValueError("merchant/category")
            operations.append(
                {
                    "op_id": row["op_id"],
                    "date": date.fromisoformat(row["date"]),
                    "amount": amount,
                    "merchant": row["merchant"],
                    "category": row["category"],
                }
            )
    return operations


def spending(args, operations):
    rows = [
        o
        for o in operations
        if args.date_from <= o["date"] <= args.date_to
        and o["amount"] > 0
        and (args.category is None or o["category"] == args.category)
    ]
    if not rows:
        raise ToolFault("not_found", "Нет операций за этот период и категорию", "Уточните период или категорию")
    grouped = defaultdict(list)
    for row in rows:
        grouped[row["category"]].append(row["amount"])
    return {
        "period": {"from": args.date_from.isoformat(), "to": args.date_to.isoformat()},
        "total_rub": f"{sum((o['amount'] for o in rows), Decimal(0)):.2f}",
        "operations_count": len(rows),
        "by_category": [
            {"category": key, "total_rub": f"{sum(values, Decimal(0)):.2f}", "count": len(values)}
            for key, values in sorted(grouped.items())
        ],
    }


def recurring(args, operations):
    groups, duplicates = defaultdict(list), defaultdict(int)
    for row in operations:
        if row["amount"] > 0:
            groups[row["merchant"], row["amount"]].append(row)
            duplicates[row["merchant"], row["amount"], row["date"]] += 1
    subscriptions = []
    for (merchant, amount), rows in groups.items():
        months = len({(o["date"].year, o["date"].month) for o in rows})
        if months >= args.min_months:
            subscriptions.append(
                {
                    "subscription_id": subscription_id(merchant, amount),
                    "merchant": merchant,
                    "amount_rub": f"{amount:.2f}",
                    "months": months,
                    "last_date": max(o["date"] for o in rows).isoformat(),
                }
            )
    subscriptions.sort(key=lambda x: x["subscription_id"])
    dups = [
        {"merchant": merchant, "amount_rub": f"{amount:.2f}", "date": day.isoformat(), "times": count}
        for (merchant, amount, day), count in duplicates.items()
        if count > 1
    ]
    return {
        "recurring": subscriptions[:50],
        "possible_duplicates": dups[:50],
        "recurring_total": len(subscriptions),
        "duplicates_total": len(dups),
    }


SPECS = {
    "get_spending_summary": (
        Spending,
        "Считает расходы клиента за период и категорию. Положительные суммы — расходы, отрицательные — поступления. "
        "Сумму считает код. Если период не указан и не известен из диалога, уточни его. Не искать подписки.",
    ),
    "find_recurring_payments": (
        Recurring,
        "Находит вероятные подписки и возможные дубли списаний. Обычно min_months=3. "
        "Возвращает subscription_id, продавца, сумму и количество месяцев. Не считает расходы по категориям.",
    ),
    "flag_subscription": (
        Flag,
        "Готовит карточку пометки подписки к отмене. Само действие не выполняется до отдельного confirm. "
        "Только по явной просьбе клиента. subscription_id взять из find_recurring_payments. "
        "Пометка относится к учебному приложению и не отменяет банковские списания.",
    ),
}
READ_TOOLS = ["get_spending_summary", "find_recurring_payments"]


def schemas(allowed):
    return [
        {
            "type": "function",
            "function": {"name": name, "description": SPECS[name][1], "parameters": SPECS[name][0].model_json_schema()},
        }
        for name in allowed
    ]


def validate(name, raw):
    if name not in SPECS:
        raise ToolFault("unknown_tool", "Неизвестный инструмент")
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(data, dict):
            raise ValueError("JSON object required")
        return SPECS[name][0].model_validate(data)
    except (ValidationError, ValueError, TypeError) as exc:
        raise ToolFault(
            "validation", "Аргументы не соответствуют схеме", "Исправьте аргументы по описанию инструмента"
        ) from exc


def read_tool(name, args, settings, account):
    if name not in READ_TOOLS:
        raise ToolFault("policy_denied", "Записывающее действие недоступно через инструмент чтения")
    try:
        rows = load_operations(settings.statement_path, account)
        return spending(args, rows) if name == "get_spending_summary" else recurring(args, rows)
    except ToolFault:
        raise
    except (OSError, KeyError, ValueError, InvalidOperation) as exc:
        raise ToolFault("data_error", "Не удалось прочитать выписку", "Проверьте формат CSV") from exc


def resolve_subscription(settings, account, sub_id):
    result = read_tool("find_recurring_payments", Recurring(min_months=2), settings, account)
    found = next((s for s in result["recurring"] if s["subscription_id"] == sub_id), None)
    if found is None:
        raise ToolFault("not_found", "Подписка не найдена в выписке клиента")
    return found
