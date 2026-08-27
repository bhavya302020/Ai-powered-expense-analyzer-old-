"""Read-side aggregations for the analytics and dashboard endpoints.

All money grouping lives here as plain SQL GROUP BY queries so the Flask routes
stay thin and the app never pulls every row into Python just to sum it. Every
function is scoped by user_id.

DECIMAL values from the driver come back as Decimal; callers serialize with
`floatify` so the JSON carries plain numbers.
"""

from decimal import Decimal
from datetime import date, timedelta

import db


def floatify(value):
    """Decimal/date -> JSON-friendly primitive."""
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (date,)):
        return value.strftime('%Y-%m-%d')
    return value


def _rows(sql, params):
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall()


def _clean(rows):
    return [{k: floatify(v) for k, v in row.items()} for row in rows]


def month_totals(user_id):
    """Per-month credit/debit/net/count, newest month first.

    This is both the dashboard's month picker source and the monthly-trend
    table. Latest first satisfies "show the latest month analysis firstly".
    """
    rows = _rows(
        "SELECT month, "
        "       SUM(credit) AS credits, "
        "       SUM(debit) AS debits, "
        "       SUM(credit) - SUM(debit) AS net, "
        "       COUNT(*) AS txns "
        "FROM transactions WHERE user_id=%s "
        "GROUP BY month ORDER BY month DESC",
        (user_id,)
    )
    return _clean(rows)


def months_present(user_id):
    """Just the list of YYYY-MM strings that have data, newest first."""
    rows = _rows(
        "SELECT DISTINCT month FROM transactions WHERE user_id=%s ORDER BY month DESC",
        (user_id,)
    )
    return [r['month'] for r in rows]


def month_summary(user_id, month):
    """Totals + deltas versus the previous chronological month.

    The delta is what replaces the hardcoded +2.5% / -1.2% cards. Percentages
    are None when there is no prior month or the prior value was zero, so the UI
    can show a dash instead of a fake or infinite figure.
    """
    cur_rows = _rows(
        "SELECT SUM(credit) AS credits, SUM(debit) AS debits, "
        "       SUM(credit) - SUM(debit) AS net, COUNT(*) AS txns "
        "FROM transactions WHERE user_id=%s AND month=%s",
        (user_id, month)
    )
    current = cur_rows[0] if cur_rows else {}
    credits = float(current.get('credits') or 0)
    debits = float(current.get('debits') or 0)
    txns = int(current.get('txns') or 0)

    prev_rows = _rows(
        "SELECT month FROM transactions "
        "WHERE user_id=%s AND month < %s ORDER BY month DESC LIMIT 1",
        (user_id, month)
    )
    prev_month = prev_rows[0]['month'] if prev_rows else None

    prev_credits = prev_debits = 0.0
    if prev_month:
        p = _rows(
            "SELECT SUM(credit) AS credits, SUM(debit) AS debits "
            "FROM transactions WHERE user_id=%s AND month=%s",
            (user_id, prev_month)
        )[0]
        prev_credits = float(p['credits'] or 0)
        prev_debits = float(p['debits'] or 0)

    def pct(cur, prev):
        if not prev:
            return None
        return round((cur - prev) / prev * 100, 1)

    return {
        'month': month,
        'previous_month': prev_month,
        'credits': round(credits, 2),
        'debits': round(debits, 2),
        'net': round(credits - debits, 2),
        'transactions': txns,
        'credits_delta_pct': pct(credits, prev_credits),
        'debits_delta_pct': pct(debits, prev_debits),
        'net_delta_pct': pct(credits - debits, prev_credits - prev_debits),
    }


def category_breakdown(user_id, month=None, from_date=None, to_date=None,
                       txn_type='Debit'):
    """Spend (or income) per category with share of total, largest first.

    Powers both the dashboard doughnut and the Transactions "By Category" view.
    """
    where = ["user_id=%s", "txn_type=%s"]
    params = [user_id, txn_type]
    if month:
        where.append("month=%s")
        params.append(month)
    if from_date:
        where.append("txn_date>=%s")
        params.append(from_date)
    if to_date:
        where.append("txn_date<=%s")
        params.append(to_date)

    amount_col = 'debit' if txn_type == 'Debit' else 'credit'
    rows = _rows(
        f"SELECT category, SUM({amount_col}) AS total, COUNT(*) AS txns "
        f"FROM transactions WHERE {' AND '.join(where)} "
        f"GROUP BY category ORDER BY total DESC",
        params
    )
    rows = _clean(rows)
    grand = sum(r['total'] for r in rows) or 0
    for r in rows:
        r['pct'] = round(r['total'] / grand * 100, 1) if grand else 0
    return {'total': round(grand, 2), 'categories': rows}


def daily_totals(user_id, from_date=None, to_date=None, month=None):
    """Per-day credit/debit, oldest first -- for the date-wise bar charts."""
    where = ["user_id=%s"]
    params = [user_id]
    if month:
        where.append("month=%s")
        params.append(month)
    if from_date:
        where.append("txn_date>=%s")
        params.append(from_date)
    if to_date:
        where.append("txn_date<=%s")
        params.append(to_date)

    rows = _rows(
        "SELECT txn_date, SUM(credit) AS credits, SUM(debit) AS debits, "
        "       COUNT(*) AS txns "
        f"FROM transactions WHERE {' AND '.join(where)} "
        "GROUP BY txn_date ORDER BY txn_date",
        params
    )
    return _clean(rows)


def top_merchants(user_id, month=None, from_date=None, to_date=None, limit=10):
    """Biggest debit counterparties by total, for the dashboard's merchants list."""
    where = ["user_id=%s", "txn_type='Debit'", "payee IS NOT NULL", "payee<>''"]
    params = [user_id]
    if month:
        where.append("month=%s")
        params.append(month)
    if from_date:
        where.append("txn_date>=%s")
        params.append(from_date)
    if to_date:
        where.append("txn_date<=%s")
        params.append(to_date)

    rows = _rows(
        "SELECT payee, SUM(debit) AS total, COUNT(*) AS txns, "
        "       MAX(category) AS category "
        f"FROM transactions WHERE {' AND '.join(where)} "
        "GROUP BY payee ORDER BY total DESC LIMIT %s",
        params + [int(limit)]
    )
    return _clean(rows)


def day_of_week_volume(user_id):
    """Transaction count per weekday (Mon..Sun) for the volume chart.

    WEEKDAY() returns 0=Monday..6=Sunday in MariaDB, which we map to labels in
    the route. This is the data the dead #volumeChart needed.
    """
    rows = _rows(
        "SELECT WEEKDAY(txn_date) AS dow, COUNT(*) AS txns, "
        "       SUM(debit) AS debits "
        "FROM transactions WHERE user_id=%s GROUP BY dow ORDER BY dow",
        (user_id,)
    )
    labels = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun']
    by_dow = {r['dow']: r for r in rows}
    out = []
    for i, label in enumerate(labels):
        r = by_dow.get(i)
        out.append({
            'day': label,
            'txns': int(r['txns']) if r else 0,
            'debits': float(r['debits']) if r and r['debits'] else 0.0,
        })
    return out


def balance_series(user_id, limit=400):
    """Running balance over time for the balance-trend chart.

    One point per transaction date (the last balance seen that day), oldest
    first. Capped so a huge history does not bloat the payload.
    """
    rows = _rows(
        "SELECT t.txn_date, t.balance FROM transactions t "
        "JOIN ( SELECT txn_date, MAX(id) AS max_id FROM transactions "
        "       WHERE user_id=%s GROUP BY txn_date ) last "
        "  ON t.id = last.max_id "
        "ORDER BY t.txn_date",
        (user_id,)
    )
    rows = _clean(rows)
    if len(rows) > limit:
        step = len(rows) // limit + 1
        rows = rows[::step]
    return rows


def overview(user_id):
    """Everything the all-time Analytics page needs in one call."""
    return {
        'monthly': list(reversed(month_totals(user_id))),  # oldest->newest for trend
        'day_of_week': day_of_week_volume(user_id),
        'balance': balance_series(user_id),
        'categories': category_breakdown(user_id)['categories'],
    }


def totals(user_id, month=None, from_date=None, to_date=None):
    """Scalar credit/debit/net for a scope, used by /api/insights."""
    where = ["user_id=%s"]
    params = [user_id]
    if month:
        where.append("month=%s")
        params.append(month)
    if from_date:
        where.append("txn_date>=%s")
        params.append(from_date)
    if to_date:
        where.append("txn_date<=%s")
        params.append(to_date)

    row = _rows(
        "SELECT SUM(credit) AS credits, SUM(debit) AS debits, COUNT(*) AS txns "
        f"FROM transactions WHERE {' AND '.join(where)}",
        params
    )[0]
    credits = float(row['credits'] or 0)
    debits = float(row['debits'] or 0)
    return {
        'credits': round(credits, 2),
        'debits': round(debits, 2),
        'net': round(credits - debits, 2),
        'transactions': int(row['txns'] or 0),
    }
