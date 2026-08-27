import os

# LOCALHOST DEV ONLY - must be set before the oauthlib imports below.
# INSECURE_TRANSPORT lets OAuth run over plain http:// because our redirect URI
# is 127.0.0.1. RELAX_TOKEN_SCOPE stops oauthlib raising when Google returns
# more scopes than we asked for (Google always adds 'openid'). Neither is safe
# on a public host.
os.environ['OAUTHLIB_INSECURE_TRANSPORT'] = '1'
os.environ['OAUTHLIB_RELAX_TOKEN_SCOPE'] = '1'

import sys

# Windows consoles default to cp1252, which cannot encode the emoji used in the
# processor's progress output. Without this, a harmless print() raises
# UnicodeEncodeError mid-request and turns into a 500. Force UTF-8 and degrade
# unencodable characters instead of raising.
for _stream in (sys.stdout, sys.stderr):
    if _stream is not None and hasattr(_stream, 'reconfigure'):
        _stream.reconfigure(encoding='utf-8', errors='replace')

from flask import Flask, render_template, request, jsonify, session, redirect, url_for
import json
import threading
from datetime import datetime
import logging

import requests
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from google_auth_oauthlib.flow import Flow
from werkzeug.utils import secure_filename

from combined_sbi_processor import CombinedSBIProcessor
import db
import ingest
import analytics
import categorizer

app = Flask(__name__)
# Signs the session cookie that carries the OAuth 'state' (CSRF) value and the
# active user id. Set FLASK_SECRET_KEY in the environment for anything other
# than local dev.
app.config['SECRET_KEY'] = os.environ.get('FLASK_SECRET_KEY', 'dev-only-insecure-key-change-this')
app.config['UPLOAD_FOLDER'] = 'uploads'
app.config['AVATAR_FOLDER'] = os.path.join('static', 'avatars')

# ==================== GOOGLE OAUTH CONFIG ====================

CLIENT_SECRETS_FILE = 'client_secret.json'
TOKEN_FILE = 'token.json'  # legacy single-account file, imported once on boot

# gmail.readonly reads statement mail; the openid/email/profile trio is what
# lets us fetch the account's display name and profile photo from the userinfo
# endpoint (getProfile returns only an email). Adding these invalidates any old
# token.json, so the user signs in once more after this change.
SCOPES = [
    'https://www.googleapis.com/auth/gmail.readonly',
    'openid',
    'https://www.googleapis.com/auth/userinfo.email',
    'https://www.googleapis.com/auth/userinfo.profile',
]

USERINFO_URL = 'https://www.googleapis.com/oauth2/v3/userinfo'

# Must match the Authorized redirect URI registered in Google Cloud Console.
REDIRECT_URI = 'http://127.0.0.1:5005/auth/google/callback'

# Ensure directories exist
os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)
os.makedirs(app.config['AVATAR_FOLDER'], exist_ok=True)
os.makedirs('static/css', exist_ok=True)
os.makedirs('static/js', exist_ok=True)
os.makedirs('templates', exist_ok=True)

processor = CombinedSBIProcessor()

# Background job status, keyed by user id. Was a single shared dict, which would
# have leaked one user's progress into another's screen once accounts exist.
processing_status = {}

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


def status_for(user_id):
    return processing_status.setdefault(user_id, {
        'status': 'idle', 'progress': 0, 'message': '', 'results': None, 'error': None
    })


# ==================== GOOGLE OAUTH HELPERS ====================

def oauth_configured():
    """True once the user has dropped client_secret.json into the project root"""
    return os.path.exists(CLIENT_SECRETS_FILE)


def build_flow(state=None, code_verifier=None):
    """Create an OAuth flow bound to our redirect URI.

    google-auth-oauthlib generates a PKCE code_verifier inside
    authorization_url() and expects the same value back in fetch_token().
    Login and callback are separate requests with separate Flow objects, so the
    verifier has to be handed back in explicitly or Google rejects the exchange
    with "(invalid_grant) Missing code verifier".
    """
    return Flow.from_client_secrets_file(
        CLIENT_SECRETS_FILE,
        scopes=SCOPES,
        state=state,
        redirect_uri=REDIRECT_URI,
        code_verifier=code_verifier
    )


def creds_to_json(creds):
    return creds.to_json()


def save_credentials_for(user_id, creds):
    """Persist a user's OAuth token to the database (encrypted)."""
    db.save_token(user_id, creds_to_json(creds))


def load_credentials_for(user_id):
    """Load a user's credentials from the DB, refreshing if expired."""
    token_data = db.load_token(user_id)
    if not token_data:
        return None
    try:
        creds = Credentials.from_authorized_user_info(token_data, SCOPES)
    except Exception as e:
        logger.error(f"Could not build credentials for user {user_id}: {e}")
        return None

    if creds and creds.valid:
        return creds
    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
            save_credentials_for(user_id, creds)
            return creds
        except Exception as e:
            logger.error(f"Token refresh failed for user {user_id}: {e}")
            return None
    return None


def fetch_userinfo(creds):
    """Get {email, name, picture} from Google's userinfo endpoint.

    Degrades to an empty dict on any failure so a missing 'profile' scope never
    breaks sign-in -- the caller falls back to initials.
    """
    try:
        resp = requests.get(
            USERINFO_URL,
            headers={'Authorization': f'Bearer {creds.token}'},
            timeout=10,
        )
        if resp.status_code == 200:
            return resp.json()
        logger.warning(f"userinfo returned {resp.status_code}")
    except Exception as e:
        logger.warning(f"userinfo fetch failed: {e}")
    return {}


def current_user_id():
    """The signed-in user id, restoring from the DB if the cookie was lost.

    On a fresh session after restart we fall back to the most recently used
    account that still has a stored token, so the current login survives a
    reboot without a re-sign-in.
    """
    uid = session.get('user_id')
    if uid:
        return uid
    uid = db.most_recent_user_with_token()
    if uid:
        session['user_id'] = uid
    return uid


def initials_for(name, email):
    """Two-letter avatar fallback from name, then email."""
    source = (name or '').strip()
    if source:
        parts = source.split()
        if len(parts) >= 2:
            return (parts[0][0] + parts[1][0]).upper()
        return source[:2].upper()
    if email:
        return email[:2].upper()
    return '?'


def import_legacy_token():
    """One-time migration of the old single-file token.json into the DB.

    Lets whoever was signed in before this change stay signed in. The file is
    left on disk (gitignored) but no longer read after import.
    """
    if not os.path.exists(TOKEN_FILE):
        return
    try:
        creds = Credentials.from_authorized_user_file(TOKEN_FILE)
    except Exception as e:
        logger.warning(f"Could not import legacy {TOKEN_FILE}: {e}")
        return
    try:
        if creds.expired and creds.refresh_token:
            creds.refresh(Request())
    except Exception:
        pass

    email = None
    try:
        service = processor.gmail_service_from_credentials(creds)
        email = processor.get_authenticated_email(service) if service else None
    except Exception:
        pass
    if not email:
        logger.warning("Legacy token present but could not resolve its email; skipping import")
        return

    user_id = db.upsert_user(email)
    db.save_token(user_id, creds_to_json(creds))
    logger.info(f"Imported legacy token for {email} as user {user_id}")
    try:
        os.rename(TOKEN_FILE, TOKEN_FILE + '.imported')
    except Exception:
        pass


# ==================== AUTH ROUTES ====================

@app.route('/api/auth/status', methods=['GET'])
def auth_status():
    """Report OAuth configuration, sign-in state, and profile display fields.

    `authenticated` means the Gmail token is usable, which is only needed for
    syncing. Stored statements live in the database and must stay readable when
    the token is stale, so a known account still reports its profile and
    `has_data`; the frontend renders history off that and only gates syncing on
    `authenticated`.
    """
    if not oauth_configured():
        return jsonify({
            'configured': False, 'authenticated': False, 'email': None,
            'has_data': False,
            'message': f'{CLIENT_SECRETS_FILE} not found. Complete the Google Cloud setup.'
        })

    uid = current_user_id()
    user = (db.get_user(uid) or {}) if uid else {}
    if not user:
        return jsonify({'configured': True, 'authenticated': False, 'email': None,
                        'has_data': False})

    creds = load_credentials_for(uid)
    email = user.get('email')
    name = user.get('name')
    return jsonify({
        'configured': True,
        'authenticated': bool(creds),
        # Reconnect is only about Gmail access; the history below stays visible.
        'reconnect_required': not creds,
        'has_data': db.transaction_count(uid) > 0,
        'email': email,
        'name': name,
        'picture_url': user.get('picture_url'),
        'avatar_mode': user.get('avatar_mode') or 'google',
        'avatar_path': ('/' + user['avatar_path'].replace('\\', '/')) if user.get('avatar_path') else None,
        'initials': initials_for(name, email),
        'has_pdf_password': bool(user.get('pdf_password_enc')),
    })


@app.route('/auth/google/login')
def google_login():
    """Kick off the Google consent flow"""
    if not oauth_configured():
        return render_template('index.html')

    flow = build_flow()
    # switch-account sets this so Google shows the picker instead of silently
    # re-authorising the current account.
    prompt = 'select_account consent' if session.pop('force_account_picker', False) else 'consent'
    authorization_url, state = flow.authorization_url(
        access_type='offline',
        prompt=prompt,
        include_granted_scopes='true'
    )
    session['oauth_state'] = state
    session['oauth_code_verifier'] = flow.code_verifier
    return redirect(authorization_url)


@app.route('/auth/google/callback')
def google_callback():
    """Exchange the authorization code for tokens and persist them per user"""
    if not oauth_configured():
        return redirect(url_for('index'))

    expected_state = session.get('oauth_state')
    returned_state = request.args.get('state')
    if not expected_state or expected_state != returned_state:
        logger.error("OAuth state mismatch - possible CSRF, aborting")
        return redirect(url_for('index') + '?auth_error=state_mismatch')

    if request.args.get('error'):
        logger.error(f"OAuth denied: {request.args.get('error')}")
        return redirect(url_for('index') + '?auth_error=access_denied')

    try:
        code_verifier = session.get('oauth_code_verifier')
        if not code_verifier:
            logger.error("PKCE code_verifier missing from session, cannot exchange code")
            return redirect(url_for('index') + '?auth_error=verifier_missing')

        flow = build_flow(state=expected_state, code_verifier=code_verifier)
        auth_response = request.url
        if REDIRECT_URI.startswith('http://') and auth_response.startswith('https://'):
            auth_response = auth_response.replace('https://', 'http://', 1)
        if '127.0.0.1' in REDIRECT_URI and 'localhost' in auth_response:
            auth_response = auth_response.replace('localhost', '127.0.0.1', 1)

        flow.fetch_token(authorization_response=auth_response)
        creds = flow.credentials

        # Prefer userinfo for identity (gives name + picture); fall back to the
        # Gmail profile for the email if userinfo is unavailable.
        info = fetch_userinfo(creds)
        email = info.get('email')
        if not email:
            service = processor.gmail_service_from_credentials(creds)
            email = processor.get_authenticated_email(service) if service else None
        if not email:
            logger.error("Could not determine account email after token exchange")
            return redirect(url_for('index') + '?auth_error=no_email')

        # Whether we knew this account's display name *before* this sign-in.
        # Self-transfer detection needs it (SBI truncates counterparty names to
        # 8 chars, so "BHAVY GU" only resolves against the account holder's
        # name), and a token imported from the old gmail.readonly-only
        # token.json carries no name at all. Learning one now means the rows we
        # already stored were categorized without it.
        prior = db.get_user_by_email(email)
        knew_name = bool((prior or {}).get('name'))

        user_id = db.upsert_user(email, name=info.get('name'), picture_url=info.get('picture'))
        db.save_token(user_id, creds_to_json(creds))
        session['user_id'] = user_id

        # Either identity signal can be new: the Google display name, or the
        # account holder printed on a statement we already hold. Whichever
        # arrives first makes self-transfer detection possible, so rows stored
        # before it need a second pass.
        learned_name = bool(info.get('name')) and not knew_name
        try:
            learned_holder = ingest.learn_statement_name(processor, user_id)
            if learned_name or learned_holder:
                processor.self_names = ingest.self_names_for(user_id)
                changed = ingest.recategorize(user_id)
                logger.info(f"New identity signal for user {user_id}; "
                            f"recategorized {changed} transaction(s)")
        except Exception as e:
            # A failed re-pass must not block the sign-in itself.
            logger.error(f"Recategorize after sign-in failed: {e}")
        session.pop('oauth_state', None)
        session.pop('oauth_code_verifier', None)
        logger.info(f"Signed in as {email} (user {user_id})")
        return redirect(url_for('index'))

    except Exception as e:
        import traceback
        logger.error(f"OAuth callback error: {e}")
        logger.error(traceback.format_exc())
        return redirect(url_for('index') + '?auth_error=token_exchange_failed')


@app.route('/api/auth/logout', methods=['POST'])
def google_logout():
    """Sign out: forget the token for this account and clear the session."""
    try:
        uid = current_user_id()
        if uid:
            db.delete_token(uid)
        session.clear()
        return jsonify({'message': 'Signed out successfully'})
    except Exception as e:
        logger.error(f"Logout error: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/auth/switch-account', methods=['POST'])
def switch_account():
    """Clear the active account and force Google's account picker on next login."""
    session.clear()
    session['force_account_picker'] = True
    return jsonify({'redirect': '/auth/google/login'})


# ==================== PROFILE ROUTES ====================

@app.route('/api/profile', methods=['GET'])
def get_profile():
    """Account details, what we access, and stored data counts."""
    uid = current_user_id()
    if not uid:
        return jsonify({'error': 'Not signed in'}), 401
    user = db.get_user(uid) or {}
    email = user.get('email')
    name = user.get('name')
    return jsonify({
        'email': email,
        'name': name,
        'picture_url': user.get('picture_url'),
        'avatar_mode': user.get('avatar_mode') or 'google',
        'avatar_path': ('/' + user['avatar_path'].replace('\\', '/')) if user.get('avatar_path') else None,
        'initials': initials_for(name, email),
        'has_pdf_password': bool(user.get('pdf_password_enc')),
        'pdf_password_masked': db.mask_secret(db.get_pdf_password(uid)),
        'last_sync_at': user.get('last_sync_at').isoformat() if user.get('last_sync_at') else None,
        'access': [
            'Read-only Gmail access to find SBI statement emails',
            'Your Google name and profile photo (for display only)',
            'Your email address (to identify your account)',
        ],
        'stats': {
            'statements': db.statement_count(uid),
            'transactions': db.transaction_count(uid),
        },
    })


@app.route('/api/profile/pdf-password', methods=['PUT'])
def set_pdf_password():
    """Set, replace, or clear the stored SBI PDF password.

    Write-only: the plaintext is accepted here, encrypted, and never returned.
    GET /api/profile exposes only a masked hint.
    """
    uid = current_user_id()
    if not uid:
        return jsonify({'error': 'Not signed in'}), 401
    data = request.get_json(silent=True) or {}
    password = (data.get('password') or '').strip()
    db.set_pdf_password(uid, password if password else None)
    return jsonify({
        'has_pdf_password': bool(password),
        'masked': db.mask_secret(password) if password else None,
    })


@app.route('/api/profile/avatar', methods=['POST'])
def set_avatar():
    """Choose avatar source: google photo, generated initials, or an upload."""
    uid = current_user_id()
    if not uid:
        return jsonify({'error': 'Not signed in'}), 401

    mode = request.form.get('mode') or (request.get_json(silent=True) or {}).get('mode')
    if mode not in ('google', 'initials', 'upload'):
        return jsonify({'error': 'mode must be google, initials, or upload'}), 400

    if mode == 'upload':
        file = request.files.get('avatar')
        if not file or file.filename == '':
            return jsonify({'error': 'No image uploaded'}), 400
        ext = os.path.splitext(file.filename)[1].lower()
        if ext not in ('.png', '.jpg', '.jpeg', '.gif', '.webp'):
            return jsonify({'error': 'Unsupported image type'}), 400
        fname = secure_filename(f"user{uid}_{datetime.now().strftime('%Y%m%d%H%M%S')}{ext}")
        rel_path = os.path.join(app.config['AVATAR_FOLDER'], fname)
        file.save(rel_path)
        db.set_avatar(uid, 'upload', rel_path)
        return jsonify({'avatar_mode': 'upload', 'avatar_path': '/' + rel_path.replace('\\', '/')})

    db.set_avatar(uid, mode)
    return jsonify({'avatar_mode': mode})


# ==================== SYNC ROUTES ====================

def run_sync(user_id, creds, from_date, to_date, pdf_password):
    """Background worker: pull + ingest statements, updating status."""
    st = status_for(user_id)
    st.update({'status': 'processing', 'progress': 5, 'message': 'Starting sync...',
               'results': None, 'error': None})

    def progress(pct, message):
        st.update({'progress': pct, 'message': message})

    try:
        processor.self_names = ingest.self_names_for(user_id)
        result = ingest.sync_gmail(processor, user_id, creds, from_date, to_date,
                                   pdf_password, progress=progress)
        st.update({
            'status': 'completed', 'progress': 100,
            'message': (f"Synced {result['statements_ingested']} statement(s), "
                        f"{result['new_transactions']} new transaction(s)."),
            'results': result,
        })
    except Exception as e:
        logger.error(f"Sync failed for user {user_id}: {e}")
        st.update({'status': 'error', 'error': str(e)})


def _start_sync(full):
    uid = current_user_id()
    if not uid:
        return jsonify({'error': 'Not signed in'}), 401
    creds = load_credentials_for(uid)
    if not creds:
        return jsonify({'error': 'Not signed in to Google'}), 401

    pdf_password = db.get_pdf_password(uid)
    if not pdf_password:
        # No stored password yet: the UI prompts for it and PUTs it, then retries.
        return jsonify({'need_password': True,
                        'message': 'PDF password required for the first sync.'}), 200

    st = status_for(uid)
    if st.get('status') == 'processing':
        return jsonify({'message': 'A sync is already running', 'status': 'processing'})

    from_date, to_date = ingest.sync_window(uid, full=full)
    thread = threading.Thread(
        target=run_sync, args=(uid, creds, from_date, to_date, pdf_password)
    )
    thread.start()
    return jsonify({
        'message': 'Sync started',
        'status': 'processing',
        'from_date': from_date.strftime('%Y-%m-%d'),
        'to_date': to_date.strftime('%Y-%m-%d'),
        'full': full,
    })


@app.route('/api/sync/auto', methods=['POST'])
def sync_auto():
    """Incremental sync from the newest stored transaction to today."""
    return _start_sync(full=False)


@app.route('/api/sync/full', methods=['POST'])
def sync_full():
    """Full resync: rescan all history, still deduped."""
    return _start_sync(full=True)


@app.route('/api/status', methods=['GET'])
def get_status():
    uid = current_user_id()
    return jsonify(status_for(uid) if uid else
                   {'status': 'idle', 'progress': 0, 'message': '', 'error': None})


# ==================== DATA ROUTES ====================

def _serialize_txns(rows):
    """Shape DB rows into the JSON the frontend already expects (+ new fields)."""
    out = []
    for r in rows:
        out.append({
            'Date': r['txn_date'].strftime('%Y-%m-%d') if r.get('txn_date') else None,
            'Description': r.get('description'),
            'Payee': r.get('payee'),
            'RefNo': r.get('ref_no'),
            'Credit': float(r.get('credit') or 0),
            'Debit': float(r.get('debit') or 0),
            'Balance': float(r.get('balance') or 0),
            'Type': r.get('txn_type'),
            'Amount': float(r.get('amount') or 0),
            'Category': r.get('category'),
            'Month': r.get('month'),
            'Year': r.get('year'),
        })
    return out


@app.route('/api/transactions', methods=['GET'])
def get_transactions():
    """Transactions from the database, with optional server-side filters."""
    uid = current_user_id()
    if not uid:
        return jsonify({'metadata': {'total_transactions': 0,
                        'financial_summary': {'total_credits': 0, 'total_debits': 0, 'net_flow': 0}},
                        'transactions': []})
    try:
        rows = db.query_transactions(
            uid,
            month=request.args.get('month'),
            from_date=request.args.get('from'),
            to_date=request.args.get('to'),
            category=request.args.get('category'),
            txn_type=request.args.get('type'),
            search=request.args.get('search'),
            limit=request.args.get('limit'),
        )
        txns = _serialize_txns(rows)
        total_credits = sum(t['Credit'] for t in txns)
        total_debits = sum(t['Debit'] for t in txns)
        return jsonify({
            'metadata': {
                'total_transactions': len(txns),
                'financial_summary': {
                    'total_credits': round(total_credits, 2),
                    'total_debits': round(total_debits, 2),
                    'net_flow': round(total_credits - total_debits, 2),
                },
            },
            'transactions': txns,
        })
    except Exception as e:
        logger.error(f"Error in get_transactions: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/categories', methods=['GET'])
def get_categories():
    """Category names for filter dropdowns: built-ins plus any actually present."""
    uid = current_user_id()
    present = []
    if uid:
        with db.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT DISTINCT category FROM transactions WHERE user_id=%s ORDER BY category",
                    (uid,)
                )
                present = [r['category'] for r in cur.fetchall()]
    ordered = present + [c for c in categorizer.category_list() if c not in present]
    return jsonify({'categories': ordered})


@app.route('/api/categories/rule', methods=['POST'])
def add_category_rule():
    """Reassign a merchant to a category and apply it to existing rows."""
    uid = current_user_id()
    if not uid:
        return jsonify({'error': 'Not signed in'}), 401
    data = request.get_json(silent=True) or {}
    match_text = (data.get('match_text') or data.get('payee') or '').strip()
    category = (data.get('category') or '').strip()
    if not match_text or not category:
        return jsonify({'error': 'match_text and category are required'}), 400
    updated = db.upsert_category_rule(uid, match_text, category)
    return jsonify({'message': f'Recategorized {updated} transaction(s)', 'updated': updated})


@app.route('/api/categories/rules', methods=['GET'])
def list_category_rules():
    """The user's own merchant overrides, so the UI can show and undo them."""
    uid = current_user_id()
    if not uid:
        return jsonify({'rules': []})
    return jsonify({'rules': db.list_category_rules(uid)})


@app.route('/api/categories/rule/<int:rule_id>', methods=['DELETE'])
def remove_category_rule(rule_id):
    """Drop an override and re-derive the affected rows from the built-in rules."""
    uid = current_user_id()
    if not uid:
        return jsonify({'error': 'Not signed in'}), 401
    if not db.delete_category_rule(uid, rule_id):
        return jsonify({'error': 'Rule not found'}), 404
    # Without a re-pass the rows would keep the category the deleted rule set.
    restored = ingest.recategorize(uid)
    return jsonify({'message': f'Rule removed, {restored} transaction(s) re-derived',
                    'updated': restored})


# ==================== ANALYTICS ROUTES ====================

@app.route('/api/analytics/months', methods=['GET'])
def analytics_months():
    uid = current_user_id()
    if not uid:
        return jsonify({'months': []})
    return jsonify({'months': analytics.month_totals(uid)})


@app.route('/api/analytics/month/<month>', methods=['GET'])
def analytics_month(month):
    uid = current_user_id()
    if not uid:
        return jsonify({'error': 'Not signed in'}), 401
    return jsonify({
        'summary': analytics.month_summary(uid, month),
        'categories': analytics.category_breakdown(uid, month=month),
        'daily': analytics.daily_totals(uid, month=month),
        'top_merchants': analytics.top_merchants(uid, month=month),
    })


@app.route('/api/analytics/daily', methods=['GET'])
def analytics_daily():
    uid = current_user_id()
    if not uid:
        return jsonify({'error': 'Not signed in'}), 401
    from_date = request.args.get('from')
    to_date = request.args.get('to')
    return jsonify({
        'daily': analytics.daily_totals(uid, from_date=from_date, to_date=to_date),
        'categories': analytics.category_breakdown(uid, from_date=from_date, to_date=to_date),
        'summary': analytics.totals(uid, from_date=from_date, to_date=to_date),
    })


@app.route('/api/analytics/categories', methods=['GET'])
def analytics_categories():
    uid = current_user_id()
    if not uid:
        return jsonify({'error': 'Not signed in'}), 401
    return jsonify(analytics.category_breakdown(
        uid,
        month=request.args.get('month'),
        from_date=request.args.get('from'),
        to_date=request.args.get('to'),
        txn_type=request.args.get('type', 'Debit'),
    ))


@app.route('/api/analytics/overview', methods=['GET'])
def analytics_overview():
    uid = current_user_id()
    if not uid:
        return jsonify({'monthly': [], 'day_of_week': [], 'balance': [], 'categories': []})
    return jsonify(analytics.overview(uid))


@app.route('/api/export', methods=['GET'])
def export_analysis():
    """Download the full analysis as one JSON file.

    Everything the dashboard shows, in a portable form: per-month totals, the
    category split, and every stored transaction. Serves as a plain-file backup
    that does not need this app to read.
    """
    uid = current_user_id()
    if not uid:
        return jsonify({'error': 'Not signed in'}), 401

    user = db.get_user(uid) or {}
    rows = db.all_transactions_for_export(uid)
    for r in rows:
        # DECIMAL comes back as Decimal and dates as date objects; neither is
        # JSON-serializable, and floats read better in an exported file.
        for key in ('credit', 'debit', 'balance', 'amount'):
            r[key] = analytics.floatify(r.get(key))
        if r.get('txn_date') is not None:
            r['txn_date'] = str(r['txn_date'])

    payload = {
        'generated_at': datetime.now().isoformat(timespec='seconds'),
        'account': {'email': user.get('email'), 'name': user.get('name')},
        'totals': analytics.totals(uid),
        'months': analytics.month_totals(uid),
        'categories': analytics.category_breakdown(uid),
        'category_rules': db.list_category_rules(uid),
        'transactions': rows,
    }

    stamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    body = json.dumps(payload, indent=2, ensure_ascii=False)
    return app.response_class(
        body,
        mimetype='application/json',
        headers={'Content-Disposition':
                 f'attachment; filename=financeflow_analysis_{stamp}.json'},
    )


@app.route('/api/insights', methods=['GET'])
def get_insights():
    """Financial insights, scoped to a month when one is given."""
    uid = current_user_id()
    if not uid:
        return jsonify(_empty_insights())
    try:
        month = request.args.get('month')
        t = analytics.totals(uid, month=month)
        total_credits, total_debits = t['credits'], t['debits']
        if t['transactions'] == 0:
            return jsonify(_empty_insights())

        cat = analytics.category_breakdown(uid, month=month)
        # Skip transfer buckets for the "top spending" insight -- moving money
        # is not spending.
        spend_cats = [c for c in cat['categories']
                      if c['category'] not in (categorizer.TRANSFER, categorizer.SELF_TRANSFER)]
        top = spend_cats[0] if spend_cats else (cat['categories'][0] if cat['categories'] else None)
        top_category = top['category'] if top else 'Unknown'
        top_amount = top['total'] if top else 0

        return jsonify({
            'spending_pattern': {
                'insight': (f"Your highest spending category is {top_category} with "
                            f"₹{top_amount:,.2f} spent, {(top_amount/total_debits*100):.1f}% of expenses."
                            if total_debits > 0 else "No spending data available."),
                'recommendation': f"Review your {top_category} expenses for savings opportunities.",
            },
            'budget_recommendation': {
                'insight': (f"Total spending of ₹{total_debits:,.2f}"
                            + (f" this month." if month else " on record.")),
                'recommendation': "Track expenses weekly to stay within budget.",
            },
            'savings_opportunity': {
                'insight': (f"You could save ₹{top_amount*0.15:,.2f} by cutting {top_category} by 15%."
                            if top_amount > 0 else "Process more data to find savings."),
                'recommendation': f"Set a monthly limit for {top_category}." if top_category != 'Unknown'
                                  else "Sync more statements for better recommendations.",
            },
            'financial_health': {
                'score': calculate_health_score(total_credits, total_debits),
                'insight': generate_health_insight(total_credits, total_debits),
                'recommendation': "Keep a healthy balance between income and expenses.",
            },
        })
    except Exception as e:
        logger.error(f"Error in get_insights: {e}")
        return jsonify({'error': str(e)}), 500


def _empty_insights():
    return {
        'spending_pattern': {'insight': 'Sign in and sync statements to see spending patterns.',
                             'recommendation': 'Use Gmail sync or upload PDFs to get started.'},
        'budget_recommendation': {'insight': 'Sync your statements for budget recommendations.',
                                  'recommendation': "We'll analyze your spending once data is available."},
        'savings_opportunity': {'insight': 'Sync first to identify savings opportunities.',
                                'recommendation': 'Complete a sync to see potential savings.'},
        'financial_health': {'score': 0, 'insight': 'Sync statements to calculate your health score.',
                             'recommendation': 'We need transaction data to assess financial health.'},
    }


def calculate_health_score(total_credits, total_debits):
    """Calculate financial health score from real data"""
    if total_credits == 0:
        return 0
    savings_rate = (total_credits - total_debits) / total_credits
    base_score = max(0, min(100, (savings_rate + 0.5) * 100))
    if savings_rate < 0:
        base_score = max(0, base_score - 30)
    return int(base_score)


def generate_health_insight(total_credits, total_debits):
    """Generate health insight from real data"""
    if total_credits == 0:
        return "Sync statements to calculate financial health."
    savings_rate = (total_credits - total_debits) / total_credits
    if savings_rate > 0.3:
        return "Excellent! You're saving more than 30% of your income."
    elif savings_rate > 0.2:
        return "Great job! You're saving 20-30% of your income."
    elif savings_rate > 0.1:
        return "Good savings rate of 10-20%. Consider increasing it gradually."
    elif savings_rate > 0:
        return "You're saving money, but consider increasing your savings rate."
    else:
        return "⚠️ You're spending more than you earn. Review your expenses immediately."


# ==================== UPLOAD / LEGACY EXTRACT ====================

@app.route('/api/upload', methods=['POST'])
def upload_files():
    """Accept uploaded PDFs and ingest them by explicit path.

    The old handler globbed the project root for `SBI_Statement*.pdf`, so files
    saved to uploads/ with a timestamp prefix were never parsed. We now ingest
    each saved file directly.
    """
    uid = current_user_id()
    if not uid:
        return jsonify({'error': 'Not signed in'}), 401
    try:
        if 'files[]' not in request.files:
            return jsonify({'error': 'No files uploaded'}), 400

        saved_paths = []
        for file in request.files.getlist('files[]'):
            if file.filename and file.filename.lower().endswith('.pdf'):
                timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
                fname = secure_filename(f"{timestamp}_{file.filename}")
                path = os.path.join(app.config['UPLOAD_FOLDER'], fname)
                file.save(path)
                saved_paths.append(path)

        if not saved_paths:
            return jsonify({'error': 'No valid PDF files uploaded'}), 400

        st = status_for(uid)
        st.update({'status': 'processing', 'progress': 10,
                   'message': 'Processing uploaded PDF files...', 'error': None})

        def worker():
            try:
                processor.self_names = ingest.self_names_for(uid)
                total_new = 0
                for i, path in enumerate(saved_paths, 1):
                    st.update({'progress': 10 + int(80 * i / len(saved_paths)),
                               'message': f'Parsing file {i} of {len(saved_paths)}...'})
                    new_rows, _ = ingest.ingest_upload(processor, uid, path)
                    total_new += new_rows
                st.update({'status': 'completed', 'progress': 100,
                           'message': f'Processed {len(saved_paths)} file(s), {total_new} new transaction(s).'})
            except Exception as e:
                st.update({'status': 'error', 'error': f'Processing error: {e}'})

        threading.Thread(target=worker).start()
        return jsonify({'message': f'Uploaded {len(saved_paths)} file(s). Processing started.',
                        'files': [os.path.basename(p) for p in saved_paths]})
    except Exception as e:
        logger.error(f"Upload error: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/gmail-extract', methods=['POST'])
def gmail_extract():
    """Manual date-range extraction (kept for the Gmail Extract page).

    Uses the stored PDF password when the form omits it, so a returning user is
    not asked again.
    """
    uid = current_user_id()
    if not uid:
        return jsonify({'error': 'Not signed in to Google. Please sign in and try again.'}), 401
    try:
        data = request.get_json(silent=True) or {}
        from_date = data.get('from_date')
        to_date = data.get('to_date')
        if not from_date or not to_date:
            return jsonify({'error': 'Missing required fields: from_date, to_date'}), 400

        creds = load_credentials_for(uid)
        if not creds:
            return jsonify({'error': 'Not signed in to Google. Please sign in and try again.'}), 401

        pdf_password = (data.get('pdf_password') or '').strip() or db.get_pdf_password(uid)
        if not pdf_password:
            return jsonify({'need_password': True, 'error': 'PDF password required.'}), 200

        # Persist a freshly supplied password so it is not asked again.
        if data.get('pdf_password'):
            db.set_pdf_password(uid, pdf_password)

        st = status_for(uid)
        st.update({'status': 'processing', 'progress': 5, 'message': 'Connecting to Gmail...',
                   'results': None, 'error': None})

        def worker():
            run_sync(uid, creds, from_date, to_date, pdf_password)

        threading.Thread(target=worker).start()
        return jsonify({'message': 'Gmail extraction started successfully', 'status': 'processing'})
    except Exception as e:
        logger.error(f"Gmail extraction error: {e}")
        return jsonify({'error': str(e)}), 500


# ==================== PAGE + ERRORS ====================

@app.route('/')
def index():
    return render_template('index.html')


@app.errorhandler(404)
def not_found_error(error):
    if request.path.startswith('/api/'):
        return jsonify({'error': 'API endpoint not found'}), 404
    return render_template('index.html')


@app.errorhandler(500)
def internal_error(error):
    logger.error(f"Internal server error: {error}")
    if request.path.startswith('/api/'):
        return jsonify({'error': 'Internal server error'}), 500
    return render_template('index.html')


def bootstrap():
    """Startup tasks: ensure schema, import legacy token, backfill local PDFs."""
    if not db.db_available():
        logger.error("MariaDB is not reachable. Start XAMPP MySQL (or mysqld.exe) "
                     "at 127.0.0.1:3306 before running the app.")
        return
    db.init_schema()
    import_legacy_token()
    uid = db.most_recent_user_with_token()
    if uid:
        try:
            processor.self_names = ingest.self_names_for(uid)
            ingest.backfill_local(processor, uid)
            # A pre-existing account may have been categorized before the holder
            # name could be read off a statement; learning it now means the rows
            # already stored need a second pass.
            if ingest.learn_statement_name(processor, uid):
                processor.self_names = ingest.self_names_for(uid)
                changed = ingest.recategorize(uid)
                logger.info(f"Recategorized {changed} transaction(s) for user {uid}")
        except Exception as e:
            logger.error(f"Local backfill failed: {e}")


if __name__ == '__main__':
    print("FinanceFlow Backend Server")
    print("=" * 50)
    bootstrap()
    print("Server starting on http://127.0.0.1:5005")
    print("=" * 50)
    app.run(debug=True, host='127.0.0.1', port=5005)
