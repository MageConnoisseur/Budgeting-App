"""Discover CSV parser, fingerprints, and fuzzy-match windows (no database)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from uuid import uuid4

from app.services.imports.fingerprints import (
    identical_rows_warning,
    merchant_key,
    merchant_keys_related,
    row_fingerprint,
    take_unique_fingerprints,
)
from app.services.imports.matching import (
    LedgerRow,
    assign_fuzzy_matches,
    assign_inbox_matches,
    rate_duplicate,
    score_match,
)
from app.services.imports.parsers import is_card_payment, parse_discover, parse_statement

SAMPLE = """Trans. Date,Post Date,Description,Amount,Category
08/02/2026,08/03/2026,COSTCO WHSE #123,42.18,Supermarkets
08/05/2026,08/06/2026,STARBUCKS STORE 123,5.65,Restaurants
08/10/2026,08/10/2026,INTERNET PAYMENT - THANK YOU,-500.00,Payments and Credits
08/15/2026,08/16/2026,AMAZON.COM*REFUND,-20.00,Merchandise
08/20/2026,08/21/2026,SHELL OIL 123,38.40,Gasoline
08/28/2026,08/29/2026,TRADER JOE'S #456,55.10,Supermarkets
"""


def test_parse_discover_skips_payments_keeps_refunds() -> None:
    parsed = parse_discover(SAMPLE, filename="Discover-Statement-20260903.csv")
    assert parsed.source == "discover"
    payments = [r for r in parsed.rows if r.is_payment]
    importable = list(parsed.importable)
    assert len(payments) == 1
    assert "INTERNET PAYMENT" in payments[0].description
    assert [r.description for r in importable] == [
        "COSTCO WHSE #123",
        "STARBUCKS STORE 123",
        "AMAZON.COM*REFUND",
        "SHELL OIL 123",
        "TRADER JOE'S #456",
    ]
    amazon = next(r for r in importable if "AMAZON" in r.description)
    assert amazon.amount == Decimal("-20.00")
    assert amazon.is_payment is False


def test_detect_from_filename_and_headers() -> None:
    parsed = parse_statement(SAMPLE, filename="Discover-Statement-20260903.csv")
    assert parsed.source == "discover"
    dates = [r.trans_date for r in parsed.importable]
    assert min(dates) == date(2026, 8, 2)
    assert max(dates) == date(2026, 8, 28)


def test_fingerprint_stable_and_changes_with_amount() -> None:
    a = row_fingerprint(
        source="discover",
        account_key="discover",
        trans_date=date(2026, 8, 2),
        amount=Decimal("42.18"),
        description="COSTCO WHSE #123",
    )
    b = row_fingerprint(
        source="discover",
        account_key="discover",
        trans_date=date(2026, 8, 2),
        amount=Decimal("42.18"),
        description="costco whse #123",
    )
    c = row_fingerprint(
        source="discover",
        account_key="discover",
        trans_date=date(2026, 8, 2),
        amount=Decimal("42.00"),
        description="COSTCO WHSE #123",
    )
    assert a == b
    assert a != c
    assert merchant_key("COSTCO WHSE #123") == "COSTCO WHSE"


def test_merchant_keys_related_same_chain() -> None:
    assert merchant_keys_related("COSTCO WHSE", "COSTCO WHSE")
    assert merchant_keys_related("COSTCO", "COSTCO WHSE")
    assert merchant_keys_related("SHELL", "SHELL OIL 123")
    assert merchant_keys_related("AMAZON", "AMAZON.COM*REFUND")
    assert not merchant_keys_related("COSTCO WHSE", "COSTCO GAS")
    assert not merchant_keys_related("BP", "BP STATION 12")
    assert not merchant_keys_related("", "COSTCO")


def test_issuer_label_matches_user_category_names() -> None:
    from app.services.imports.labels import (
        best_category_for_issuer_label,
        issuer_label_matches_category,
    )

    assert issuer_label_matches_category("Supermarkets", "Groceries")
    assert issuer_label_matches_category("Gasoline", "Gas")
    assert issuer_label_matches_category("Fuel", "Gas")
    assert issuer_label_matches_category("Restaurants", "Dining")
    assert not issuer_label_matches_category("Merchandise", "Groceries")
    assert not issuer_label_matches_category("Supermarkets", "Household")

    groceries = uuid4()
    household = uuid4()
    assert (
        best_category_for_issuer_label(
            "Supermarkets",
            [(household, "Household"), (groceries, "Groceries")],
        )
        == groceries
    )
    assert (
        best_category_for_issuer_label(
            "Merchandise",
            [(groceries, "Groceries")],
        )
        is None
    )


def test_payment_detector() -> None:
    assert is_card_payment("INTERNET PAYMENT - THANK YOU", "Payments and Credits")
    assert is_card_payment("AUTOMATIC PAYMENT", None)
    assert not is_card_payment("AMAZON.COM*REFUND", "Merchandise")
    assert not is_card_payment("COSTCO WHSE #1", "Supermarkets")


def test_fuzzy_match_rounding_and_date_window() -> None:
    tx_id = uuid4()
    cat_id = uuid4()
    ledger = [
        LedgerRow(
            id=tx_id,
            date=date(2026, 8, 1),
            amount=Decimal("42.00"),
            note="Costco",
            category_id=cat_id,
            category_name="Groceries",
        )
    ]
    scored = score_match(
        trans_date=date(2026, 8, 2),
        amount=Decimal("42.18"),
        description="COSTCO WHSE #123",
        tx=ledger[0],
    )
    assert scored is not None
    too_far = score_match(
        trans_date=date(2026, 8, 10),
        amount=Decimal("42.18"),
        description="COSTCO WHSE #123",
        tx=ledger[0],
    )
    assert too_far is None
    too_much = score_match(
        trans_date=date(2026, 8, 2),
        amount=Decimal("50.00"),
        description="COSTCO WHSE #123",
        tx=ledger[0],
    )
    assert too_much is None


IDENTICAL = """Trans. Date,Post Date,Description,Amount,Category
09/19/2026,09/19/2026,ST VINCENT DE PAUL CHURC BROOKLYN PARKMN,4.00,Services
09/19/2026,09/19/2026,ST VINCENT DE PAUL CHURC BROOKLYN PARKMN,4.00,Services
09/19/2026,09/19/2026,ST VINCENT DE PAUL CHURC BROOKLYN PARKMN,7.00,Services
"""


def test_identical_charges_share_a_fingerprint_and_are_skipped() -> None:
    parsed = parse_discover(IDENTICAL, filename="Discover-RecentActivity-20260930.csv")
    importable = list(parsed.importable)
    assert len(importable) == 3
    assert importable[0].fingerprint == importable[1].fingerprint
    assert importable[0].fingerprint != importable[2].fingerprint
    keep, skipped = take_unique_fingerprints([row.fingerprint for row in importable])
    assert keep == [0, 2]
    assert skipped == 1
    warning = identical_rows_warning(skipped)
    assert warning is not None
    assert "1 identical charge will be skipped" in warning


def test_duplicate_likelihood_is_a_scale() -> None:
    rounded_same_payee = rate_duplicate(
        trans_date=date(2026, 8, 2),
        amount=Decimal("42.18"),
        description="COSTCO WHSE #123",
        tx_date=date(2026, 8, 1),
        tx_amount=Decimal("42.00"),
        tx_note="Costco",
    )
    exact_same_day_other_note = rate_duplicate(
        trans_date=date(2026, 8, 2),
        amount=Decimal("42.00"),
        description="COSTCO WHSE #123",
        tx_date=date(2026, 8, 2),
        tx_amount=Decimal("42.00"),
        tx_note="Coffee shop",
    )
    close_amount_other_payee = rate_duplicate(
        trans_date=date(2026, 8, 2),
        amount=Decimal("42.18"),
        description="COSTCO WHSE #123",
        tx_date=date(2026, 8, 2),
        tx_amount=Decimal("42.00"),
        tx_note="Coffee",
    )
    assert rounded_same_payee.level == "high"
    assert rounded_same_payee.label == "Very likely"
    assert rounded_same_payee.score == 80
    assert "similar payee" in rounded_same_payee.reason
    assert exact_same_day_other_note.level == "medium"
    assert exact_same_day_other_note.score == 55
    assert close_amount_other_payee.level == "low"
    assert close_amount_other_payee.score < exact_same_day_other_note.score
    assert close_amount_other_payee.score < rounded_same_payee.score


def test_two_similar_purchases_are_not_both_matched_to_one_row() -> None:
    tx_id = uuid4()
    cat_id = uuid4()
    ledger = [
        LedgerRow(
            id=tx_id,
            date=date(2026, 8, 5),
            amount=Decimal("6.00"),
            note="Coffee",
            category_id=cat_id,
            category_name="Dining",
        )
    ]
    candidates = [
        (None, date(2026, 8, 5), Decimal("5.65"), "STARBUCKS STORE 123"),
        (None, date(2026, 8, 5), Decimal("5.80"), "DUNKIN #9"),
    ]
    assigned = assign_fuzzy_matches(candidates, ledger)
    assert len(assigned) == 1


def _dining(amount: str, note: str, day: int = 2, *, imported: bool = False) -> LedgerRow:
    return LedgerRow(
        id=uuid4(),
        date=date(2026, 8, day),
        amount=Decimal(amount),
        note=note,
        category_id=uuid4(),
        category_name="Dining",
        already_imported=imported,
    )


def test_tip_gap_matches_same_payee_and_stays_likely() -> None:
    manual = _dining("40.00", "Olive Garden")
    candidates = [
        (None, date(2026, 8, 2), Decimal("48.00"), "OLIVE GARDEN #88"),
    ]
    assigned = assign_inbox_matches(candidates, [manual])
    assert set(assigned) == {0}
    assert assigned[0].transaction_id == manual.id
    assert assigned[0].amount_delta == Decimal("8.00")

    rated = rate_duplicate(
        trans_date=date(2026, 8, 2),
        amount=Decimal("48.00"),
        description="OLIVE GARDEN #88",
        tx_date=date(2026, 8, 2),
        tx_amount=Decimal("40.00"),
        tx_note="Olive Garden",
    )
    assert rated.level == "medium"
    assert rated.label == "Likely"
    assert rated.score == 70
    assert rated.score < 75
    assert "tip (20% higher)" in rated.reason
    assert "similar payee" in rated.reason

    next_day = rate_duplicate(
        trans_date=date(2026, 8, 3),
        amount=Decimal("48.00"),
        description="OLIVE GARDEN #88",
        tx_date=date(2026, 8, 2),
        tx_amount=Decimal("40.00"),
        tx_note="Olive Garden",
    )
    assert next_day.level == "medium"
    assert next_day.score == 60


def test_tip_gap_rejects_broad_or_weak_matches() -> None:
    manual = _dining("40.00", "Olive Garden")
    cases = [
        # 10% — price drift, not a tip
        (date(2026, 8, 2), Decimal("44.00"), "OLIVE GARDEN #88"),
        # 40% — too large
        (date(2026, 8, 2), Decimal("56.00"), "OLIVE GARDEN #88"),
        # posted lower than the log
        (date(2026, 8, 2), Decimal("32.00"), "OLIVE GARDEN #88"),
        # different restaurant
        (date(2026, 8, 2), Decimal("48.00"), "CHIPOTLE 12"),
        # note does not name the chain
        (date(2026, 8, 2), Decimal("48.00"), "OLIVE GARDEN #88"),
        # three days apart
        (date(2026, 8, 5), Decimal("48.00"), "OLIVE GARDEN #88"),
        # 20% but only $1.50 — coffee-sized, left alone
        (date(2026, 8, 2), Decimal("9.00"), "OLIVE GARDEN #88"),
        # just outside the band
        (date(2026, 8, 2), Decimal("45.99"), "OLIVE GARDEN #88"),
        (date(2026, 8, 2), Decimal("52.01"), "OLIVE GARDEN #88"),
    ]
    unnamed = _dining("40.00", "dinner")
    small = _dining("7.50", "Olive Garden")
    ledgers = {
        4: [unnamed],
        6: [small],
    }
    for index, (when, amount, description) in enumerate(cases):
        ledger = ledgers.get(index, [manual])
        assigned = assign_inbox_matches([(None, when, amount, description)], ledger)
        assert assigned == {}, (index, amount, description)

    edges = assign_inbox_matches(
        [
            (None, date(2026, 8, 2), Decimal("46.00"), "OLIVE GARDEN #88"),
            (None, date(2026, 8, 2), Decimal("52.00"), "OLIVE GARDEN #88"),
        ],
        [manual],
    )
    # 15% and 30% are both in range. One log takes the gap closer to 20%.
    assert set(edges) == {0}
    assert edges[0].amount_delta == Decimal("6.00")


def test_tip_gap_does_not_guess_between_similar_logs() -> None:
    first = _dining("40.00", "Olive Garden")
    second = _dining("40.50", "Olive Garden")
    assigned = assign_inbox_matches(
        [(None, date(2026, 8, 2), Decimal("48.00"), "OLIVE GARDEN #88")],
        [first, second],
    )
    assert assigned == {}


def test_tip_gap_prefers_the_nearer_day_and_skips_imported_rows() -> None:
    same_day = _dining("40.00", "Olive Garden", day=2)
    next_day = _dining("40.00", "Olive Garden", day=3)
    assigned = assign_inbox_matches(
        [(None, date(2026, 8, 2), Decimal("48.00"), "OLIVE GARDEN #88")],
        [next_day, same_day],
    )
    assert assigned[0].transaction_id == same_day.id

    linked = _dining("40.00", "Olive Garden", imported=True)
    assert (
        assign_inbox_matches(
            [(None, date(2026, 8, 2), Decimal("48.00"), "OLIVE GARDEN #88")],
            [linked],
        )
        == {}
    )


def test_rounding_match_skips_already_imported_rows() -> None:
    linked = _dining("42.00", "Costco", imported=True)
    manual = _dining("42.00", "Costco")
    posted = (None, date(2026, 8, 2), Decimal("42.18"), "COSTCO WHSE #123")
    assert assign_inbox_matches([posted], [linked]) == {}
    assigned = assign_inbox_matches([posted], [linked, manual])
    assert set(assigned) == {0}
    assert assigned[0].transaction_id == manual.id


def test_rounding_match_keeps_a_row_from_the_tip_pass() -> None:
    manual = _dining("42.00", "Costco")
    assigned = assign_inbox_matches(
        [
            (None, date(2026, 8, 2), Decimal("42.18"), "COSTCO WHSE #123"),
            (None, date(2026, 8, 2), Decimal("50.40"), "COSTCO WHSE #123"),
        ],
        [manual],
    )
    assert set(assigned) == {0}
    assert assigned[0].transaction_id == manual.id
    assert assigned[0].amount_delta == Decimal("0.18")
