"""Import inbox: preview a CSV, stage a date range, accept / merge / skip."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import date, timedelta
from uuid import UUID

from fastapi import HTTPException, UploadFile
from sqlalchemy import func, select
from sqlalchemy.orm import Session, joinedload

from app.enums import CategoryKind, ImportCandidateStatus, ImportMatchKind
from app.models import Category, ImportBatch, ImportCandidate, MerchantRule, Transaction, User
from app.services.imports.fingerprints import (
    identical_rows_warning,
    merchant_key as fingerprint_merchant_key,
    merchant_keys_related,
    take_unique_fingerprints,
)
from app.services.imports.matching import (
    TIGHT_DATE_WINDOW_DAYS,
    LedgerRow,
    assign_inbox_matches,
)
from app.services.imports.labels import best_category_for_issuer_label
from app.services.imports.parsers import ParseError, ParseResult, ParsedRow, parse_statement
from app.services.transactions import sync_pair_from

MAX_CSV_BYTES = 2 * 1024 * 1024
MAX_ROWS = 5000


def _usable_expense_id(
    db: Session, user: User, category_id: UUID | None
) -> UUID | None:
    if category_id is None:
        return None
    cat = db.scalar(
        select(Category).where(Category.id == category_id, Category.user_id == user.id)
    )
    if cat is None or cat.archived or cat.kind != CategoryKind.expense.value:
        return None
    return cat.id


def _like_prefix(token: str) -> str:
    escaped = (
        token.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    )
    return escaped + "%"


def _suggest_from_tracker(db: Session, user: User, key: str) -> UUID | None:
    token = key.split()[0] if key else ""
    if len(token) < 4:
        return None
    rows = db.scalars(
        select(Transaction)
        .join(Category)
        .where(
            Transaction.user_id == user.id,
            Category.kind == CategoryKind.expense.value,
            Category.archived.is_(False),
            Transaction.note.is_not(None),
            func.lower(Transaction.note).like(_like_prefix(token), escape="\\"),
        )
        .order_by(Transaction.date.desc(), Transaction.created_at.desc())
        .limit(40)
    ).all()
    for tx in rows:
        note_key = fingerprint_merchant_key(tx.note or "")
        if merchant_keys_related(key, note_key):
            return tx.category_id
    return None


@dataclass(frozen=True)
class CategorySuggestion:
    category_id: UUID
    source: str  # merchant | issuer | label


def _merchant_rule(
    db: Session, user: User, merchant_key: str
) -> MerchantRule | None:
    return db.scalar(
        select(MerchantRule).where(
            MerchantRule.user_id == user.id,
            MerchantRule.merchant_key == merchant_key,
        )
    )


def _suggest_from_issuer_history(
    db: Session, user: User, issuer_category: str | None
) -> UUID | None:
    label = (issuer_category or "").strip()
    if not label:
        return None
    rows = list(
        db.scalars(
            select(ImportCandidate)
            .where(
                ImportCandidate.user_id == user.id,
                func.lower(ImportCandidate.issuer_category) == label.lower(),
                ImportCandidate.status.in_(
                    [
                        ImportCandidateStatus.accepted.value,
                        ImportCandidateStatus.merged.value,
                    ]
                ),
                ImportCandidate.category_id.is_not(None),
            )
            .order_by(ImportCandidate.updated_at.desc())
            .limit(80)
        ).all()
    )
    return _top_usable_category(
        rows, lambda category_id: _usable_expense_id(db, user, category_id)
    )


def _suggest_from_issuer_label(
    db: Session, user: User, issuer_category: str | None
) -> UUID | None:
    cats = db.scalars(
        select(Category)
        .where(
            Category.user_id == user.id,
            Category.kind == CategoryKind.expense.value,
            Category.archived.is_(False),
        )
        .order_by(Category.sort_order, Category.name)
    ).all()
    return best_category_for_issuer_label(
        issuer_category, [(c.id, c.name) for c in cats]
    )


@dataclass
class _SuggestCache:
    """Prefetched suggestion inputs for one inbox pass.

    A key that is present, even when the value is None, is a finished answer.
    """

    rules: dict[str, MerchantRule | None]
    prev: dict[str, ImportCandidate | None]
    tracker: dict[str, UUID | None]
    usable: dict[UUID, UUID | None]
    issuer_hist: dict[str, UUID | None]
    label: dict[str, UUID | None]


def _top_usable_category(
    rows: list[ImportCandidate],
    usable_of,
) -> UUID | None:
    usable: list[UUID] = []
    seen: dict[UUID, UUID | None] = {}
    for row in rows:
        if row.category_id is None:
            continue
        if row.category_id not in seen:
            seen[row.category_id] = usable_of(row.category_id)
        found = seen[row.category_id]
        if found is not None:
            usable.append(found)
    if not usable:
        return None
    counts = Counter(usable)
    top = max(counts.values())
    for category_id in usable:
        if counts[category_id] == top:
            return category_id
    return None


def _usable_from_cache(
    db: Session,
    user: User,
    category_id: UUID | None,
    cache: _SuggestCache | None,
) -> UUID | None:
    if category_id is None:
        return None
    if cache is not None and category_id in cache.usable:
        return cache.usable[category_id]
    found = _usable_expense_id(db, user, category_id)
    if cache is not None:
        cache.usable[category_id] = found
    return found


def _load_usable_categories(
    db: Session, user: User, category_ids: set[UUID]
) -> dict[UUID, UUID | None]:
    if not category_ids:
        return {}
    cats = db.scalars(
        select(Category).where(
            Category.id.in_(category_ids),
            Category.user_id == user.id,
        )
    ).all()
    by_id = {cat.id: cat for cat in cats}
    usable: dict[UUID, UUID | None] = {}
    for category_id in category_ids:
        cat = by_id.get(category_id)
        if (
            cat is not None
            and not cat.archived
            and cat.kind == CategoryKind.expense.value
        ):
            usable[category_id] = category_id
        else:
            usable[category_id] = None
    return usable


def _build_suggest_cache(
    db: Session, user: User, items: list[ImportCandidate]
) -> _SuggestCache:
    """Load suggestion inputs in a handful of queries instead of one per row."""
    keys = sorted({(c.merchant_key or "").strip() for c in items if (c.merchant_key or "").strip()})
    labels = sorted(
        {(c.issuer_category or "").strip() for c in items if (c.issuer_category or "").strip()}
    )
    cache = _SuggestCache(
        rules={key: None for key in keys},
        prev={key: None for key in keys},
        tracker={key: None for key in keys},
        usable={},
        issuer_hist={},
        label={},
    )
    if keys:
        for rule in db.scalars(
            select(MerchantRule).where(
                MerchantRule.user_id == user.id,
                MerchantRule.merchant_key.in_(keys),
            )
        ).all():
            cache.rules[rule.merchant_key] = rule
        prev_rows = db.scalars(
            select(ImportCandidate)
            .where(
                ImportCandidate.user_id == user.id,
                ImportCandidate.merchant_key.in_(keys),
                ImportCandidate.status.in_(
                    [
                        ImportCandidateStatus.accepted.value,
                        ImportCandidateStatus.merged.value,
                    ]
                ),
                ImportCandidate.category_id.is_not(None),
            )
            .distinct(ImportCandidate.merchant_key)
            .order_by(
                ImportCandidate.merchant_key, ImportCandidate.updated_at.desc()
            )
        ).all()
        for row in prev_rows:
            cache.prev[row.merchant_key] = row

    hist_by_label: dict[str, list[ImportCandidate]] = {
        label.lower(): [] for label in labels
    }
    if labels:
        rank = func.row_number().over(
            partition_by=func.lower(ImportCandidate.issuer_category),
            order_by=ImportCandidate.updated_at.desc(),
        )
        ranked = (
            select(ImportCandidate.id.label("id"), rank.label("rn"))
            .where(
                ImportCandidate.user_id == user.id,
                func.lower(ImportCandidate.issuer_category).in_(
                    [label.lower() for label in labels]
                ),
                ImportCandidate.status.in_(
                    [
                        ImportCandidateStatus.accepted.value,
                        ImportCandidateStatus.merged.value,
                    ]
                ),
                ImportCandidate.category_id.is_not(None),
            )
            .subquery()
        )
        hist_rows = db.scalars(
            select(ImportCandidate)
            .join(ranked, ImportCandidate.id == ranked.c.id)
            .where(ranked.c.rn <= 80)
        ).all()
        for row in hist_rows:
            label_key = (row.issuer_category or "").strip().lower()
            bucket = hist_by_label.get(label_key)
            if bucket is not None:
                bucket.append(row)

    category_ids: set[UUID] = set()
    for rule in cache.rules.values():
        if rule is not None and rule.category_id is not None:
            category_ids.add(rule.category_id)
    for prev in cache.prev.values():
        if prev is not None and prev.category_id is not None:
            category_ids.add(prev.category_id)
    for group in hist_by_label.values():
        for row in group:
            if row.category_id is not None:
                category_ids.add(row.category_id)
    cache.usable = _load_usable_categories(db, user, category_ids)

    for label_key, group in hist_by_label.items():
        group.sort(key=lambda row: row.updated_at, reverse=True)
        cache.issuer_hist[label_key] = _top_usable_category(
            group[:80], lambda category_id: cache.usable.get(category_id)
        )

    expense_pairs: list[tuple[UUID, str]] | None = None
    if labels:
        expense_pairs = [
            (cat.id, cat.name)
            for cat in db.scalars(
                select(Category)
                .where(
                    Category.user_id == user.id,
                    Category.kind == CategoryKind.expense.value,
                    Category.archived.is_(False),
                )
                .order_by(Category.sort_order, Category.name)
            ).all()
        ]
        for label in labels:
            cache.label[label.lower()] = best_category_for_issuer_label(
                label, expense_pairs
            )

    for key in keys:
        rule = cache.rules.get(key)
        if rule is not None and cache.usable.get(rule.category_id):
            continue
        prev = cache.prev.get(key)
        if (
            prev is not None
            and prev.category_id is not None
            and cache.usable.get(prev.category_id)
        ):
            continue
        cache.tracker[key] = _suggest_from_tracker(db, user, key)
    return cache


def suggest_category(
    db: Session,
    user: User,
    *,
    merchant_key: str,
    issuer_category: str | None,
    cache: _SuggestCache | None = None,
) -> CategorySuggestion | None:
    """Prefill ladder: same merchant, then issuer-category history, then label.

    Same-payee memory always wins. A new payee can inherit the category other
    accepted merchants used for the same Discover label (Fuel → Gas). If that
    history is empty, a tight name match can still guess (Supermarkets →
    Groceries). Never auto-inserts; the inbox still requires Accept.
    """
    key = (merchant_key or "").strip()
    if key:
        if cache is not None and key in cache.rules:
            rule = cache.rules[key]
        else:
            rule = _merchant_rule(db, user, key)
        found = _usable_from_cache(
            db, user, rule.category_id if rule else None, cache
        )
        if found:
            return CategorySuggestion(found, "merchant")

        if cache is not None and key in cache.prev:
            prev = cache.prev[key]
        else:
            prev = db.scalar(
                select(ImportCandidate)
                .where(
                    ImportCandidate.user_id == user.id,
                    ImportCandidate.merchant_key == key,
                    ImportCandidate.status.in_(
                        [
                            ImportCandidateStatus.accepted.value,
                            ImportCandidateStatus.merged.value,
                        ]
                    ),
                    ImportCandidate.category_id.is_not(None),
                )
                .order_by(ImportCandidate.updated_at.desc())
                .limit(1)
            )
        found = _usable_from_cache(
            db, user, prev.category_id if prev else None, cache
        )
        if found:
            return CategorySuggestion(found, "merchant")

        if cache is not None and key in cache.tracker:
            tracked = cache.tracker[key]
        else:
            tracked = _suggest_from_tracker(db, user, key)
        found = _usable_from_cache(db, user, tracked, cache)
        if found:
            return CategorySuggestion(found, "merchant")

    label = (issuer_category or "").strip()
    label_key = label.lower()
    if label and cache is not None and label_key in cache.issuer_hist:
        found = cache.issuer_hist[label_key]
    else:
        found = _suggest_from_issuer_history(db, user, issuer_category)
    if found:
        return CategorySuggestion(found, "issuer")

    if label and cache is not None and label_key in cache.label:
        found = cache.label[label_key]
    else:
        found = _suggest_from_issuer_label(db, user, issuer_category)
    if found:
        return CategorySuggestion(found, "label")
    return None


def suggest_category_id(
    db: Session,
    user: User,
    *,
    merchant_key: str,
    issuer_category: str | None,
) -> UUID | None:
    sug = suggest_category(
        db, user, merchant_key=merchant_key, issuer_category=issuer_category
    )
    return None if sug is None else sug.category_id


def remember_merchant_category(
    db: Session,
    user: User,
    *,
    merchant_key: str,
    category_id: UUID,
    issuer_category: str | None = None,
) -> None:
    """Save the confirmed category and prefill other pending rows."""
    key = (merchant_key or "").strip()
    if key:
        existing = _merchant_rule(db, user, key)
        if existing is None:
            db.add(
                MerchantRule(
                    user_id=user.id,
                    merchant_key=key,
                    category_id=category_id,
                )
            )
        elif existing.category_id != category_id:
            existing.category_id = category_id
            db.add(existing)

        pending = db.scalars(
            select(ImportCandidate).where(
                ImportCandidate.user_id == user.id,
                ImportCandidate.merchant_key == key,
                ImportCandidate.status == ImportCandidateStatus.pending.value,
            )
        ).all()
        for cand in pending:
            if cand.category_id != category_id:
                cand.category_id = category_id
                db.add(cand)

    label = (issuer_category or "").strip()
    if not label:
        return
    siblings = db.scalars(
        select(ImportCandidate).where(
            ImportCandidate.user_id == user.id,
            func.lower(ImportCandidate.issuer_category) == label.lower(),
            ImportCandidate.status == ImportCandidateStatus.pending.value,
        )
    ).all()
    if not siblings:
        return
    # One lookup for every sibling payee. Doing this per row made Merge and
    # Keep both wait on a query for each pending charge that shares the label.
    sibling_keys = list({cand.merchant_key for cand in siblings})
    rules_by_key = {
        rule.merchant_key: rule
        for rule in db.scalars(
            select(MerchantRule).where(
                MerchantRule.user_id == user.id,
                MerchantRule.merchant_key.in_(sibling_keys),
            )
        ).all()
    }
    usable = _load_usable_categories(
        db,
        user,
        {
            rule.category_id
            for rule in rules_by_key.values()
            if rule.category_id is not None
        },
    )
    for cand in siblings:
        own = rules_by_key.get(cand.merchant_key)
        own_id = usable.get(own.category_id) if own is not None else None
        next_id = own_id or category_id
        if cand.category_id != next_id:
            cand.category_id = next_id
            db.add(cand)


def _suggestion_cache_key(merchant_key: str, issuer_category: str | None) -> tuple[str, str]:
    return (merchant_key, (issuer_category or "").strip())


def _fill_suggested_categories(
    db: Session, user: User, items: list[ImportCandidate]
) -> None:
    if not items:
        return
    loaded = _build_suggest_cache(db, user, items)
    cache: dict[tuple[str, str], CategorySuggestion | None] = {}
    for cand in items:
        key = _suggestion_cache_key(cand.merchant_key, cand.issuer_category)
        if key not in cache:
            cache[key] = suggest_category(
                db,
                user,
                merchant_key=cand.merchant_key,
                issuer_category=cand.issuer_category,
                cache=loaded,
            )
        sug = cache[key]
        if cand.category_id is None and sug is not None:
            cand.category_id = sug.category_id
            db.add(cand)
        if cand.category_id is not None and sug is not None and sug.category_id == cand.category_id:
            cand.category_source = sug.source
        else:
            cand.category_source = None


def read_csv_upload(file: UploadFile) -> tuple[str, str]:
    filename = (file.filename or "statement.csv").strip() or "statement.csv"
    if len(filename) > 255:
        filename = filename[:255]
    lower = filename.lower()
    if not (lower.endswith(".csv") or lower.endswith(".txt")):
        raise HTTPException(
            status_code=400,
            detail="Please upload a .csv statement file.",
        )
    raw = file.file.read(MAX_CSV_BYTES + 1)
    if not raw:
        raise HTTPException(status_code=400, detail="File is empty.")
    if len(raw) > MAX_CSV_BYTES:
        raise HTTPException(
            status_code=400,
            detail="CSV is too large (max 2 MB).",
        )
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("latin-1")
    return filename, text


def parse_csv_text(text: str, filename: str) -> ParseResult:
    try:
        result = parse_statement(text, filename=filename)
    except ParseError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if len(result.rows) > MAX_ROWS:
        raise HTTPException(
            status_code=400,
            detail=f"CSV has too many rows (max {MAX_ROWS}).",
        )
    return result


def preview_from_parse(parsed: ParseResult) -> dict:
    importable = parsed.importable
    dates = [row.trans_date for row in importable]
    warnings = list(parsed.warnings)
    _kept, identical_extra = take_unique_fingerprints(
        [row.fingerprint for row in importable]
    )
    identical_warning = identical_rows_warning(identical_extra)
    if identical_warning:
        warnings.append(identical_warning)
    return {
        "source": parsed.source,
        "date_min": min(dates) if dates else None,
        "date_max": max(dates) if dates else None,
        "total_rows": len(parsed.rows),
        "importable_count": len(importable),
        "payment_count": len(parsed.payments),
        "credit_count": sum(1 for row in importable if row.amount < 0),
        "warnings": warnings,
        "rows": [
            {
                "trans_date": row.trans_date,
                "post_date": row.post_date,
                "amount": row.amount,
                "description": row.description,
                "issuer_category": row.issuer_category,
                "is_credit": row.amount < 0,
            }
            for row in importable
        ],
    }


def _known_fingerprints(db: Session, user: User) -> set[str]:
    cand = db.scalars(
        select(ImportCandidate.fingerprint).where(ImportCandidate.user_id == user.id)
    ).all()
    tx = db.scalars(
        select(Transaction.import_fingerprint).where(
            Transaction.user_id == user.id,
            Transaction.import_fingerprint.is_not(None),
        )
    ).all()
    return {fp for fp in [*cand, *tx] if fp}


def _expense_ledger(db: Session, user: User, start: date, end: date) -> list[LedgerRow]:
    rows = db.scalars(
        select(Transaction)
        .join(Category)
        .options(joinedload(Transaction.category))
        .where(
            Transaction.user_id == user.id,
            Category.kind == CategoryKind.expense.value,
            Transaction.date >= start,
            Transaction.date <= end,
        )
    ).unique().all()
    out: list[LedgerRow] = []
    for tx in rows:
        cat = tx.category
        if cat is None:
            continue
        out.append(
            LedgerRow(
                id=tx.id,
                date=tx.date,
                amount=tx.amount,
                note=tx.note,
                category_id=tx.category_id,
                category_name=cat.name,
                already_imported=tx.import_fingerprint is not None,
            )
        )
    return out


def _apply_matches(db: Session, user: User, candidates: list[ImportCandidate]) -> None:
    pending = [c for c in candidates if c.status == ImportCandidateStatus.pending.value]
    if not pending:
        return
    start = min(c.trans_date for c in pending) - timedelta(days=TIGHT_DATE_WINDOW_DAYS)
    end = max(c.trans_date for c in pending) + timedelta(days=TIGHT_DATE_WINDOW_DAYS)
    ledger = _expense_ledger(db, user, start, end)
    payload = [(c, c.trans_date, c.amount, c.description) for c in pending]
    assigned = assign_inbox_matches(payload, ledger)
    for idx, cand in enumerate(pending):
        match = assigned.get(idx)
        if match is None:
            cand.matched_transaction_id = None
            cand.match_kind = ImportMatchKind.none.value
        else:
            cand.matched_transaction_id = match.transaction_id
            cand.match_kind = ImportMatchKind.fuzzy.value
        db.add(cand)


def commit_import(
    db: Session,
    user: User,
    *,
    filename: str,
    parsed: ParseResult,
    date_from: date,
    date_to: date,
) -> ImportBatch:
    if date_from > date_to:
        raise HTTPException(status_code=400, detail="From date must be on or before To date.")

    known = _known_fingerprints(db, user)
    in_range: list[ParsedRow] = []
    out_of_range = 0
    for row in parsed.importable:
        if date_from <= row.trans_date <= date_to:
            in_range.append(row)
        else:
            out_of_range += 1

    # Exact repeats (already imported, or a second identical line in this file)
    # are ignored. Two copies of the same date/amount/description share a
    # fingerprint; inserting both would violate the unique key and fail the import.
    keep, duplicate_count = take_unique_fingerprints(
        [row.fingerprint for row in in_range], known
    )
    new_rows = [in_range[index] for index in keep]

    batch = ImportBatch(
        user_id=user.id,
        source=parsed.source,
        filename=filename,
        date_from=date_from,
        date_to=date_to,
        imported_count=len(new_rows),
        skipped_payment_count=len(parsed.payments),
        skipped_duplicate_count=duplicate_count,
        skipped_out_of_range_count=out_of_range,
    )
    db.add(batch)
    db.flush()

    created: list[ImportCandidate] = []
    suggestion_cache: dict[tuple[str, str], UUID | None] = {}
    for row in new_rows:
        cache_key = _suggestion_cache_key(row.merchant_key, row.issuer_category)
        if cache_key not in suggestion_cache:
            suggestion_cache[cache_key] = suggest_category_id(
                db,
                user,
                merchant_key=row.merchant_key,
                issuer_category=row.issuer_category,
            )
        suggested = suggestion_cache[cache_key]
        cand = ImportCandidate(
            user_id=user.id,
            batch_id=batch.id,
            source=row.source,
            fingerprint=row.fingerprint,
            trans_date=row.trans_date,
            post_date=row.post_date,
            amount=row.amount,
            description=row.description,
            merchant_key=row.merchant_key,
            issuer_category=row.issuer_category,
            status=ImportCandidateStatus.pending.value,
            category_id=suggested,
            match_kind=ImportMatchKind.none.value,
        )
        db.add(cand)
        created.append(cand)
    db.flush()
    _apply_matches(db, user, created)
    db.commit()
    return db.scalar(select(ImportBatch).where(ImportBatch.id == batch.id))  # type: ignore[return-value]


def _pending_rows(db: Session, user: User) -> list[ImportCandidate]:
    return list(
        db.scalars(
            select(ImportCandidate)
            .options(
                joinedload(ImportCandidate.category),
                joinedload(ImportCandidate.matched_transaction).joinedload(
                    Transaction.category
                ),
            )
            .where(
                ImportCandidate.user_id == user.id,
                ImportCandidate.status == ImportCandidateStatus.pending.value,
            )
            .order_by(
                ImportCandidate.trans_date.desc(), ImportCandidate.created_at.desc()
            )
        )
        .unique()
        .all()
    )


def _pending_signature(
    items: list[ImportCandidate],
) -> list[tuple[UUID, UUID | None, str, UUID | None]]:
    return [
        (row.id, row.matched_transaction_id, row.match_kind, row.category_id)
        for row in items
    ]


def list_pending(db: Session, user: User) -> list[ImportCandidate]:
    items = _pending_rows(db, user)
    if not items:
        return items
    before = _pending_signature(items)
    _apply_matches(db, user, items)
    _fill_suggested_categories(db, user, items)
    if _pending_signature(items) == before:
        # Matches and categories were already current. Skip the write and the
        # second read so reviewing the inbox does not rewrite every row.
        return items
    db.commit()
    items = _pending_rows(db, user)
    _fill_suggested_categories(db, user, items)
    return items


def pending_count(db: Session, user: User) -> int:
    return int(
        db.scalar(
            select(func.count()).where(
                ImportCandidate.user_id == user.id,
                ImportCandidate.status == ImportCandidateStatus.pending.value,
            )
        )
        or 0
    )


def _pending_candidate(db: Session, user: User, candidate_id: UUID) -> ImportCandidate:
    cand = db.scalar(
        select(ImportCandidate)
        .options(
            joinedload(ImportCandidate.category),
            joinedload(ImportCandidate.matched_transaction).joinedload(Transaction.category),
        )
        .where(
            ImportCandidate.id == candidate_id,
            ImportCandidate.user_id == user.id,
        )
    )
    if cand is None:
        raise HTTPException(status_code=404, detail="Import row not found")
    if cand.status != ImportCandidateStatus.pending.value:
        raise HTTPException(status_code=400, detail="That import row is already resolved")
    return cand


def _expense_category(db: Session, user: User, category_id: UUID) -> Category:
    cat = db.scalar(
        select(Category).where(Category.id == category_id, Category.user_id == user.id)
    )
    if cat is None:
        raise HTTPException(status_code=404, detail="Category not found")
    if cat.archived:
        raise HTTPException(status_code=400, detail="Cannot log against an archived category")
    if cat.kind != CategoryKind.expense.value:
        raise HTTPException(
            status_code=400,
            detail="Imported card charges must use an expense category",
        )
    return cat


def set_candidate_category(
    db: Session, user: User, candidate_id: UUID, category_id: UUID
) -> ImportCandidate:
    cand = _pending_candidate(db, user, candidate_id)
    _expense_category(db, user, category_id)
    cand.category_id = category_id
    db.add(cand)
    db.commit()
    return _pending_candidate(db, user, candidate_id)


def accept_candidate(
    db: Session, user: User, candidate_id: UUID, category_id: UUID
) -> ImportCandidate:
    cand = _pending_candidate(db, user, candidate_id)
    cat = _expense_category(db, user, category_id)
    note = cand.description[:2000]
    tx = Transaction(
        user_id=user.id,
        category_id=cat.id,
        amount=cand.amount,
        date=cand.trans_date,
        note=note,
        import_fingerprint=cand.fingerprint,
    )
    db.add(tx)
    db.flush()
    cand.status = ImportCandidateStatus.accepted.value
    cand.category_id = cat.id
    cand.accepted_transaction_id = tx.id
    db.add(cand)
    db.flush()
    remember_merchant_category(
        db,
        user,
        merchant_key=cand.merchant_key,
        category_id=cat.id,
        issuer_category=cand.issuer_category,
    )
    db.commit()
    return db.scalar(
        select(ImportCandidate)
        .options(joinedload(ImportCandidate.accepted_transaction))
        .where(ImportCandidate.id == cand.id)
    )  # type: ignore[return-value]


def skip_candidate(db: Session, user: User, candidate_id: UUID) -> ImportCandidate:
    cand = _pending_candidate(db, user, candidate_id)
    cand.status = ImportCandidateStatus.skipped.value
    db.add(cand)
    db.commit()
    return cand


def merge_candidate(
    db: Session,
    user: User,
    candidate_id: UUID,
    transaction_id: UUID | None = None,
) -> ImportCandidate:
    cand = _pending_candidate(db, user, candidate_id)
    target_id = transaction_id or cand.matched_transaction_id
    if target_id is None:
        raise HTTPException(
            status_code=400,
            detail="Pick a tracker entry to merge into, or keep both as a new expense.",
        )
    tx = db.scalar(
        select(Transaction)
        .options(joinedload(Transaction.category))
        .where(Transaction.id == target_id, Transaction.user_id == user.id)
    )
    if tx is None:
        raise HTTPException(status_code=404, detail="Transaction not found")
    cat = tx.category
    if cat is None or cat.kind != CategoryKind.expense.value:
        raise HTTPException(
            status_code=400,
            detail="Can only merge card charges into an expense tracker entry",
        )
    # Keep category, note, and paid-from pair; replace rounded amount with posted.
    # A full-bucket cover follows the posted amount. A partial cover stays put.
    previous_amount = tx.amount
    tx.amount = cand.amount
    if not (tx.note or "").strip():
        tx.note = cand.description[:2000]
    if tx.import_fingerprint and tx.import_fingerprint != cand.fingerprint:
        raise HTTPException(
            status_code=400,
            detail="That tracker entry is already linked to a different imported row",
        )
    tx.import_fingerprint = cand.fingerprint
    sync_pair_from(db, user, tx, previous_amount=previous_amount)
    cand.status = ImportCandidateStatus.merged.value
    cand.matched_transaction_id = tx.id
    cand.accepted_transaction_id = tx.id
    cand.category_id = tx.category_id
    db.add(tx)
    db.add(cand)
    db.flush()
    remember_merchant_category(
        db,
        user,
        merchant_key=cand.merchant_key,
        category_id=tx.category_id,
        issuer_category=cand.issuer_category,
    )
    db.commit()
    return db.scalar(
        select(ImportCandidate)
        .options(joinedload(ImportCandidate.accepted_transaction))
        .where(ImportCandidate.id == cand.id)
    )  # type: ignore[return-value]
