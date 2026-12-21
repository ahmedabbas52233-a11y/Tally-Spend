"""ETL pipeline: load, normalize, enrich transactions."""
from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from itertools import chain, pairwise
from typing import Dict, Iterable, Mapping

import pandas as pd

DEFAULT_COLUMNS = {
    "date": ["date", "transaction_date", "posted", "posting_date", "txn_date"],
    # NOTE: "debit"/"credit" are intentionally NOT listed here — they're handled
    # by dedicated merge logic in normalize() so income isn't silently dropped
    # when a statement uses separate Debit/Credit columns instead of one signed Amount.
    "amount": ["amount", "amt", "transaction_amount", "value", "sum"],
    "description": ["description", "details", "narration", "memo", "narrative", "payee"],
    "account": ["account", "account_name", "source", "wallet", "bank", "card"],
}

CATEGORY_RULES = {
    "Groceries": [
        "supermarket", "grocery", "mart", "store", "hyper", "wal-mart", "walmart",
        "costco", "target", "whole foods", "aldi", "lidl",
    ],
    "Transport": [
        "uber", "lyft", "taxi", "metro", "bus", "rail", "petrol", "fuel",
        "gas station", "shell", "bp ", "exxon", "car wash", "parking", "toll",
    ],
    "Utilities": [
        "electric", "water", "gas bill", "utility", "k-electric", "ptcl",
        "internet", "broadband", "phone bill", "mobile",
    ],
    "Entertainment": [
        "netflix", "spotify", "cinema", "movie", "stadium", "theatre", "theater",
        "hbo", "disney", "prime video", "youtube", "gaming",
    ],
    "Salary": [
        "salary", "payroll", "payroll credit", "salary credit", "wage",
        "income deposit", "direct deposit",
    ],
    "Dining": [
        "restaurant", "cafe", "dining", "bistro", "kfc", "mcdonald", "burger",
        "pizza", "starbucks", "coffee", "eat", "grill", "kitchen", "food",
    ],
    "Shopping": [
        "amazon", "ebay", "shopify", "etsy", "fashion", "clothing",
        "apparel", "shoes", "mall", "retail",
    ],
    "Health": [
        "pharmacy", "hospital", "clinic", "medical", "dental",
        "health", "fitness", "gym", "wellness",
    ],
    "Education": [
        "tuition", "course", "university", "college", "school",
        "book", "library", "learning", "udemy",
    ],
    "Travel": [
        "airline", "flight", "hotel", "booking.com", "airbnb",
        "expedia", "travel", "vacation", "trip",
    ],
}

COMMON_WORDS = {
    "online", "payment", "transfer", "to", "from", "debit", "credit", "pos", "atm",
    "purchase", "transaction", "ref", "number", "id", "date", "thank", "you",
    "processed", "completed", "pending", "authorized", "recurring",
}


def _find_column(cols: Iterable[str], candidates: Mapping[str, Iterable[str]]) -> Dict[str, str]:
    mapping: Dict[str, str] = {}
    lower = {c.lower().strip(): c for c in cols}
    for canon, names in candidates.items():
        for n in names:
            if n.lower().strip() in lower:
                mapping[canon] = lower[n.lower().strip()]
                break
    return mapping


def load_csv(path) -> pd.DataFrame:
    return pd.read_csv(path, dtype=str, keep_default_na=False)


def extract_merchant(description: str) -> str:
    if not isinstance(description, str) or not description.strip():
        return "Unknown"
    s = re.sub(r"[^a-z\s]", " ", description.lower())
    tokens = [t for t in s.split() if len(t) > 2]
    for t in tokens:
        if t not in COMMON_WORDS:
            return t.title()
    return description.strip()[:30].title()


def assign_category(merchant: str, description: str = "") -> str:
    text = f"{merchant} {description}".lower()
    for cat, keywords in CATEGORY_RULES.items():
        for kw in keywords:
            if kw in text:
                return cat
    return "Other"


def _clean_numeric_series(s: pd.Series) -> pd.Series:
    """Parse currency-formatted strings: strips $/£/€ symbols, thousands
    separators, surrounding whitespace, and converts accounting-style
    parenthesized negatives e.g. "(123.45)" -> "-123.45" before casting."""
    s = s.astype(str).str.strip()
    is_paren_negative = s.str.match(r"^\(.*\)$")
    s = s.str.replace(r"[()$£€,]", "", regex=True)
    out = pd.to_numeric(s, errors="coerce")
    out = out.where(~is_paren_negative, -out.abs())
    return out


def normalize(df: pd.DataFrame, source_name: str = "import") -> pd.DataFrame:
    df = df.copy()
    df.columns = [str(c).strip() for c in df.columns]
    mapping = _find_column(df.columns, DEFAULT_COLUMNS)

    # Date
    date_col = mapping.get("date") or next(
        (c for c in df.columns if "date" in c.lower()), None
    )
    if date_col and date_col in df.columns:
        df["date"] = pd.to_datetime(df[date_col], errors="coerce").dt.date
    else:
        df["date"] = pd.NaT

    # Amount — three strategies, in priority order:
    #   1. A single explicit amount-like column (amount, amt, transaction_amount, value, sum)
    #   2. Separate Debit + Credit columns (very common in real bank exports) -> merge
    #      into one signed column: debit becomes negative, credit stays positive.
    #   3. Heuristic fallback: pick whichever column is >50% numeric.
    lower_cols = {c.lower().strip(): c for c in df.columns}
    debit_col  = lower_cols.get("debit")
    credit_col = lower_cols.get("credit")
    single_amount_names = ["amount", "amt", "transaction_amount", "value", "sum"]
    single_amt_col = next((lower_cols[n] for n in single_amount_names if n in lower_cols), None)

    if single_amt_col:
        df["amount"] = _clean_numeric_series(df[single_amt_col])
    elif debit_col and credit_col:
        debit_vals  = _clean_numeric_series(df[debit_col]).fillna(0)
        credit_vals = _clean_numeric_series(df[credit_col]).fillna(0)
        # If a row has neither value present, amount should be NaN (dropped later),
        # not silently coerced to 0 — so re-flag rows where both source cells were blank.
        both_blank = (df[debit_col].astype(str).str.strip() == "") & (df[credit_col].astype(str).str.strip() == "")
        df["amount"] = (credit_vals - debit_vals).where(~both_blank, pd.NA)
    elif debit_col:
        # Debit-only ledger (e.g. an expenses-only export): every value is an outflow.
        df["amount"] = -_clean_numeric_series(df[debit_col]).abs()
    elif credit_col:
        # Credit-only ledger (e.g. an income-only export): every value is an inflow.
        df["amount"] = _clean_numeric_series(df[credit_col]).abs()
    else:
        amt_col = None
        for c in df.columns:
            try:
                converted = pd.to_numeric(df[c].replace("", "0"), errors="coerce")
                if converted.notna().sum() > len(df) * 0.5:
                    amt_col = c
                    break
            except Exception:
                continue
        df["amount"] = _clean_numeric_series(df[amt_col]) if amt_col else pd.NA

    # Description
    desc_col = mapping.get("description") or next(
        (c for c in df.columns if any(k in c.lower() for k in ("desc", "memo", "narr"))),
        None,
    )
    df["description"] = df[desc_col].astype(str).str.strip() if desc_col and desc_col in df.columns else ""

    # Account
    acc_col = mapping.get("account")
    df["account"] = df[acc_col].astype(str).str.strip() if acc_col and acc_col in df.columns else source_name

    # Derived fields
    df["merchant"] = df["description"].apply(extract_merchant)
    df["category"] = df.apply(
        lambda r: assign_category(r["merchant"], r["description"]), axis=1
    )
    df["is_recurring"] = False
    df["tags"] = ""

    rows_before_drop = len(df)
    df = df.dropna(subset=["date", "amount"])
    dropped = rows_before_drop - len(df)
    cols = ["date", "amount", "description", "merchant", "category", "account", "is_recurring", "tags"]
    result = df[cols].reset_index(drop=True)
    result.attrs["rows_dropped"] = dropped
    result.attrs["rows_in"] = rows_before_drop
    return result


def _price_series(group, months_window, tolerance):
    """Take the best-supported band first, then look for other subscriptions."""
    if tolerance == 0:
        for _, exact in group.groupby("amount"):
            if exact["month"].nunique() >= months_window:
                yield exact.index
        return

    ordered = group.sort_values("amount")
    while not ordered.empty and len(ordered) >= months_window:
        amounts = ordered["amount"].tolist()
        months = ordered["month"].tolist()
        best = None
        best_score = (months_window, 0)
        # Even-sized series can centre between two adjacent prices.
        prices = list(dict.fromkeys(amounts))
        midpoints = ((a + b) / 2 for a, b in pairwise(prices))
        for candidate in chain(prices, midpoints):
            radius = abs(candidate) * tolerance
            start = bisect_left(amounts, candidate - radius)
            end = bisect_right(amounts, candidate + radius)
            if start >= end or end - start < best_score[0]:
                continue

            # A price near the edge can include a one-off charge. Check the
            # actual median before counting the months in this band.
            median = (amounts[(start + end - 1) // 2] + amounts[(start + end) // 2]) / 2
            radius = abs(median) * tolerance
            if amounts[start] < median - radius or amounts[end - 1] > median + radius:
                continue
            score = (len(set(months[start:end])), end - start)
            if score > best_score:
                best = ordered.index[start:end]
                best_score = score
                if end - start == len(ordered):
                    break

        if best is None:
            break
        yield best
        ordered = ordered.drop(best)


def detect_recurring(
    df: pd.DataFrame, months_window: int = 3, tolerance: float = 0.10
) -> pd.DataFrame:
    """Match payments within a fraction of their series median across distinct months."""
    if not 0 <= tolerance < 1:
        raise ValueError("tolerance must be in [0, 1)")

    df = df.copy()
    months = pd.to_datetime(df["date"]).dt.to_period("M")
    payments = df[["merchant", "amount"]].reset_index(drop=True)
    payments["month"] = months.array
    recurring = [False] * len(df)
    for _, group in payments.dropna().groupby("merchant"):
        for series in _price_series(group, months_window, tolerance):
            for pos in series:
                recurring[pos] = True
    df["is_recurring"] = pd.array(recurring, dtype=bool)
    return df
