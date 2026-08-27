"""MariaDB/MySQL persistence layer for FinanceFlow.

Everything the app needs to remember lives here: the signed-in Google account,
its OAuth token, the SBI PDF password, every statement we have already seen and
every transaction we have parsed out of them.

Two things this module exists to guarantee:

1. Nothing is parsed twice. `statements` is keyed on both the Gmail message id
   and the PDF's sha256, and `transactions` is keyed on a hash of the row's own
   contents, so re-running an extraction is a no-op instead of duplicating data.
2. The PDF password is never stored in the clear. It is encrypted with Fernet
   using a key held in `.dbkey` (gitignored) and is never returned to the
   browser -- callers get `has_pdf_password` and a masked hint instead.
"""

import os
import json
import hashlib
import logging
from contextlib import contextmanager
from datetime import date, datetime
from decimal import Decimal

import pymysql
from pymysql.cursors import DictCursor
from cryptography.fernet import Fernet, InvalidToken

logger = logging.getLogger(__name__)

# ==================== CONFIG ====================

# Defaults target the XAMPP MariaDB bundle (C:\xampp\mysql), which speaks the
# MySQL wire protocol. Override any of these via the environment.
DB_HOST = os.environ.get('DB_HOST', '127.0.0.1')
DB_PORT = int(os.environ.get('DB_PORT', '3306'))
DB_USER = os.environ.get('DB_USER', 'root')
DB_PASSWORD = os.environ.get('DB_PASSWORD', '')
DB_NAME = os.environ.get('DB_NAME', 'financeflow')

KEY_FILE = os.environ.get('FINANCEFLOW_KEY_FILE', '.dbkey')

STATEMENT_DIR = 'statements'


# ==================== ENCRYPTION AT REST ====================

_fernet = None


def _get_fernet():
    """Load (or create on first run) the Fernet key used for secrets at rest.

    The key lives outside the database on purpose: a database dump alone is not
    enough to recover the PDF password. `.dbkey` is gitignored.
    """
    global _fernet
    if _fernet is not None:
        return _fernet

    if os.path.exists(KEY_FILE):
        with open(KEY_FILE, 'rb') as f:
            key = f.read().strip()
    else:
        key = Fernet.generate_key()
        with open(KEY_FILE, 'wb') as f:
            f.write(key)
        logger.info(f"Generated new encryption key at {KEY_FILE}")

    _fernet = Fernet(key)
    return _fernet


def encrypt_secret(plaintext):
    """Encrypt a string for storage. Returns None for empty input."""
    if not plaintext:
        return None
    return _get_fernet().encrypt(plaintext.encode('utf-8'))


def decrypt_secret(ciphertext):
    """Decrypt a stored secret. Returns None if absent or undecryptable.

    An InvalidToken here almost always means .dbkey was regenerated or replaced
    after the value was written, so the old ciphertext is unrecoverable. We log
    and return None so the caller falls back to prompting the user again.
    """
    if not ciphertext:
        return None
    if isinstance(ciphertext, str):
        ciphertext = ciphertext.encode('utf-8')
    try:
        return _get_fernet().decrypt(ciphertext).decode('utf-8')
    except InvalidToken:
        logger.error("Stored secret could not be decrypted -- was .dbkey replaced?")
        return None


def mask_secret(plaintext):
    """Build a display-safe hint, e.g. '67890150390' -> '******50390'."""
    if not plaintext:
        return None
    if len(plaintext) <= 4:
        return '•' * len(plaintext)
    return '•' * (len(plaintext) - 4) + plaintext[-4:]


# ==================== CONNECTIONS ====================

def _connect(db=None):
    return pymysql.connect(
        host=DB_HOST,
        port=DB_PORT,
        user=DB_USER,
        password=DB_PASSWORD,
        database=db,
        charset='utf8mb4',
        cursorclass=DictCursor,
        autocommit=False,
    )


@contextmanager
def get_conn():
    """Yield a connection to the app schema, committing on clean exit."""
    conn = _connect(DB_NAME)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def db_available():
    """True if the MariaDB server is reachable. Used for a friendly error page."""
    try:
        conn = _connect(None)
        conn.close()
        return True
    except Exception as e:
        logger.error(f"Database unreachable at {DB_HOST}:{DB_PORT} -- {e}")
        return False


# ==================== SCHEMA ====================

SCHEMA = [
    """
    CREATE TABLE IF NOT EXISTS users (
        id                INT AUTO_INCREMENT PRIMARY KEY,
        email             VARCHAR(255) NOT NULL,
        name              VARCHAR(255) NULL,
        statement_name    VARCHAR(255) NULL,
        picture_url       TEXT NULL,
        avatar_mode       ENUM('google','initials','upload') NOT NULL DEFAULT 'google',
        avatar_path       VARCHAR(512) NULL,
        pdf_password_enc  BLOB NULL,
        last_sync_at      DATETIME NULL,
        created_at        DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at        DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                              ON UPDATE CURRENT_TIMESTAMP,
        UNIQUE KEY uq_users_email (email)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS google_tokens (
        user_id     INT NOT NULL PRIMARY KEY,
        token_enc   BLOB NOT NULL,
        updated_at  DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                        ON UPDATE CURRENT_TIMESTAMP,
        CONSTRAINT fk_tokens_user FOREIGN KEY (user_id)
            REFERENCES users(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    # gmail_message_id is NULL for uploaded/backfilled files, so the unique key
    # on it only constrains real Gmail downloads (MySQL allows repeated NULLs
    # in a UNIQUE index). file_sha256 catches the rest.
    """
    CREATE TABLE IF NOT EXISTS statements (
        id                 INT AUTO_INCREMENT PRIMARY KEY,
        user_id            INT NOT NULL,
        gmail_message_id   VARCHAR(128) NULL,
        email_date         DATETIME NULL,
        file_name          VARCHAR(512) NULL,
        file_sha256        CHAR(64) NOT NULL,
        stored_path        VARCHAR(512) NULL,
        transaction_count  INT NOT NULL DEFAULT 0,
        source             ENUM('gmail','upload','backfill') NOT NULL DEFAULT 'gmail',
        created_at         DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE KEY uq_stmt_msg (user_id, gmail_message_id),
        UNIQUE KEY uq_stmt_hash (user_id, file_sha256),
        CONSTRAINT fk_stmt_user FOREIGN KEY (user_id)
            REFERENCES users(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS transactions (
        id            INT AUTO_INCREMENT PRIMARY KEY,
        user_id       INT NOT NULL,
        statement_id  INT NULL,
        txn_date      DATE NOT NULL,
        description   TEXT NOT NULL,
        payee         VARCHAR(255) NULL,
        ref_no        VARCHAR(128) NULL,
        credit        DECIMAL(14,2) NOT NULL DEFAULT 0,
        debit         DECIMAL(14,2) NOT NULL DEFAULT 0,
        balance       DECIMAL(14,2) NULL,
        amount        DECIMAL(14,2) NOT NULL DEFAULT 0,
        txn_type      ENUM('Credit','Debit') NOT NULL,
        category      VARCHAR(64) NOT NULL DEFAULT 'Other',
        month         CHAR(7) NOT NULL,
        year          SMALLINT NOT NULL,
        dedupe_hash   CHAR(64) NOT NULL,
        created_at    DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE KEY uq_txn_dedupe (user_id, dedupe_hash),
        KEY idx_txn_date (user_id, txn_date),
        KEY idx_txn_month (user_id, month),
        KEY idx_txn_category (user_id, category),
        KEY idx_txn_payee (user_id, payee),
        CONSTRAINT fk_txn_user FOREIGN KEY (user_id)
            REFERENCES users(id) ON DELETE CASCADE,
        CONSTRAINT fk_txn_stmt FOREIGN KEY (statement_id)
            REFERENCES statements(id) ON DELETE SET NULL
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS category_rules (
        id          INT AUTO_INCREMENT PRIMARY KEY,
        user_id     INT NOT NULL,
        match_text  VARCHAR(191) NOT NULL,
        category    VARCHAR(64) NOT NULL,
        created_at  DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE KEY uq_rule_match (user_id, match_text),
        CONSTRAINT fk_rule_user FOREIGN KEY (user_id)
            REFERENCES users(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS app_meta (
        meta_key    VARCHAR(64) NOT NULL PRIMARY KEY,
        meta_value  TEXT NULL,
        updated_at  DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                        ON UPDATE CURRENT_TIMESTAMP
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
]


def init_schema():
    """Create the database and tables if they are missing.

    Every statement is IF NOT EXISTS, so this is safe to run on every boot and
    no migration tool is needed.
    """
    conn = _connect(None)
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"CREATE DATABASE IF NOT EXISTS `{DB_NAME}` "
                f"CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
            )
        conn.commit()
    finally:
        conn.close()

    with get_conn() as conn:
        with conn.cursor() as cur:
            for ddl in SCHEMA:
                cur.execute(ddl)

    _ensure_columns()
    os.makedirs(STATEMENT_DIR, exist_ok=True)
    logger.info(f"Schema ready in `{DB_NAME}`")


# Columns added after a table's first release. CREATE TABLE IF NOT EXISTS is a
# no-op on an existing table, so new columns need their own idempotent step.
ADDED_COLUMNS = [
    ('users', 'statement_name', "VARCHAR(255) NULL AFTER name"),
]


def _ensure_columns():
    """Add post-release columns that an already-created table is missing."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            for table, column, spec in ADDED_COLUMNS:
                cur.execute(
                    "SELECT COUNT(*) AS n FROM information_schema.columns "
                    "WHERE table_schema=%s AND table_name=%s AND column_name=%s",
                    (DB_NAME, table, column)
                )
                if cur.fetchone()['n'] == 0:
                    cur.execute(f"ALTER TABLE `{table}` ADD COLUMN `{column}` {spec}")
                    logger.info(f"Added column {table}.{column}")


# ==================== APP META ====================

def get_meta(key, default=None):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT meta_value FROM app_meta WHERE meta_key=%s", (key,))
            row = cur.fetchone()
    return row['meta_value'] if row else default


def set_meta(key, value):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO app_meta (meta_key, meta_value) VALUES (%s, %s) "
                "ON DUPLICATE KEY UPDATE meta_value=VALUES(meta_value)",
                (key, value)
            )


# ==================== USERS ====================

def upsert_user(email, name=None, picture_url=None):
    """Find or create the user row for a Google account, returning its id.

    Name and picture are refreshed on every sign-in, but only when Google
    actually gave us values -- COALESCE keeps the old ones otherwise so a failed
    userinfo call does not wipe a good name.
    """
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO users (email, name, picture_url) VALUES (%s, %s, %s) "
                "ON DUPLICATE KEY UPDATE "
                "  name = COALESCE(VALUES(name), name), "
                "  picture_url = COALESCE(VALUES(picture_url), picture_url)",
                (email, name, picture_url)
            )
            cur.execute("SELECT id FROM users WHERE email=%s", (email,))
            return cur.fetchone()['id']


def set_statement_name(user_id, name):
    """Record the account holder name printed on the statement PDF.

    The bank's own name for the account owner is a better basis for
    self-transfer detection than the Google profile name: it is present in every
    statement, needs no OAuth scope, and is correct even when the statement was
    mailed to an address whose display name differs. Only ever set, never
    cleared, and only when it actually changes.
    """
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE users SET statement_name=%s "
                "WHERE id=%s AND (statement_name IS NULL OR statement_name<>%s)",
                (name, user_id, name)
            )
            return cur.rowcount > 0


def get_user(user_id):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM users WHERE id=%s", (user_id,))
            return cur.fetchone()


def get_user_by_email(email):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM users WHERE email=%s", (email,))
            return cur.fetchone()


def list_users():
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, email, name, picture_url FROM users ORDER BY updated_at DESC"
            )
            return cur.fetchall()


def set_pdf_password(user_id, password):
    """Store (or clear, when password is falsy) the PDF password, encrypted."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE users SET pdf_password_enc=%s WHERE id=%s",
                (encrypt_secret(password), user_id)
            )


def get_pdf_password(user_id):
    """Return the decrypted PDF password. Server-side callers only."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT pdf_password_enc FROM users WHERE id=%s", (user_id,))
            row = cur.fetchone()
    return decrypt_secret(row['pdf_password_enc']) if row else None


def set_avatar(user_id, mode, avatar_path=None):
    with get_conn() as conn:
        with conn.cursor() as cur:
            if mode == 'upload':
                cur.execute(
                    "UPDATE users SET avatar_mode=%s, avatar_path=%s WHERE id=%s",
                    (mode, avatar_path, user_id)
                )
            else:
                cur.execute(
                    "UPDATE users SET avatar_mode=%s WHERE id=%s", (mode, user_id)
                )


def touch_sync(user_id):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE users SET last_sync_at=NOW() WHERE id=%s", (user_id,))


# ==================== OAUTH TOKENS ====================

def save_token(user_id, token_json):
    """Persist the OAuth token for a user, encrypted at rest.

    Storing per user (rather than in a single token.json) is what makes
    "change account" possible: each account keeps its own refresh token.
    """
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO google_tokens (user_id, token_enc) VALUES (%s, %s) "
                "ON DUPLICATE KEY UPDATE token_enc=VALUES(token_enc)",
                (user_id, encrypt_secret(token_json))
            )


def load_token(user_id):
    """Return the stored token as a dict, or None."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT token_enc FROM google_tokens WHERE user_id=%s", (user_id,))
            row = cur.fetchone()
    if not row:
        return None
    raw = decrypt_secret(row['token_enc'])
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        logger.error(f"Stored token for user {user_id} is not valid JSON")
        return None


def delete_token(user_id):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM google_tokens WHERE user_id=%s", (user_id,))


def most_recent_user_with_token():
    """The account to restore on boot when the session cookie is gone."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT u.id FROM users u JOIN google_tokens t ON t.user_id = u.id "
                "ORDER BY t.updated_at DESC LIMIT 1"
            )
            row = cur.fetchone()
    return row['id'] if row else None


# ==================== STATEMENTS ====================

def file_hash(data):
    """sha256 of raw PDF bytes -- our identity for 'have we seen this file'."""
    return hashlib.sha256(data).hexdigest()


def statement_exists(user_id, file_sha256=None, gmail_message_id=None):
    """True if this PDF (by content hash) or Gmail message was already imported.

    Checked before decrypting so a re-download costs nothing.
    """
    clauses, params = [], []
    if file_sha256:
        clauses.append("file_sha256=%s")
        params.append(file_sha256)
    if gmail_message_id:
        clauses.append("gmail_message_id=%s")
        params.append(gmail_message_id)
    if not clauses:
        return False

    sql = f"SELECT id FROM statements WHERE user_id=%s AND ({' OR '.join(clauses)}) LIMIT 1"
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, [user_id] + params)
            return cur.fetchone() is not None


def record_statement(user_id, file_sha256, file_name=None, gmail_message_id=None,
                     email_date=None, stored_path=None, source='gmail'):
    """Insert a statement row, or return the existing id if already present."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT IGNORE INTO statements "
                "(user_id, gmail_message_id, email_date, file_name, file_sha256, "
                " stored_path, source) VALUES (%s,%s,%s,%s,%s,%s,%s)",
                (user_id, gmail_message_id, email_date, file_name, file_sha256,
                 stored_path, source)
            )
            cur.execute(
                "SELECT id FROM statements WHERE user_id=%s AND file_sha256=%s",
                (user_id, file_sha256)
            )
            row = cur.fetchone()
            return row['id'] if row else None


def set_statement_count(statement_id, count):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE statements SET transaction_count=%s WHERE id=%s",
                (count, statement_id)
            )


def list_statements(user_id):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, file_name, email_date, transaction_count, source, created_at "
                "FROM statements WHERE user_id=%s ORDER BY email_date DESC, id DESC",
                (user_id,)
            )
            return cur.fetchall()


def statement_count(user_id):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS c FROM statements WHERE user_id=%s", (user_id,))
            return cur.fetchone()['c']


def latest_statement_date(user_id):
    """Newest transaction date on file -- the watermark for incremental sync.

    Derived from transactions rather than statements.email_date so it reflects
    data we actually parsed, not just mail we downloaded.
    """
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT MAX(txn_date) AS d FROM transactions WHERE user_id=%s", (user_id,)
            )
            row = cur.fetchone()
    return row['d'] if row and row['d'] else None


# ==================== TRANSACTIONS ====================

def _money(value):
    """Coerce parser output (float/str/NaN) into a 2dp Decimal."""
    if value is None or value == '' or value != value:  # NaN != NaN
        return Decimal('0.00')
    return Decimal(str(round(float(value), 2)))


def transaction_hash(txn_date, description, ref_no, credit, debit, balance):
    """Content hash identifying one transaction.

    Includes the running balance, which differs between two otherwise identical
    payments on the same day but is identical across re-downloads of the same
    statement. That is what makes re-imports idempotent.
    """
    parts = [
        str(txn_date),
        (description or '').strip(),
        (ref_no or '').strip(),
        f"{_money(credit):.2f}",
        f"{_money(debit):.2f}",
        f"{_money(balance):.2f}",
    ]
    return hashlib.sha256('|'.join(parts).encode('utf-8')).hexdigest()


def insert_transactions(user_id, rows, statement_id=None):
    """Bulk-insert transactions, skipping any we already have.

    `rows` are dicts with the keys produced by the parser. Returns the number of
    genuinely new rows -- INSERT IGNORE silently drops duplicates, so this is
    also how we report "0 new transactions" on a repeat run.
    """
    if not rows:
        return 0

    payload = []
    for r in rows:
        txn_date = r['txn_date']
        if isinstance(txn_date, (datetime, date)):
            txn_date = txn_date.strftime('%Y-%m-%d')
        txn_date = str(txn_date)[:10]

        credit = _money(r.get('credit'))
        debit = _money(r.get('debit'))
        balance = _money(r.get('balance'))
        txn_type = r.get('txn_type') or ('Credit' if credit > 0 else 'Debit')
        amount = credit if txn_type == 'Credit' else debit
        description = (r.get('description') or '').strip()
        ref_no = (r.get('ref_no') or '').strip() or None

        payload.append((
            user_id,
            statement_id,
            txn_date,
            description,
            (r.get('payee') or None),
            ref_no,
            credit,
            debit,
            balance,
            amount,
            txn_type,
            r.get('category') or 'Other',
            txn_date[:7],
            int(txn_date[:4]),
            transaction_hash(txn_date, description, ref_no, credit, debit, balance),
        ))

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT IGNORE INTO transactions "
                "(user_id, statement_id, txn_date, description, payee, ref_no, "
                " credit, debit, balance, amount, txn_type, category, month, year, "
                " dedupe_hash) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                payload
            )
            return cur.rowcount


def transaction_count(user_id):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS c FROM transactions WHERE user_id=%s", (user_id,))
            return cur.fetchone()['c']


def query_transactions(user_id, month=None, from_date=None, to_date=None,
                       category=None, txn_type=None, search=None, limit=None):
    """Filtered transaction list, newest first. All filters are optional."""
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
    if category:
        where.append("category=%s")
        params.append(category)
    if txn_type:
        where.append("txn_type=%s")
        params.append(txn_type)
    if search:
        where.append("(description LIKE %s OR payee LIKE %s)")
        params.extend([f"%{search}%", f"%{search}%"])

    sql = (
        "SELECT id, txn_date, description, payee, ref_no, credit, debit, balance, "
        "       amount, txn_type, category, month, year "
        f"FROM transactions WHERE {' AND '.join(where)} "
        "ORDER BY txn_date DESC, id DESC"
    )
    if limit:
        sql += " LIMIT %s"
        params.append(int(limit))

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall()


def all_transactions_for_export(user_id):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT txn_date, description, payee, ref_no, credit, debit, balance, "
                "       amount, txn_type, category, month, year "
                "FROM transactions WHERE user_id=%s ORDER BY txn_date, id",
                (user_id,)
            )
            return cur.fetchall()


# ==================== CATEGORY RULES ====================

def list_category_rules(user_id):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, match_text, category FROM category_rules "
                "WHERE user_id=%s ORDER BY match_text",
                (user_id,)
            )
            return cur.fetchall()


def upsert_category_rule(user_id, match_text, category):
    """Save a merchant -> category override and apply it to existing rows.

    Applying retroactively is the point: the user reassigns one transaction in
    the UI and every past and future transaction from that merchant follows.
    Returns how many stored rows were recategorized.
    """
    match_text = (match_text or '').strip().lower()
    if not match_text:
        return 0

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO category_rules (user_id, match_text, category) "
                "VALUES (%s,%s,%s) ON DUPLICATE KEY UPDATE category=VALUES(category)",
                (user_id, match_text, category)
            )
            cur.execute(
                "UPDATE transactions SET category=%s "
                "WHERE user_id=%s AND LOWER(COALESCE(payee, description)) LIKE %s",
                (category, user_id, f"%{match_text}%")
            )
            return cur.rowcount


def delete_category_rule(user_id, rule_id):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM category_rules WHERE user_id=%s AND id=%s",
                (user_id, rule_id)
            )
            return cur.rowcount


def recategorize_all(user_id, classify):
    """Re-run categorization over every stored row.

    `classify(description, payee, txn_type) -> category`. Used after the
    categorizer's built-in rules change, so old data does not keep stale labels.
    """
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, description, payee, txn_type, category "
                "FROM transactions WHERE user_id=%s",
                (user_id,)
            )
            rows = cur.fetchall()

            updates = []
            for r in rows:
                new_cat = classify(r['description'], r['payee'], r['txn_type'])
                if new_cat != r['category']:
                    updates.append((new_cat, r['id']))

            if updates:
                cur.executemany(
                    "UPDATE transactions SET category=%s WHERE id=%s", updates
                )
            return len(updates)


def backfill_payees(user_id, extract):
    """Populate `payee` for rows that predate payee extraction."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, description FROM transactions "
                "WHERE user_id=%s AND (payee IS NULL OR payee='')",
                (user_id,)
            )
            rows = cur.fetchall()
            updates = [(extract(r['description']), r['id']) for r in rows]
            if updates:
                cur.executemany(
                    "UPDATE transactions SET payee=%s WHERE id=%s", updates
                )
            return len(updates)
