"""Transaction categorization for SBI statement rows.

The old `CombinedSBIProcessor.categorize_transaction` matched keywords against
the whole description. SBI descriptions look like:

    UPI/DR/540080932299/MAYURI F/YESB/q102947660/Paid
    UPI/CR/029982947420/SANJAY K/SBIN/9828138244/Payme

Two things went wrong with whole-string matching:

* the `Transfer` bucket contained the keyword `upi`, which is present in ~98% of
  descriptions, so Transfer swallowed 60% of all spending;
* the `Income` bucket contained `credit` and `payme`, and the trailing note
  field literally says `Payme` (truncated "Payment") on outgoing payments, so
  debits were being labelled as income.

This module fixes both by matching only against the *merchant* part of the
description -- the payee name plus the VPA handle with payment-rail noise
stripped -- and by refusing to assign an income category to a Debit row.
Anything with no merchant signal falls through to `Transfer / P2P` (for rows on
a transfer rail) or `Other`.
"""

import re

OTHER = 'Other'
TRANSFER = 'Transfer / P2P'
SELF_TRANSFER = 'Self Transfer'

# UPI/{DR|CR}/{ref}/{payee}/{bank}/{vpa}/{note}
# `search`, not `match`: some rows are prefixed with a location, e.g.
# "GURUGRAM UPI/DR/514035106192/SHIV SHA/YESB/paytmqr63n/Paid".
UPI_RE = re.compile(
    r'UPI/(?:DR|CR)/(?P<ref>[A-Za-z0-9]+)/(?P<payee>[^/]*)/(?P<bank>[^/]*)/(?P<vpa>[^/]*)',
    re.IGNORECASE
)

# Rails a transaction can travel on. Presence of one of these is not a category
# -- it only tells us the row is a transfer when nothing else identifies it.
RAIL_RE = re.compile(r'\b(?:UPI|NEFT|IMPS|RTGS|INB|OTHPG|OTHPOS|TPT)\b', re.IGNORECASE)

# PSP / handle noise that carries no merchant identity. Stripped from the VPA
# before matching so `paytm.d128` (a Paytm QR handle on a college payment) stops
# being read as a food delivery signal, while `meesho@ybl` still yields "meesho".
VPA_NOISE_RE = re.compile(
    r'(?:'
    r'@\w+'                       # @ybl, @okaxis, @paytm
    r'|paytmqr\w*|paytm\.\w*'     # paytmqr63n, paytm.d128
    r'|\bq\d{4,}\b'               # q102947660  (Paytm QR ids)
    r'|\b\d{6,}\b'                # phone numbers, reference numbers
    r'|\b(?:ybl|okaxis|oksbi|okhdfcbank|okicici|ibl|axl|apl|upi|barodampay|axisb|hdfcbank|yesb|sbin|idib|utib|icic|pytm)\b'
    r')',
    re.IGNORECASE
)

# Prefixes and reference numbers glued to the merchant name on non-UPI rows,
# e.g. "OTHPOS514013339720Agarwal Provision And Jaipur".
NON_UPI_NOISE_RE = re.compile(
    r'^(?:OTHPG|OTHPOS|INB|TO\s+TRANSFER|BY\s+TRANSFER|TPT)\b|\d{8,}',
    re.IGNORECASE
)

# Categories that only make sense for money coming in. Never applied to a Debit.
CREDIT_ONLY = {'Income'}

# First match wins, so specific buckets come before generic ones.
# Keywords must be at least 3 characters (see _contains for why).
CATEGORIES = {
    'Food & Dining': [
        'swiggy', 'zomato', 'restaurant', 'cafe', 'coffee', 'dining', 'dominos',
        'pizza', 'kfc', 'mcdonald', 'burger', 'bakery', 'biryani', 'dhaba',
        'canteen', 'mess', 'sweets', 'juice', 'eatery', 'kitchen', 'chai',
        'tiffin', 'hotel', 'foods', 'food',
    ],
    'Groceries': [
        'bigbasket', 'blinkit', 'zepto', 'instamart', 'dmart', 'grocery',
        'provision', 'kirana', 'supermarket', 'super market', 'vegetable',
        'fruits', 'dairy', 'milk', 'general store',
    ],
    'Shopping': [
        'amazon', 'flipkart', 'meesho', 'myntra', 'ajio', 'nykaa', 'snapdeal',
        'shopping', 'boutique', 'apparel', 'footwear', 'garment', 'tailor',
        'stationery', 'electronics', 'mall', 'ekart', 'magicpin', 'reliance',
        'croma', 'decathlon',
    ],
    'Transport': [
        'uber', 'ola', 'rapido', 'irctc', 'railway', 'metro', 'petrol',
        'fuel', 'petroleum', 'indian oil', 'bharat petro', 'makemytrip',
        'make my trip', 'goibibo', 'redbus', 'ixigo', 'yatra', 'toll',
        'parking', 'travel', 'tours', 'cab', 'taxi',
    ],
    'Education': [
        'vit', 'school', 'college', 'university', 'institute', 'academy',
        'tuition', 'coaching', 'hostel', 'library', 'trust', 'club',
        'campus', 'edu', 'exam', 'fees', 'iit', 'nit ', 'iiit', 'physicswallah',
        'unacademy', 'byjus', 'vedantu',
    ],
    'Cash Withdrawal': [
        'atm', 'withdrawal', 'cash wdl', 'cwdr', 'nfs ',
    ],
    'Utilities': [
        'electricity', 'discom', 'broadband', 'internet', 'recharge', 'jio',
        'airtel', 'vodafone', 'bsnl', 'water bill', 'gas agency', 'lpg',
        'postpaid', 'prepaid', 'bill pay', 'bill desk', 'billdesk',
    ],
    'Healthcare': [
        'hospital', 'medical', 'pharmacy', 'pharma', 'doctor', 'clinic',
        'medicine', 'medplus', 'apollo', 'diagnostic', 'pathology', 'health',
        'dental', 'optical',
    ],
    'Entertainment': [
        'netflix', 'spotify', 'hotstar', 'prime video', 'youtube', 'movie',
        'cinema', 'pvr', 'inox', 'bookmyshow', 'theatre', 'gaming', 'steam',
        'playstation', 'subscription',
    ],
    'Investment': [
        'mutual fund', 'zerodha', 'groww', 'upstox', 'angel one', 'insurance',
        'policy', 'premium', 'investment', 'equity', 'nps ', 'ppf ',
        'recurring deposit', 'fixed deposit',
    ],
    'Rent & Housing': [
        'rent', 'landlord', 'maintenance', 'society', 'flat', 'pg ',
    ],
    'Government & Taxes': [
        'egras', 'challan', 'income tax', 'gst', 'municipal', 'nagar nigam',
        'passport', 'rto ', 'traffic',
    ],
    'Income': [
        'salary', 'stipend', 'interest', 'dividend', 'bonus', 'cashback',
        'refund', 'reimburse', 'decentro', 'scholarship', 'payout',
    ],
}


def _contains(blob, keyword):
    """Keyword test with a length guard against false positives.

    Keywords of 4+ characters match anywhere, so 'meesho' still hits
    'meesho@ybl'. Three-character keywords must start a word, which lets 'vit'
    match 'vitbhopa' without also matching 'invite'. Anything shorter is too
    ambiguous to use and is ignored.
    """
    if len(keyword) >= 4:
        return keyword in blob
    if len(keyword) == 3:
        return re.search(r'\b' + re.escape(keyword), blob) is not None
    return False


def extract_payee(description):
    """Pull the merchant/counterparty name out of an SBI description.

    Returns a short display string ('MAYURI F', 'Agarwal Provision And Jaipur')
    used both for grouping in the UI and for matching user category rules.
    """
    if not description:
        return None

    m = UPI_RE.search(description)
    if m:
        payee = (m.group('payee') or '').strip()
        if payee:
            return payee[:255]
        # Some rows carry no payee name; fall back to the cleaned handle.
        vpa = VPA_NOISE_RE.sub(' ', m.group('vpa') or '').strip()
        return (vpa[:255] or None)

    cleaned = NON_UPI_NOISE_RE.sub(' ', description)
    cleaned = re.sub(r'\s+', ' ', cleaned).strip(' -')
    return (cleaned[:255] or None)


def merchant_blob(description):
    """Lowercased text to run keywords against: merchant identity only.

    Deliberately excludes the rail prefix (`UPI/DR/`), the reference number, the
    bank code, and the trailing note field -- the note is where 'Paid'/'Payme'
    live, and matching it is what previously tagged debits as income.
    """
    if not description:
        return ''

    m = UPI_RE.search(description)
    if m:
        payee = (m.group('payee') or '').strip()
        vpa = VPA_NOISE_RE.sub(' ', m.group('vpa') or '')
        blob = f"{payee} {vpa}"
    else:
        blob = NON_UPI_NOISE_RE.sub(' ', description)

    return re.sub(r'\s+', ' ', blob).strip().lower()


def is_transfer_rail(description):
    return bool(description) and RAIL_RE.search(description) is not None


def categorize(description, payee=None, txn_type=None, rules=None, self_names=None):
    """Best category for one transaction.

    `rules` is an iterable of {'match_text', 'category'} user overrides, which
    win over the built-in keywords. `txn_type` gates income-only categories.
    `self_names` is a set of lowercased name fragments belonging to the account
    holder; a transfer to/from one of them is labelled Self Transfer rather than
    P2P, so it does not distort "who I actually pay" views.
    """
    blob = merchant_blob(description)
    # The user's own text sits in payee, so include it for rule matching even
    # when the description parse came up empty.
    rule_target = f"{blob} {(payee or '').lower()}".strip()

    if rules:
        for rule in rules:
            match_text = (rule.get('match_text') or '').strip().lower()
            if match_text and match_text in rule_target:
                return rule['category']

    is_debit = (txn_type == 'Debit')

    if blob:
        for category, keywords in CATEGORIES.items():
            if is_debit and category in CREDIT_ONLY:
                continue
            if any(_contains(blob, kw) for kw in keywords):
                return category

    # No merchant signal. Distinguish moving money to yourself from paying a
    # person, then fall back to a generic transfer / unknown.
    if self_names and rule_target:
        if any(name in rule_target for name in self_names if len(name) >= 3):
            return SELF_TRANSFER

    return TRANSFER if is_transfer_rail(description) else OTHER


def self_name_fragments(full_name, email=None, statement_name=None):
    """Build the name fragments used to spot self-transfers.

    SBI truncates the counterparty name to 8 characters ('BHAVY GU' for
    'Bhavy Gupta'), so we compare on prefixes rather than whole names. The email
    local part is included because UPI handles are often derived from it.

    statement_name is the account holder printed on the statement itself. It is
    the most reliable of the three: it needs no OAuth scope and is right even
    when the statement was mailed to an account with a different display name.
    """
    fragments = set()
    for source in (full_name, statement_name):
        for token in re.split(r'[^A-Za-z]+', source or ''):
            if len(token) >= 3:
                fragments.add(token.lower())
    if email:
        local = email.split('@')[0]
        for token in re.split(r'[^A-Za-z]+', local):
            if len(token) >= 4:
                fragments.add(token.lower())
    return fragments


def category_list():
    """All category names the app can produce, for populating filter dropdowns."""
    return list(CATEGORIES.keys()) + [SELF_TRANSFER, TRANSFER, OTHER]
