import os

# LOCALHOST DEV ONLY - must be set before the oauthlib imports below.
# INSECURE_TRANSPORT lets OAuth run over plain http:// because our redirect URI
# is 127.0.0.1. RELAX_TOKEN_SCOPE stops oauthlib raising when Google returns
# more scopes than we asked for. Neither is safe on a public host.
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
import time
from datetime import datetime
import logging

from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from google_auth_oauthlib.flow import Flow

# Import your existing processor
from combined_sbi_processor import CombinedSBIProcessor  # Update this import path

app = Flask(__name__)
# Signs the session cookie that carries the OAuth 'state' (CSRF) value.
# Set FLASK_SECRET_KEY in the environment for anything other than local dev.
app.config['SECRET_KEY'] = os.environ.get('FLASK_SECRET_KEY', 'dev-only-insecure-key-change-this')
app.config['UPLOAD_FOLDER'] = 'uploads'

# ==================== GOOGLE OAUTH CONFIG ====================

CLIENT_SECRETS_FILE = 'client_secret.json'
TOKEN_FILE = 'token.json'

# Read-only Gmail access. Cannot send, modify, or delete mail.
SCOPES = ['https://www.googleapis.com/auth/gmail.readonly']

# Must match the Authorized redirect URI registered in Google Cloud Console.
REDIRECT_URI = 'http://127.0.0.1:5005/auth/google/callback'

# Ensure directories exist
os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)
os.makedirs('static/css', exist_ok=True)
os.makedirs('static/js', exist_ok=True)
os.makedirs('templates', exist_ok=True)

# Initialize processor globally
processor = CombinedSBIProcessor()

# Global processing status
processing_status = {
    'status': 'idle',
    'progress': 0,
    'message': '',
    'results': None,
    'error': None
}

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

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


def save_credentials(creds):
    """Persist credentials to disk.

    token.json is the source of truth rather than the Flask session, so auth
    survives app restarts and the debug reloader's child process.
    """
    with open(TOKEN_FILE, 'w') as f:
        f.write(creds.to_json())


def load_credentials():
    """Load credentials from token.json, refreshing them if expired.

    Returns None when there is no usable token.
    """
    if not os.path.exists(TOKEN_FILE):
        return None

    try:
        creds = Credentials.from_authorized_user_file(TOKEN_FILE, SCOPES)
    except Exception as e:
        logger.error(f"Could not read {TOKEN_FILE}: {e}")
        return None

    if creds and creds.valid:
        return creds

    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
            save_credentials(creds)
            return creds
        except Exception as e:
            logger.error(f"Token refresh failed: {e}")
            return None

    return None


@app.route('/api/auth/status', methods=['GET'])
def auth_status():
    """Report whether OAuth is set up and whether a user is signed in"""
    if not oauth_configured():
        return jsonify({
            'configured': False,
            'authenticated': False,
            'email': None,
            'message': f'{CLIENT_SECRETS_FILE} not found. Complete the Google Cloud setup.'
        })

    creds = load_credentials()
    if not creds:
        return jsonify({'configured': True, 'authenticated': False, 'email': None})

    email_address = session.get('user_email')
    if not email_address:
        # Fall back to asking Gmail who we are, and cache it for next time.
        service = processor.gmail_service_from_credentials(creds)
        email_address = processor.get_authenticated_email(service) if service else None
        if email_address:
            session['user_email'] = email_address

    return jsonify({
        'configured': True,
        'authenticated': True,
        'email': email_address
    })


@app.route('/auth/google/login')
def google_login():
    """Kick off the Google consent flow"""
    if not oauth_configured():
        return render_template('index.html')

    flow = build_flow()
    authorization_url, state = flow.authorization_url(
        access_type='offline',        # needed to receive a refresh_token
        prompt='consent',             # ensures the refresh_token is actually sent
        include_granted_scopes='true'
    )
    session['oauth_state'] = state
    # Keep the PKCE verifier for the callback's token exchange.
    session['oauth_code_verifier'] = flow.code_verifier
    return redirect(authorization_url)


@app.route('/auth/google/callback')
def google_callback():
    """Exchange the authorization code for tokens and persist them"""
    if not oauth_configured():
        return redirect(url_for('index'))

    expected_state = session.get('oauth_state')
    returned_state = request.args.get('state')

    # CSRF check: the state we sent must come back unchanged.
    if not expected_state or expected_state != returned_state:
        logger.error("OAuth state mismatch - possible CSRF, aborting")
        return redirect(url_for('index') + '?auth_error=state_mismatch')

    if request.args.get('error'):
        logger.error(f"OAuth denied: {request.args.get('error')}")
        return redirect(url_for('index') + '?auth_error=access_denied')

    try:
        code_verifier = session.get('oauth_code_verifier')
        if not code_verifier:
            # Session was lost between login and callback; without the PKCE
            # verifier the exchange can only fail, so send the user back.
            logger.error("PKCE code_verifier missing from session, cannot exchange code")
            return redirect(url_for('index') + '?auth_error=verifier_missing')

        flow = build_flow(state=expected_state, code_verifier=code_verifier)
        # Normalize request.url to match the scheme and host of REDIRECT_URI character-for-character
        auth_response = request.url
        if REDIRECT_URI.startswith('https://') and auth_response.startswith('http://'):
            auth_response = auth_response.replace('http://', 'https://', 1)
        elif REDIRECT_URI.startswith('http://') and auth_response.startswith('https://'):
            auth_response = auth_response.replace('https://', 'http://', 1)
            
        if 'localhost' in REDIRECT_URI and '127.0.0.1' in auth_response:
            auth_response = auth_response.replace('127.0.0.1', 'localhost', 1)
        elif '127.0.0.1' in REDIRECT_URI and 'localhost' in auth_response:
            auth_response = auth_response.replace('localhost', '127.0.0.1', 1)
            
        logger.info(f"Exchanging token using normalized auth_response: {auth_response}")
        flow.fetch_token(authorization_response=auth_response)
        creds = flow.credentials
        save_credentials(creds)

        service = processor.gmail_service_from_credentials(creds)
        email_address = processor.get_authenticated_email(service) if service else None
        if email_address:
            session['user_email'] = email_address
            logger.info(f"Signed in as {email_address}")

        session.pop('oauth_state', None)
        session.pop('oauth_code_verifier', None)
        return redirect(url_for('index'))

    except Exception as e:
        import traceback
        tb = traceback.format_exc()
        logger.error(f"OAuth callback error: {e}")
        logger.error(tb)
        try:
            with open('oauth_error.log', 'w', encoding='utf-8') as f:
                f.write("=== OAUTH CALLBACK ERROR ===\n")
                f.write(f"Timestamp: {datetime.now().isoformat()}\n")
                f.write(f"Error: {e}\n")
                f.write(f"REDIRECT_URI: {REDIRECT_URI}\n")
                f.write(f"request.url: {request.url}\n")
                f.write(f"auth_response (normalized): {auth_response if 'auth_response' in locals() else 'N/A'}\n")
                f.write("\n=== TRACEBACK ===\n")
                f.write(tb)
        except Exception as log_err:
            logger.error(f"Failed to write to oauth_error.log: {log_err}")
        return redirect(url_for('index') + '?auth_error=token_exchange_failed')


@app.route('/api/auth/logout', methods=['POST'])
def google_logout():
    """Delete the stored token and clear the session"""
    try:
        if os.path.exists(TOKEN_FILE):
            os.remove(TOKEN_FILE)
        session.pop('user_email', None)
        session.pop('oauth_state', None)
        session.pop('oauth_code_verifier', None)
        return jsonify({'message': 'Signed out successfully'})
    except Exception as e:
        logger.error(f"Logout error: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/')
def index():
    return render_template('index.html')

@app.route('/api/status', methods=['GET'])
def get_status():
    """Get current processing status"""
    return jsonify(processing_status)

@app.route('/api/transactions', methods=['GET'])
def get_transactions():
    """Get REAL transaction data from processed PDFs"""
    try:
        # Check if we have processed data
        if hasattr(processor, 'all_statements_df') and processor.all_statements_df is not None:
            # Convert DataFrame to JSON-compatible format
            df = processor.all_statements_df.copy()
            
            # Handle datetime columns
            for col in df.columns:
                if df[col].dtype == 'datetime64[ns]':
                    df[col] = df[col].dt.strftime('%Y-%m-%d')
            
            # Convert to dictionary records
            transactions = df.to_dict('records')
            
            # Calculate metadata
            total_credits = float(df['Credit'].sum()) if 'Credit' in df.columns else 0
            total_debits = float(df['Debit'].sum()) if 'Debit' in df.columns else 0
            net_flow = total_credits - total_debits
            
            response_data = {
                "metadata": {
                    "total_transactions": len(transactions),
                    "financial_summary": {
                        "total_credits": total_credits,
                        "total_debits": total_debits,
                        "net_flow": net_flow
                    }
                },
                "transactions": transactions
            }
            
            return jsonify(response_data)
        
        else:
            # No real data processed yet, return empty response
            return jsonify({
                "metadata": {
                    "total_transactions": 0,
                    "financial_summary": {
                        "total_credits": 0,
                        "total_debits": 0,
                        "net_flow": 0
                    }
                },
                "transactions": []
            })
    
    except Exception as e:
        logger.error(f"Error in get_transactions: {str(e)}")
        return jsonify({'error': str(e)}), 500

@app.route('/api/insights', methods=['GET'])
def get_insights():
    """Generate insights from REAL data"""
    try:
        if hasattr(processor, 'all_statements_df') and processor.all_statements_df is not None:
            df = processor.all_statements_df
            
            # Generate real insights from your data
            total_debits = float(df['Debit'].sum())
            total_credits = float(df['Credit'].sum())
            
            # Find top spending category
            if 'Category' in df.columns:
                category_spending = df[df['Type'] == 'Debit'].groupby('Category')['Debit'].sum()
                if not category_spending.empty:
                    top_category = category_spending.idxmax()
                    top_amount = category_spending.max()
                else:
                    top_category = "Unknown"
                    top_amount = 0
            else:
                top_category = "Unknown"
                top_amount = 0
            
            insights = {
                "spending_pattern": {
                    "insight": f"Your highest spending category is {top_category} with ₹{top_amount:,.2f} spent. This represents {(top_amount/total_debits*100):.1f}% of your total expenses." if total_debits > 0 else "No spending data available.",
                    "recommendation": f"Consider reviewing your {top_category} expenses to identify potential savings opportunities."
                },
                "budget_recommendation": {
                    "insight": f"Based on your total spending of ₹{total_debits:,.2f}, we recommend monitoring your monthly expenses closely.",
                    "recommendation": "Track your expenses weekly to stay within budget and identify spending patterns."
                },
                "savings_opportunity": {
                    "insight": f"You could potentially save ₹{top_amount*0.15:,.2f} by reducing {top_category} expenses by just 15%." if top_amount > 0 else "Process more data to identify savings opportunities.",
                    "recommendation": f"Set a monthly limit for {top_category} expenses." if top_category != "Unknown" else "Upload more statements for better recommendations."
                },
                "financial_health": {
                    "score": calculate_health_score(total_credits, total_debits),
                    "insight": generate_health_insight(total_credits, total_debits),
                    "recommendation": "Maintain a healthy balance between income and expenses for better financial stability."
                }
            }
            return jsonify(insights)
        else:
            # No data processed yet
            return jsonify({
                "spending_pattern": {
                    "insight": "Please extract bank statements to see your spending patterns.",
                    "recommendation": "Upload PDF files or use Gmail extraction to get started."
                },
                "budget_recommendation": {
                    "insight": "Upload your bank statements to get personalized budget recommendations.",
                    "recommendation": "We'll analyze your spending once you provide transaction data."
                },
                "savings_opportunity": {
                    "insight": "Extract your statements first to identify savings opportunities.",
                    "recommendation": "Complete the extraction process to see potential savings."
                },
                "financial_health": {
                    "score": 0,
                    "insight": "Upload statements to calculate your financial health score.",
                    "recommendation": "We need transaction data to assess your financial health."
                }
            })
    
    except Exception as e:
        logger.error(f"Error in get_insights: {str(e)}")
        return jsonify({'error': str(e)}), 500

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
        return "Upload statements to calculate financial health."
    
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

@app.route('/api/upload', methods=['POST'])
def upload_files():
    """Handle file uploads and process with your processor"""
    try:
        if 'files[]' not in request.files:
            return jsonify({'error': 'No files uploaded'}), 400
        
        files = request.files.getlist('files[]')
        uploaded_files = []
        
        for file in files:
            if file.filename == '':
                continue
            
            if file and file.filename.lower().endswith('.pdf'):
                filename = file.filename
                timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                filename = f"{timestamp}_{filename}"
                filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)
                file.save(filepath)
                uploaded_files.append(filename)
        
        if not uploaded_files:
            return jsonify({'error': 'No valid PDF files uploaded'}), 400
        
        # Start processing with your actual processor
        global processing_status
        processing_status.update({
            'status': 'processing',
            'progress': 0,
            'message': 'Processing uploaded PDF files...'
        })
        
        def process_uploaded_files():
            try:
                # Use your actual processor to process files
                processing_status.update({
                    'progress': 25,
                    'message': 'Reading PDF files...'
                })
                
                # Process all PDFs (modify this to work with your processor)
                combined_df = processor.process_all_pdfs()
                
                processing_status.update({
                    'progress': 75,
                    'message': 'Analyzing transactions...'
                })
                
                if combined_df is not None and not combined_df.empty:
                    # Save results
                    json_filename = processor.save_results(combined_df)
                    
                    processing_status.update({
                        'status': 'completed',
                        'progress': 100,
                        'message': f'Successfully processed {len(combined_df)} transactions!'
                    })
                else:
                    processing_status.update({
                        'status': 'error',
                        'error': 'No transactions found in uploaded files'
                    })
                    
            except Exception as e:
                processing_status.update({
                    'status': 'error',
                    'error': f'Processing error: {str(e)}'
                })
        
        # Start background processing
        thread = threading.Thread(target=process_uploaded_files)
        thread.start()
        
        return jsonify({
            'message': f'Successfully uploaded {len(uploaded_files)} file(s). Processing started.',
            'files': uploaded_files
        })
    
    except Exception as e:
        logger.error(f"Upload error: {str(e)}")
        return jsonify({'error': str(e)}), 500

@app.route('/api/gmail-extract', methods=['POST'])
def gmail_extract():
    """Handle Gmail extraction using your actual processor"""
    try:
        if not request.is_json:
            return jsonify({'error': 'Content-Type must be application/json'}), 400
        
        data = request.get_json()

        # Validate required fields - the Gmail account now comes from OAuth,
        # so only dates and the PDF password are supplied by the form.
        required_fields = ['from_date', 'to_date', 'pdf_password']
        missing_fields = [field for field in required_fields if field not in data or not data[field]]

        if missing_fields:
            return jsonify({
                'error': f'Missing required fields: {", ".join(missing_fields)}'
            }), 400

        # Must be signed in with Google before we can read any mail
        if not oauth_configured():
            return jsonify({
                'error': f'Google OAuth is not set up. Add {CLIENT_SECRETS_FILE} to the project root.'
            }), 503

        creds = load_credentials()
        if not creds:
            return jsonify({
                'error': 'Not signed in to Google. Please sign in and try again.'
            }), 401

        # Start Gmail extraction using your actual processor
        global processing_status
        processing_status.update({
            'status': 'processing',
            'progress': 0,
            'message': 'Connecting to Gmail...',
            'results': None,
            'error': None
        })

        def gmail_extraction_process():
            try:
                # Use your actual Gmail extraction method
                extracted_count = processor.process_gmail_extraction_oauth(
                    creds,
                    data['from_date'],
                    data['to_date'],
                    data['pdf_password']
                )
                
                if extracted_count > 0:
                    processing_status.update({
                        'progress': 50,
                        'message': f'Extracted {extracted_count} PDF(s). Processing transactions...'
                    })
                    
                    # Process the extracted PDFs
                    combined_df = processor.process_all_pdfs()
                    
                    if combined_df is not None and not combined_df.empty:
                        # Save results
                        json_filename = processor.save_results(combined_df)
                        
                        processing_status.update({
                            'status': 'completed',
                            'progress': 100,
                            'message': f'Successfully processed {len(combined_df)} transactions from Gmail!'
                        })
                    else:
                        processing_status.update({
                            'status': 'error',
                            'error': 'No transactions found in extracted PDFs'
                        })
                else:
                    processing_status.update({
                        'status': 'error',
                        'error': 'No PDF files extracted from Gmail'
                    })
                
            except Exception as e:
                processing_status.update({
                    'status': 'error',
                    'error': f'Gmail extraction error: {str(e)}'
                })
        
        # Start background processing
        thread = threading.Thread(target=gmail_extraction_process)
        thread.start()
        
        return jsonify({
            'message': 'Gmail extraction started successfully',
            'status': 'processing'
        })
    
    except Exception as e:
        logger.error(f"Gmail extraction error: {str(e)}")
        return jsonify({'error': str(e)}), 500

# Keep your existing error handlers...
@app.errorhandler(404)
def not_found_error(error):
    if request.path.startswith('/api/'):
        return jsonify({'error': 'API endpoint not found'}), 404
    return render_template('index.html')

@app.errorhandler(500)
def internal_error(error):
    logger.error(f"Internal server error: {str(error)}")
    if request.path.startswith('/api/'):
        return jsonify({'error': 'Internal server error'}), 500
    return render_template('index.html')

if __name__ == '__main__':
    print("FinanceFlow Backend Server")
    print("=" * 50)
    print("Server starting on http://127.0.0.1:5005")
    print("Upload folder:", app.config['UPLOAD_FOLDER'])
    print("Debug mode: ON")
    print("=" * 50)
    
    app.run(debug=True, host='127.0.0.1', port=5005)
