"""The money rules of the Stripe reconciler that mutation testing showed unchecked."""

from __future__ import annotations

import json

import pytest
from test_stripe_reconcile import World

from empire_platform import stripe_reconcile as rec


def row(
    row_id: int, entry_type: str, amount: float = 0.0, minor=None, **stripe
) -> dict:
    notes = {"source": rec.ADJUSTMENT_SOURCE, "stripe": stripe}
    if minor is not None:
        notes["refund_minor"] = minor
    return {
        "id": row_id,
        "entry_type": entry_type,
        "amount": amount,
        "notes": json.dumps(notes),
    }


def refund(
    txn_id: str, minor: int, refund_id: str | None = None, charge: str = "ch_1"
) -> dict:
    source = {"id": refund_id, "charge": charge, "object": "refund", "amount": minor}
    return {
        "id": txn_id,
        "type": "refund",
        "amount": -minor,
        "fee": 0,
        "source": source,
    }


def dispute(amount: int, fee: int, **extra) -> dict:
    return {"id": "txn_d", "type": "adjustment", "amount": amount, "fee": fee, **extra}


@pytest.mark.parametrize(
    ("amount", "currency", "major"),
    [
        (12345, "thb", 123.45),
        (5, "usd", 0.05),
        (12345, "JPY", 12345.0),
        (-250, "thb", -2.5),
    ],
)
def test_minor_units_become_money(amount, currency, major):
    assert rec._major(amount, currency) == major


def test_a_refund_row_without_minor_units_stands_for_its_amount():
    assert rec.refund_minor(row(1, "refund", -12.34)) == 1234
    assert rec.refund_minor(row(1, "refund", 0.07)) == 7
    assert rec.refund_minor(row(1, "refund", -9.0, minor=-500)) == 500
    assert rec.refund_minor(row(1, "refund", -9.0, minor=True)) == 900
    assert rec.refund_minor(row(1, "refund", -9.0, minor="5")) == 900


def test_earlier_allocations_are_taken_off_and_never_go_below_zero():
    rows = [row(1, "refund", -10), row(2, "refund", -5), row(3, "dispute", -7)]
    earlier = [
        {"notes": json.dumps({"adjustment_allocations": {"1": 300, "9": 4}})},
        {"notes": json.dumps({"adjustment_allocations": {"1": 200, "2": 900}})},
        {"notes": None},
    ]
    assert rec.refund_balances(rows, earlier) == {1: 500, 2: 0}


def test_one_refund_row_covers_two_refunds_and_no_more():
    rows = [row(1, "refund", -10.0, charge="ch_1")]
    txns = [refund("a", 600), refund("b", 400), refund("c", 1)]
    assert rec.match_adjustments(txns, rows) == ([1], ["c"], 0, {1: 1000})


def test_a_refund_takes_its_own_row_first_then_rows_of_its_charge():
    rows = [
        row(2, "refund", -5.0, charge="ch_1"),
        row(1, "refund", -3.0, charge="ch_1", refund="re_1"),
        row(3, "refund", -50.0, charge="ch_1", refund="re_other"),
        row(4, "refund", -50.0, charge="ch_2"),
    ]
    found = rec.match_adjustments([refund("a", 600, "re_1")], rows)
    assert found == ([1, 2], [], 0, {1: 300, 2: 300})
    too_big = rec.match_adjustments([refund("b", 900, "re_1")], rows)
    assert too_big == ([], ["b"], 0, {})


def test_an_unmatched_refund_uses_up_nothing():
    rows = [row(1, "refund", -5.0, charge="ch_1")]
    left = {1: 500}
    found = rec.match_adjustments([refund("a", 900), refund("b", 500)], rows, left)
    assert found == ([1], ["a"], 0, {1: 500})
    assert left == {1: 500}


def test_a_refund_in_another_settlement_currency_is_matched_by_its_own_amount():
    rows = [row(1, "refund", -10.0, charge="ch_1")]
    txn = {**refund("a", 1000), "amount": -33000}
    assert rec.match_adjustments([txn], rows)[1] == []


@pytest.mark.parametrize(
    "extra",
    [
        {"reporting_category": "dispute"},
        {"reporting_category": "dispute_reversal"},
        {"source": {"object": "dispute"}},
    ],
)
def test_every_shape_of_dispute_needs_a_row_for_each_amount(extra):
    both = [
        row(1, "dispute", balance_transaction="txn_d"),
        row(2, "dispute_fee", balance_transaction="txn_d"),
    ]
    assert rec.match_adjustments([dispute(-100, 50, **extra)], both) == (
        [1, 2],
        [],
        50,
        {},
    )
    assert rec.match_adjustments([dispute(-100, 50, **extra)], both[:1]) == (
        [],
        ["txn_d"],
        0,
        {},
    )
    assert rec.match_adjustments([dispute(-100, 50, **extra)], both[1:]) == (
        [],
        ["txn_d"],
        50,
        {},
    )
    assert rec.match_adjustments([dispute(0, 50, **extra)], both[1:]) == (
        [2],
        [],
        50,
        {},
    )
    assert rec.match_adjustments([dispute(-100, 0, **extra)], both[:1]) == (
        [1],
        [],
        0,
        {},
    )


def test_an_adjustment_that_is_no_dispute_is_left_alone():
    txn = dispute(-100, 0, source={"object": "payout"})
    assert rec.match_adjustments([txn], []) == ([], [], 0, {})


@pytest.mark.parametrize(("off_by", "status"), [(0, "matched"), (1, "exception")])
def test_one_satang_short_is_an_exception(off_by, status):
    world = World()
    world.payouts[0]["amount"] += off_by
    world.run()
    [recon] = world.cells["reconciliations"]
    assert (recon["status"], recon["difference_amount"]) == (status, -off_by / 100 or 0)


def test_a_fee_transaction_with_another_amount_is_flagged_not_trusted():
    world = World()
    world.cells["transactions"].append(
        {
            "id": 1,
            "category": "payment_processing_fee",
            "scope": rec.SCOPE,
            "source": "stripe",
            "description": "Stripe fees in payout po_1",
            "amount": "497.69",
        }
    )
    world.run()
    [recon] = world.cells["reconciliations"]
    assert recon["status"] == "exception"
    assert json.loads(recon["notes"])["fee_transaction_mismatch"] == {
        "recorded": 497.69,
        "expected": 497.7,
    }


def test_existing_accounts_are_used_and_not_made_twice():
    world = World()
    for number, (name, kind) in enumerate(
        [
            ("Other", "payment"),
            (rec.STRIPE_ACCOUNT, "payment"),
            ("KASIKORNBANK ••1234", "bank"),
        ],
        40,
    ):
        world.cells["accounts"].append(
            {"id": number, "name": name, "account_type": kind, "scope": rec.SCOPE}
        )
    world.run()
    assert len(world.cells["accounts"]) == 3
    transfer, fee = world.cells["transactions"]
    assert (transfer["account_id"], fee["account_id"]) == (42, 41)
    assert transfer["metadata"]["from_account_id"] == 41
