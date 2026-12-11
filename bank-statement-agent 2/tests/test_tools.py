from decimal import Decimal

import pytest

from bank_agent.config import ROOT
from bank_agent.tools import Recurring, Spending, ToolFault, load_operations, read_tool, recurring, validate


@pytest.mark.parametrize(
    "args",
    [
        {"date_from": "2026-11-01", "date_to": "2026-10-01"},
        {"date_from": "bad", "date_to": "2026-10-01"},
        {"date_from": "2026-10-01", "date_to": "2026-10-31", "category": "secret"},
        {"date_from": "2026-10-01", "date_to": "2026-10-31", "account_id": "other"},
    ],
)
def test_spending_contract_rejects_bad_arguments(args):
    with pytest.raises(ToolFault, match="validation"):
        validate("get_spending_summary", args)


@pytest.mark.parametrize("args", [{"min_months": 1}, {"min_months": 13}, {"min_months": "3"}, {"min_months": True}])
def test_month_bounds_and_types(args):
    with pytest.raises(ToolFault, match="validation"):
        validate("find_recurring_payments", args)


def test_incoming_transfer_and_foreign_account_are_excluded(settings):
    result = read_tool(
        "get_spending_summary", Spending(date_from="2026-10-01", date_to="2026-10-31"), settings, "demo-account"
    )
    assert result["total_rub"] == "2578.00"
    assert result["operations_count"] == 8
    assert result["total_rub"] != "999999.00"


def test_regular_series_and_duplicates(settings):
    result = read_tool("find_recurring_payments", Recurring(), settings, "demo-account")
    assert {s["merchant"] for s in result["recurring"]} == {"Music Service", "Video Service"}
    assert result["duplicates_total"] == 1
    assert result["possible_duplicates"][0]["times"] == 2


def test_action_cannot_use_read_dispatcher(settings):
    with pytest.raises(ToolFault, match="policy_denied"):
        read_tool("flag_subscription", None, settings, "demo-account")


def test_same_merchant_different_tariffs_have_different_ids():
    rows = load_operations(ROOT / "data/sample_statement.csv", "demo-account")
    for row in list(rows):
        if row["merchant"] == "Video Service":
            rows.append({**row, "amount": Decimal("399.00")})
    result = recurring(Recurring(), rows)
    ids = [s["subscription_id"] for s in result["recurring"] if s["merchant"] == "Video Service"]
    assert len(set(ids)) == 2


def test_bad_csv_becomes_structured_tool_fault(settings, tmp_path):
    from dataclasses import replace

    path = tmp_path / "broken.csv"
    path.write_text("bad,header\nx,y\n")
    with pytest.raises(ToolFault, match="data_error"):
        read_tool("find_recurring_payments", Recurring(), replace(settings, statement_path=path), "demo-account")
