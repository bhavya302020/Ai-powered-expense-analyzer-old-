Expense Analyzer
Overview

Smart Expense Analyzer is an AI-powered personal finance project that automatically collects payment history from e-statements stored in your email, extracts transaction data from password-protected PDF statements, and converts it into meaningful financial insights.

The system analyzes spending patterns, categorizes transactions, generates charts and monthly trends, and provides AI-based saving suggestions according to user-defined financial goals. It also supports custom categories for local or unknown merchants to improve accuracy in expense tracking.

Features
Automatic e-statement detection from email
Support for password-protected PDF bank/card statements
Everything is persisted in MariaDB — statements, transactions, the PDF password and the Google session
survive restarts, so nothing has to be re-entered
Saved history stays readable even when the Google token has expired; only fetching new statements
needs a live sign-in
Automatic incremental sync after sign-in, plus a manual full resync
Content-hash deduplication, so re-downloading the same statement never duplicates rows
Transaction extraction and processing
Payee-aware expense categorization with user-editable rules
Self-transfers are told apart from third-party payments using the account holder name printed on the
statement itself
Latest-month-first dashboard with real month-over-month deltas
Month-wise and date-wise analysis
Transactions viewable as a list or grouped by category
Visual analytics and spending charts
Personalized saving recommendations
JSON export for complete analysis data
Minimal manual expense tracking



How It Works
The system searches emails for e-statements using predefined keywords.
Matching PDF statements are downloaded securely; anything already imported is skipped before download.
The stored PDF password decrypts them — you enter it once, not per run.
Transaction data is extracted, cleaned and deduplicated by content hash.
Transactions are categorized from the payee, with your own rules taking priority.
The account holder name on the statement is read once and used to separate your own account-to-account
transfers from money actually sent to other people.
Spending trends and analytics are generated from the database, so they load without re-extracting.
Final analysis is exported as a structured JSON file.
Example Use Cases
Personal finance management
Monthly budget tracking
Spending habit analysis
Goal-based savings planning
Automated expense categorization



Tech Stack
Python / Flask
MariaDB (XAMPP) via PyMySQL — persists statements, transactions, category rules and encrypted secrets
PDF Parsing Libraries (PyPDF2, pdfplumber)
Google OAuth 2.0 + Gmail API
Keyword and rule-based expense categorization
Chart.js visualizations
JSON-based Reporting System
Privacy & Security

User privacy and data security are important parts of this project.

Safety Measures
The application only searches emails using predefined e-statement related keywords written in the code.
No unrelated emails are accessed or processed.
Gmail access is read-only — the app cannot send, modify, or delete mail.
The SBI PDF password and the Google OAuth token are stored encrypted at rest (Fernet) in the local
MariaDB database. The encryption key lives in a gitignored `.dbkey` file, never in the database and
never sent to the browser; the API only ever returns a masked form of the password.
All analysis is processed locally unless explicitly configured otherwise.
Exported analysis is stored in JSON format for transparency and portability.
No financial data is shared with third parties.

Threat model: this is a single-user localhost app. Anyone with read access to **both** `.dbkey` and
the MariaDB data directory can recover the stored password, and XAMPP's `root` account has no password
by default, so any local process can read the database. That is acceptable for local development. Do
not deploy this as-is on a shared or public host.

Setup

Requires Python 3.10+ and the MariaDB server bundled with XAMPP.

1. Start MariaDB. Either open the XAMPP Control Panel and press **Start** next to MySQL, or run the
   server directly:

```bash
"C:\xampp\mysql\bin\mysqld.exe" --defaults-file="C:\xampp\mysql\bin\my.ini" --standalone
```

2. Install dependencies:

```bash
pip install -r requirements.txt
```

3. Copy `.env.example` to `.env` and adjust if your database credentials differ from the XAMPP
   defaults (`127.0.0.1:3306`, user `root`, empty password, schema `financeflow`). The schema and all
   tables are created automatically on first run.

4. Add `client_secret.json` (Google OAuth client, Web application type) to the project root with
   `http://127.0.0.1:5005/auth/google/callback` as an authorized redirect URI. The consent screen needs
   the `gmail.readonly`, `userinfo.email`, `userinfo.profile` and `openid` scopes.

5. Run the app:

```bash
python app.py
```

Then open http://127.0.0.1:5005, sign in with Google, and save your statement PDF password once from
the profile menu. New statements sync automatically on each sign-in from the newest statement you
already have; the sidebar's **Full resync** button rescans all history. Everything is deduplicated, so
re-importing the same statement never creates duplicate rows.

Output

The system generates:

Spending summaries
Category-wise expense reports
Monthly spending trends
AI-generated saving suggestions
Visual charts and analytics
Complete analysis in JSON format
Sample Categories
Food & Dining
Groceries
Shopping
Transport
Education
Cash Withdrawal
Utilities
Healthcare
Entertainment
Investment
Rent & Housing
Government & Taxes
Income
Self Transfer
Transfer / P2P
Other

Any merchant can be reassigned from the Transactions page. The rule is saved, applied retroactively to
matching transactions you already have, and used for future statements.
Future Improvements
Real-time bank integrations
Multi-bank support
Advanced AI financial forecasting
Mobile application support
Smart budgeting assistant
Cloud sync and encrypted backups
