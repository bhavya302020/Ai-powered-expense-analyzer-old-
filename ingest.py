"""PDF -> database ingestion.

Sits between `CombinedSBIProcessor` (which turns a PDF into a DataFrame) and
`db` (which stores rows idempotently). Everything that writes transactions goes
through `ingest_pdf`, so dedupe and categorization can never be bypassed by one
code path but not another.
"""

import os
import glob
import logging
from datetime import date, datetime, timedelta

import db
import categorizer

logger = logging.getLogger(__name__)

# How far back the very first sync looks when there is no stored data yet.
FIRST_SYNC_MONTHS = 12

BACKFILL_DONE_KEY = 'local_backfill_done'


def statement_dir(user_id):
    path = os.path.join(db.STATEMENT_DIR, str(user_id))
    os.makedirs(path, exist_ok=True)
    return path


def _rules_for(user_id):
    return db.list_category_rules(user_id)


def self_names_for(user_id):
    user = db.get_user(user_id)
    if not user:
        return set()
    return categorizer.self_name_fragments(
        user.get('name'),
        email=user.get('email'),
        statement_name=user.get('statement_name'),
    )


def ingest_pdf(processor, user_id, pdf_path, file_sha256=None, gmail_message_id=None,
               email_date=None, file_name=None, source='gmail'):
    """Parse one PDF and store its transactions. Returns (new_rows, total_parsed).

    Safe to call twice on the same file: the statement row and every transaction
    row are keyed on content hashes, so a repeat call inserts nothing.
    """
    if file_sha256 is None:
        with open(pdf_path, 'rb') as f:
            file_sha256 = db.file_hash(f.read())

    statement_id = db.record_statement(
        user_id=user_id,
        file_sha256=file_sha256,
        file_name=file_name or os.path.basename(pdf_path),
        gmail_message_id=gmail_message_id,
        email_date=email_date,
        stored_path=pdf_path,
        source=source,
    )

    df = processor.process_single_pdf(pdf_path)
    if df is None or df.empty:
        logger.warning(f"No transactions parsed from {pdf_path}")
        return 0, 0

    # Learn the account holder from the statement before categorizing, so the
    # very first import can already tell self-transfers apart. Only the Google
    # profile could supply this before, and a token carrying no profile scope
    # left it unknown. Skip the extra page read once we know it.
    if not (db.get_user(user_id) or {}).get('statement_name'):
        holder = processor.extract_account_holder(pdf_path)
        if holder and db.set_statement_name(user_id, holder):
            logger.info(f"Learned account holder '{holder}' for user {user_id}")

    rules = _rules_for(user_id)
    self_names = self_names_for(user_id)

    rows = []
    for record in df.to_dict('records'):
        description = record.get('Description') or ''
        payee = record.get('Payee') or categorizer.extract_payee(description)
        txn_type = record.get('Type')
        rows.append({
            'txn_date': record.get('Date'),
            'description': description,
            'payee': payee,
            'ref_no': record.get('RefNo'),
            'credit': record.get('Credit'),
            'debit': record.get('Debit'),
            'balance': record.get('Balance'),
            'txn_type': txn_type,
            'category': categorizer.categorize(
                description, payee=payee, txn_type=txn_type,
                rules=rules, self_names=self_names
            ),
        })

    new_rows = db.insert_transactions(user_id, rows, statement_id=statement_id)
    db.set_statement_count(statement_id, len(rows))
    logger.info(f"{os.path.basename(pdf_path)}: {len(rows)} parsed, {new_rows} new")
    return new_rows, len(rows)


def sync_gmail(processor, user_id, creds, from_date, to_date, pdf_password,
               progress=None):
    """Download, decrypt and ingest statements for a date range.

    Statements already in the database are skipped before decryption, so a
    re-run over an overlapping range costs one Gmail listing and nothing else.
    Returns a summary dict.
    """
    def report(pct, message):
        if progress:
            progress(pct, message)

    out_dir = statement_dir(user_id)
    details = []

    def skip_if_seen(file_sha256, message_id):
        return db.statement_exists(user_id, file_sha256=file_sha256,
                                   gmail_message_id=message_id)

    report(15, 'Searching Gmail for statement emails...')
    downloaded = processor.process_gmail_extraction_oauth(
        creds,
        from_date.strftime('%Y-%m-%d') if hasattr(from_date, 'strftime') else str(from_date),
        to_date.strftime('%Y-%m-%d') if hasattr(to_date, 'strftime') else str(to_date),
        pdf_password,
        output_dir=out_dir,
        skip_if_seen=skip_if_seen,
        details=details,
    )

    total_new = 0
    total_parsed = 0
    for i, info in enumerate(details, 1):
        report(
            40 + int(50 * i / max(len(details), 1)),
            f'Parsing statement {i} of {len(details)}...'
        )
        new_rows, parsed = ingest_pdf(
            processor, user_id, info['path'],
            file_sha256=info['file_sha256'],
            gmail_message_id=info['gmail_message_id'],
            email_date=info['email_date'],
            file_name=info['file_name'],
            source='gmail',
        )
        total_new += new_rows
        total_parsed += parsed

    db.touch_sync(user_id)

    return {
        'statements_downloaded': downloaded,
        'statements_ingested': len(details),
        'transactions_parsed': total_parsed,
        'new_transactions': total_new,
    }


def sync_window(user_id, full=False):
    """Date range for the next sync.

    Incremental runs start a few days before the newest transaction we hold: SBI
    statement mails arrive in batches and a strict watermark would miss any
    transaction that landed in an email we had not received yet. Dedupe makes the
    overlap free.
    """
    today = date.today()

    if full:
        return today - timedelta(days=365 * 3), today

    latest = db.latest_statement_date(user_id)
    if not latest:
        return today - timedelta(days=FIRST_SYNC_MONTHS * 31), today

    if isinstance(latest, datetime):
        latest = latest.date()
    return latest - timedelta(days=7), today


def ingest_upload(processor, user_id, pdf_path):
    """Ingest an already-decrypted PDF the user uploaded by hand.

    /api/upload previously saved to uploads/ and then called process_all_pdfs(),
    which globs only `SBI_Statement*.pdf` in the project root -- so uploaded
    files (named `{timestamp}_{original}`) were never actually parsed. Ingesting
    by explicit path fixes that.
    """
    return ingest_pdf(
        processor, user_id, pdf_path,
        file_name=os.path.basename(pdf_path),
        source='upload',
    )


def local_statement_paths(user_id):
    """Statement PDFs on disk that could belong to this user."""
    return sorted(
        set(glob.glob('SBI_Statement*.pdf'))
        | set(glob.glob(os.path.join('uploads', '*.pdf')))
        | set(glob.glob(os.path.join(db.STATEMENT_DIR, str(user_id), '*.pdf')))
    )


def learn_statement_name(processor, user_id):
    """Read the account holder off a stored statement, if we don't know it yet.

    Heals accounts whose transactions were categorized before the holder name
    was available -- notably a session restored from a token carrying no profile
    scope, where the Google display name is NULL and self-transfers therefore
    all fell through to the generic transfer bucket. Returns True if a name was
    newly recorded.
    """
    user = db.get_user(user_id)
    if not user or user.get('statement_name'):
        return False

    for path in local_statement_paths(user_id):
        holder = processor.extract_account_holder(path)
        if holder:
            if db.set_statement_name(user_id, holder):
                logger.info(f"Learned account holder '{holder}' for user {user_id} "
                            f"from {os.path.basename(path)}")
                return True
            return False
    return False


def backfill_local(processor, user_id, force=False):
    """One-time import of statements already sitting on disk.

    The project root holds statements from before the database existed (plus the
    _v1.._v11 re-download copies). Importing them through the same dedupe path
    preserves the history while collapsing the duplicates.
    """
    if not force and db.get_meta(f'{BACKFILL_DONE_KEY}:{user_id}'):
        return {'skipped': True, 'new_transactions': 0, 'files': 0}

    candidates = local_statement_paths(user_id)

    total_new = 0
    files_done = 0
    for path in candidates:
        try:
            with open(path, 'rb') as f:
                file_sha256 = db.file_hash(f.read())
            if db.statement_exists(user_id, file_sha256=file_sha256):
                continue
            new_rows, _ = ingest_pdf(
                processor, user_id, path,
                file_sha256=file_sha256,
                file_name=os.path.basename(path),
                source='backfill',
            )
            total_new += new_rows
            files_done += 1
        except Exception as e:
            logger.error(f"Backfill failed for {path}: {e}")

    db.set_meta(f'{BACKFILL_DONE_KEY}:{user_id}', datetime.now().isoformat())
    logger.info(f"Backfill: {files_done} file(s), {total_new} new transactions")
    return {'skipped': False, 'new_transactions': total_new, 'files': files_done}


def recategorize(user_id):
    """Re-apply categorization rules to every stored transaction."""
    rules = _rules_for(user_id)
    self_names = self_names_for(user_id)

    db.backfill_payees(user_id, categorizer.extract_payee)

    def classify(description, payee, txn_type):
        return categorizer.categorize(
            description,
            payee=payee or categorizer.extract_payee(description),
            txn_type=txn_type,
            rules=rules,
            self_names=self_names,
        )

    return db.recategorize_all(user_id, classify)
