# Combined SBI Statement Processor - JSON Output Version

# Requirements: pip install -r requirements.txt

import imaplib
import email
from email.header import decode_header
from email.utils import parsedate_to_datetime
import getpass
import base64
import os
import sys
from PyPDF2 import PdfReader, PdfWriter
import io
from datetime import datetime, timedelta
import re
import pdfplumber
import pandas as pd
from collections import defaultdict
import matplotlib.pyplot as plt
import seaborn as sns
import glob
import json
import hashlib
from googleapiclient.discovery import build

import categorizer

# This module's progress output contains emoji. On Windows stdout defaults to
# cp1252 and print() raises UnicodeEncodeError, so force UTF-8 here too for
# when the module is run directly rather than through app.py.
for _stream in (sys.stdout, sys.stderr):
    if _stream is not None and hasattr(_stream, 'reconfigure'):
        _stream.reconfigure(encoding='utf-8', errors='replace')

class CombinedSBIProcessor:
    def __init__(self):
        self.df = None
        self.all_statements_df = None
        # Name fragments of the account holder, used to tell "moved money to my
        # own account" apart from "paid a person". Populated by the web app from
        # the signed-in Google profile; empty for the CLI path.
        self.self_names = set()
        # Kept for the legacy CLI summary output. Live categorization now goes
        # through the `categorizer` module -- see categorize_transaction().
        self.categories = categorizer.CATEGORIES

    # ==================== HELPER METHODS ====================
    
    def safe_password_input(self, prompt="Enter password: "):
        """Safe password input that works in VS Code and other environments"""
        try:
            # Check if we're in VS Code terminal
            if 'TERM_PROGRAM' in os.environ and os.environ['TERM_PROGRAM'] == 'vscode':
                print("🔐 VS Code detected - Using visible input for password")
                print("⚠️ WARNING: Password will be visible on screen!")
                print("💡 TIP: Clear terminal after entering password for security")
                return input(prompt)
            else:
                # Try getpass first
                return getpass.getpass(prompt)
        except Exception as e:
            print(f"⚠️ getpass failed ({e}), falling back to visible input")
            print("⚠️ WARNING: Password will be visible on screen!")
            return input(prompt)

    def safe_input(self, prompt=""):
        """Safe input that handles different terminal environments"""
        try:
            return input(prompt)
        except KeyboardInterrupt:
            print("\n⚠️ Operation cancelled by user")
            return None
        except Exception as e:
            print(f"❌ Input error: {e}")
            return None

    # ==================== GMAIL EXTRACTION METHODS ====================

    def get_gmail_credentials(self):
        """Get Gmail credentials directly from user"""
        print("🔐 Gmail Login")
        print("=" * 40)
        email_address = self.safe_input("📧 Enter your Gmail address: ")
        if not email_address:
            return None, None
        email_address = email_address.strip()
        
        print("\n🔑 Password Options:")
        print("1. Regular Gmail password (if 2FA is disabled)")
        print("2. App Password (if 2FA is enabled)")
        print("\nNote: If you have 2-Factor Authentication enabled, you'll need an App Password")
        
        password = self.safe_password_input("Enter your Gmail password: ")
        if not password:
            return None, None
        password = password.strip()
        
        return email_address, password

    def connect_to_mailbox(self):
        """Connect to Gmail using IMAP"""
        IMAP_SERVER = 'imap.gmail.com'
        EMAIL, PASSWORD = self.get_gmail_credentials()
        
        if not EMAIL or not PASSWORD:
            print("❌ No credentials provided")
            return None
            
        try:
            print("\n⌛ Connecting to IMAP server...")
            mail = imaplib.IMAP4_SSL(IMAP_SERVER)
            print("🔐 Attempting login...")
            mail.login(EMAIL, PASSWORD)
            print("✅ Login successful!")
            return mail
        except imaplib.IMAP4.error as e:
            print(f"❌ Login failed: {e}")
            print("\nTroubleshooting tips:")
            print("1. If you have 2-Factor Authentication enabled, use an App Password")
            print("2. If you don't have 2FA, you may need to enable 'Less secure app access'")
            print("3. Make sure IMAP is enabled in Gmail settings")
            print("4. Check your email address and password")
            return None

    def gmail_service_from_credentials(self, creds):
        """Build a Gmail API client from OAuth credentials (for web UI)"""
        try:
            print("\n⌛ Building Gmail API client...")
            service = build('gmail', 'v1', credentials=creds, cache_discovery=False)
            print("✅ Gmail API client ready!")
            return service
        except Exception as e:
            print(f"❌ Failed to build Gmail service: {e}")
            return None

    def get_authenticated_email(self, service):
        """Get the signed-in user's email address via the Gmail profile endpoint.

        Uses users().getProfile() so we don't need an extra userinfo.email scope.
        """
        try:
            profile = service.users().getProfile(userId='me').execute()
            return profile.get('emailAddress')
        except Exception as e:
            print(f"⚠️ Could not read Gmail profile: {e}")
            return None

    def get_date_range(self):
        """Get date range from user for filtering emails"""
        print("\n📅 Date Range Selection")
        print("=" * 40)
        print("Enter the date range for emails you want to process")
        print("Format: DD/MM/YYYY or DD-MM-YYYY")
        print("Examples: 01/01/2024, 15-06-2024")

        while True:
            try:
                from_date_str = self.safe_input("\n📅 From date (DD/MM/YYYY): ")
                if not from_date_str:
                    return None, None
                from_date_str = from_date_str.strip()
                
                to_date_str = self.safe_input("📅 To date (DD/MM/YYYY): ")
                if not to_date_str:
                    return None, None
                to_date_str = to_date_str.strip()

                # Parse dates with multiple formats
                for date_format in ['%d/%m/%Y', '%d-%m-%Y', '%d.%m.%Y']:
                    try:
                        from_date = datetime.strptime(from_date_str, date_format).date()
                        to_date = datetime.strptime(to_date_str, date_format).date()
                        break
                    except ValueError:
                        continue
                else:
                    raise ValueError("Invalid date format")

                if from_date > to_date:
                    print("❌ From date cannot be later than To date. Please try again.")
                    continue

                print(f"✅ Date range: {from_date.strftime('%d/%m/%Y')} to {to_date.strftime('%d/%m/%Y')}")
                return from_date, to_date

            except ValueError:
                print("❌ Invalid date format. Please use DD/MM/YYYY format (e.g., 15/06/2024)")
            except KeyboardInterrupt:
                print("\n⚠️ Operation cancelled by user")
                return None, None

    def get_date_range_with_params(self, from_date_str, to_date_str):
        """Get date range with provided parameters (for web UI)"""
        try:
            # Parse dates with multiple formats including ISO format
            for date_format in ['%d/%m/%Y', '%d-%m-%Y', '%d.%m.%Y', '%Y-%m-%d', '%d/%m/%y', '%d-%m-%y']:
                try:
                    from_date = datetime.strptime(from_date_str, date_format).date()
                    to_date = datetime.strptime(to_date_str, date_format).date()
                    break
                except ValueError:
                    continue
            else:
                raise ValueError(f"Invalid date format. Could not parse {from_date_str} or {to_date_str}")

            if from_date > to_date:
                raise ValueError("From date cannot be later than To date")

            print(f"✅ Date range: {from_date.strftime('%d/%m/%Y')} to {to_date.strftime('%d/%m/%Y')}")
            return from_date, to_date

        except ValueError as e:
            print(f"❌ Date parsing error: {e}")
            return None, None

    def find_target_emails(self, mail, from_date, to_date):
        """Find all target emails within the specified date range"""
        try:
            print(f"\n🔍 Searching for emails from {from_date.strftime('%d/%m/%Y')} to {to_date.strftime('%d/%m/%Y')}...")
            
            # Search for standard SBI statement emails (direct or forwarded)
            print("🔍 Trying to search for official SBI statement emails...")
            status, messages = mail.search(None, '(SUBJECT "E-account statement for your SBI account(s).")')
            
            # Fallback 1: Look for any "SBI statement" subject if none found
            if status != 'OK' or not messages[0].split():
                print("⚠️ No exact matches found. Trying broader search for 'SBI statement'...")
                status, messages = mail.search(None, '(SUBJECT "SBI statement")')
                
            # Fallback 2: Look for any "SBI account statement" subject if still none found
            if status != 'OK' or not messages[0].split():
                print("⚠️ Still no matches. Trying search for 'SBI account statement'...")
                status, messages = mail.search(None, '(SUBJECT "SBI account statement")')

            if status != 'OK':
                print("No matching emails found")
                return []

            email_ids = messages[0].split()
            if not email_ids:
                print("No matching emails found")
                return []

            print(f"📧 Found {len(email_ids)} total matching email(s)")
            print("📅 Filtering by date range...")

            filtered_emails = []
            for email_id in email_ids:
                try:
                    _, msg_data = mail.fetch(email_id, '(RFC822)')
                    msg = email.message_from_bytes(msg_data[0][1])

                    # Extract email date
                    if 'Date' in msg:
                        email_date = parsedate_to_datetime(msg['Date'])
                        email_date_only = email_date.date()

                        # Check if email is within date range
                        if from_date <= email_date_only <= to_date:
                            filtered_emails.append((msg, email_date, email_id.decode()))
                            print(f"  ✅ {email_date.strftime('%d/%m/%Y %H:%M')} - Email included")
                        else:
                            print(f"  ⏭️ {email_date.strftime('%d/%m/%Y %H:%M')} - Outside date range")
                    else:
                        print(f"  ⚠️ Email {email_id.decode()} - No date found, skipping")

                except Exception as e:
                    print(f"  ❌ Error processing email {email_id.decode()}: {e}")
                    continue

            # Sort by date (oldest first)
            filtered_emails.sort(key=lambda x: x[1])
            print(f"\n📊 Found {len(filtered_emails)} email(s) in the specified date range")
            return filtered_emails

        except Exception as e:
            print(f"❌ Error searching emails: {e}")
            return []

    def find_target_emails_gmail_api(self, service, from_date, to_date):
        """Find all target emails in the date range using the Gmail API.

        Returns the same (msg, email_date, email_id) tuple shape as
        find_target_emails() so all downstream processing is identical.
        """
        try:
            print(f"\n🔍 Searching for emails from {from_date.strftime('%d/%m/%Y')} to {to_date.strftime('%d/%m/%Y')}...")

            # Gmail treats before: as exclusive, so push it out one day to
            # include the whole of to_date.
            after_str = from_date.strftime('%Y/%m/%d')
            before_str = (to_date + timedelta(days=1)).strftime('%Y/%m/%d')
            date_filter = f'after:{after_str} before:{before_str}'

            # Same three-tier subject fallback as the IMAP path
            search_attempts = [
                ('official SBI statement emails',
                 'subject:"E-account statement for your SBI account(s)."'),
                ("broader search for 'SBI statement'",
                 'subject:"SBI statement"'),
                ("search for 'SBI account statement'",
                 'subject:"SBI account statement"'),
            ]

            message_ids = []
            for label, subject_query in search_attempts:
                print(f"🔍 Trying {label}...")
                query = f'{subject_query} {date_filter}'
                message_ids = self._list_message_ids(service, query)
                if message_ids:
                    break
                print("⚠️ No matches found.")

            if not message_ids:
                print("No matching emails found")
                return []

            print(f"📧 Found {len(message_ids)} total matching email(s)")
            print("📅 Filtering by date range...")

            filtered_emails = []
            for message_id in message_ids:
                try:
                    raw_msg = service.users().messages().get(
                        userId='me', id=message_id, format='raw'
                    ).execute()

                    # Gmail returns the full RFC822 message, base64url encoded -
                    # decoding gives us exactly what IMAP FETCH RFC822 returned.
                    msg = email.message_from_bytes(
                        base64.urlsafe_b64decode(raw_msg['raw'].encode('ASCII'))
                    )

                    # Extract email date
                    if 'Date' in msg:
                        email_date = parsedate_to_datetime(msg['Date'])
                        email_date_only = email_date.date()

                        # Check if email is within date range
                        if from_date <= email_date_only <= to_date:
                            filtered_emails.append((msg, email_date, message_id))
                            print(f"  ✅ {email_date.strftime('%d/%m/%Y %H:%M')} - Email included")
                        else:
                            print(f"  ⏭️ {email_date.strftime('%d/%m/%Y %H:%M')} - Outside date range")
                    else:
                        print(f"  ⚠️ Email {message_id} - No date found, skipping")

                except Exception as e:
                    print(f"  ❌ Error processing email {message_id}: {e}")
                    continue

            # Sort by date (oldest first)
            filtered_emails.sort(key=lambda x: x[1])
            print(f"\n📊 Found {len(filtered_emails)} email(s) in the specified date range")
            return filtered_emails

        except Exception as e:
            print(f"❌ Error searching emails: {e}")
            return []

    def _list_message_ids(self, service, query):
        """Run a Gmail search query and return every matching message id"""
        message_ids = []
        page_token = None

        while True:
            response = service.users().messages().list(
                userId='me', q=query, maxResults=500, pageToken=page_token
            ).execute()

            message_ids.extend(m['id'] for m in response.get('messages', []))

            page_token = response.get('nextPageToken')
            if not page_token:
                break

        return message_ids

    def extract_pdf_attachment(self, msg):
        """Extract PDF attachment from email message - COMPREHENSIVE ENHANCED VERSION"""
        try:
            print(f"  🔍 Starting comprehensive PDF extraction from email...")
            
            def decode_filename(filename):
                """Decode filename if it's encoded"""
                if filename:
                    try:
                        decoded_parts = decode_header(filename)
                        decoded_filename = ''
                        for part, encoding in decoded_parts:
                            if isinstance(part, bytes):
                                if encoding:
                                    decoded_filename += part.decode(encoding)
                                else:
                                    decoded_filename += part.decode('utf-8', errors='ignore')
                            else:
                                decoded_filename += part
                        return decoded_filename
                    except:
                        return filename
                return filename

            def is_pdf_content(payload):
                """Check if payload contains PDF data"""
                if not payload or len(payload) < 10:
                    return False
                
                # Check PDF signature
                if payload.startswith(b'%PDF'):
                    return True
                    
                # Check for common PDF patterns in first 200 bytes
                header = payload[:200].lower()
                if b'%pdf' in header:
                    return True
                    
                # Sometimes PDFs have different headers, check for PDF object patterns
                if b'obj' in header and b'endobj' in payload[-200:]:
                    return True
                    
                return False

            def extract_from_part(part, level=0, path="root"):
                """Recursively extract PDF from email parts with detailed analysis"""
                indent = "    " * level
                content_type = part.get_content_type()
                filename = part.get_filename()
                decoded_filename = decode_filename(filename) if filename else None
                content_disposition = part.get('Content-Disposition', '')
                
                # Enhanced debug information
                print(f"{indent}🔬 Part Analysis [Level {level}] ({path}):")
                print(f"{indent}   Content-Type: {content_type}")
                print(f"{indent}   Filename: {decoded_filename}")
                print(f"{indent}   Content-Disposition: {content_disposition}")
                print(f"{indent}   Is multipart: {part.is_multipart()}")
                
                # Check if this part has payload
                try:
                    if hasattr(part, 'get_payload'):
                        payload_raw = part.get_payload()
                        if isinstance(payload_raw, str) and len(payload_raw) > 100:
                            print(f"{indent}   Payload type: String ({len(payload_raw)} chars)")
                        elif isinstance(payload_raw, list):
                            print(f"{indent}   Payload type: List ({len(payload_raw)} items)")
                        else:
                            print(f"{indent}   Payload type: {type(payload_raw)}")
                except Exception as e:
                    print(f"{indent}   Payload error: {e}")

                # Strategy 1: Direct PDF identification
                is_potential_pdf = False
                
                if content_type in ['application/pdf', 'application/x-pdf', 'application/octet-stream']:
                    is_potential_pdf = True
                    print(f"{indent}   ✅ PDF by content-type: {content_type}")
                
                if decoded_filename:
                    fname_lower = decoded_filename.lower()
                    if fname_lower.endswith(('.pdf', '.PDF')):
                        is_potential_pdf = True
                        print(f"{indent}   ✅ PDF by filename extension")
                    elif any(word in fname_lower for word in ['statement', 'account', 'sbi']):
                        is_potential_pdf = True
                        print(f"{indent}   ✅ PDF suspected by filename content")
                
                # Strategy 2: Check content disposition for attachments
                if 'attachment' in content_disposition.lower():
                    is_potential_pdf = True
                    print(f"{indent}   ✅ Attachment detected in content-disposition")

                # Try to extract if potential PDF
                if is_potential_pdf and not part.is_multipart():
                    try:
                        print(f"{indent}   🔄 Attempting payload extraction...")
                        payload = part.get_payload(decode=True)
                        
                        if payload and len(payload) > 100:
                            print(f"{indent}   📊 Payload size: {len(payload)} bytes")
                            
                            # Verify PDF content
                            if is_pdf_content(payload):
                                final_filename = decoded_filename or 'extracted_statement.pdf'
                                print(f"{indent}   🎉 VALID PDF FOUND: {final_filename}")
                                return final_filename, payload
                            else:
                                print(f"{indent}   ❌ Payload doesn't contain valid PDF data")
                        else:
                            print(f"{indent}   ⚠️ Payload too small or empty ({len(payload) if payload else 0} bytes)")
                            
                    except Exception as e:
                        print(f"{indent}   ❌ Payload extraction error: {e}")

                # Strategy 3: Recursive multipart analysis
                if part.is_multipart():
                    print(f"{indent}   📦 Processing multipart content...")
                    try:
                        subparts = part.get_payload()
                        if isinstance(subparts, list):
                            for i, subpart in enumerate(subparts):
                                subpath = f"{path}.part{i+1}"
                                print(f"{indent}   🔄 Analyzing sub-part {i+1}/{len(subparts)}")
                                if hasattr(subpart, 'get_content_type'):
                                    result = extract_from_part(subpart, level + 1, subpath)
                                    if result[0] is not None:
                                        return result
                        else:
                            print(f"{indent}   ⚠️ Multipart payload is not a list: {type(subparts)}")
                    except Exception as e:
                        print(f"{indent}   ❌ Multipart processing error: {e}")

                return None, None

            # Start comprehensive extraction
            print(f"  📧 Email Metadata:")
            print(f"     Subject: {msg.get('Subject', 'No Subject')}")
            print(f"     From: {msg.get('From', 'Unknown')}")
            print(f"     Message-ID: {msg.get('Message-ID', 'Unknown')}")
            print(f"     Content-Type: {msg.get_content_type()}")
            print(f"     Is multipart: {msg.is_multipart()}")

            # Strategy 1: Comprehensive part walking
            print(f"\n  🚀 STRATEGY 1: Comprehensive Part Analysis")
            part_count = 0
            for part in msg.walk():
                part_count += 1
                result = extract_from_part(part, 1, f"walk_part{part_count}")
                if result[0] is not None:
                    return result

            # Strategy 2: Direct payload inspection for special cases
            print(f"\n  🚀 STRATEGY 2: Direct Message Payload Analysis")
            try:
                if msg.is_multipart():
                    main_payload = msg.get_payload()
                    if isinstance(main_payload, list):
                        for i, part in enumerate(main_payload):
                            result = extract_from_part(part, 1, f"main_payload{i+1}")
                            if result[0] is not None:
                                return result
            except Exception as e:
                print(f"     ❌ Strategy 2 error: {e}")

            # Strategy 3: Raw binary search
            print(f"\n  🚀 STRATEGY 3: Raw Binary Content Search")
            try:
                for i, part in enumerate(msg.walk()):
                    if not part.is_multipart():
                        try:
                            payload = part.get_payload(decode=True)
                            if payload and len(payload) > 1000:
                                if is_pdf_content(payload):
                                    print(f"     ✅ Found raw PDF data in part {i} ({len(payload)} bytes)")
                                    return f"raw_extracted_statement_{i}.pdf", payload
                        except:
                            continue
            except Exception as e:
                print(f"     ❌ Strategy 3 error: {e}")

            # Strategy 4: Alternative attachment patterns
            print(f"\n  🚀 STRATEGY 4: Alternative Attachment Patterns")
            try:
                def check_alternative_attachments(msg_part, level=0):
                    for part in getattr(msg_part, 'walk', lambda: [])():
                        # Check for base64 encoded content
                        encoding = part.get('Content-Transfer-Encoding', '').lower()
                        if encoding == 'base64':
                            try:
                                payload = part.get_payload()
                                if isinstance(payload, str) and len(payload) > 1000:
                                    import base64
                                    decoded_data = base64.b64decode(payload)
                                    if is_pdf_content(decoded_data):
                                        print(f"     ✅ Found base64 PDF data ({len(decoded_data)} bytes)")
                                        return "base64_statement.pdf", decoded_data
                            except:
                                continue
                    return None, None

                result = check_alternative_attachments(msg)
                if result[0] is not None:
                    return result
                    
            except Exception as e:
                print(f"     ❌ Strategy 4 error: {e}")

            print(f"\n  ❌ COMPREHENSIVE SEARCH COMPLETE - No PDF found")
            print(f"     Analyzed {part_count} message parts")
            print(f"     Used 4 different extraction strategies")
            return None, None

        except Exception as e:
            print(f"  ❌ CRITICAL ERROR in comprehensive PDF extraction: {e}")
            import traceback
            traceback.print_exc()
            return None, None

    def get_pdf_password(self):
        """Get PDF password once for all PDFs"""
        print("\n🔐 PDF Password Information:")
        print("=" * 50)
        print("Password format: Last 5 digits of mobile number + Date of birth")
        print("Example: If mobile ends with 67890 and DOB is 15/03/1990")
        print("Password should be: 67890150390")
        print("Format: xxxxxDDMMYY (where xxxxx = last 5 digits of mobile)")
        print("=" * 50)
        print("Note: This password will be used for all PDFs in the selected date range")
        
        password = self.safe_password_input("Enter password for PDF decryption: ")
        return password.strip() if password else None

    def decrypt_multiple_pdfs(self, emails_with_pdfs, pdf_password, output_dir='.',
                              skip_if_seen=None, details=None):
        """Decrypt multiple PDFs using the same password.

        Output files are named after the sha256 of the *encrypted* attachment
        bytes rather than the email timestamp. The old timestamp naming appended
        _v1.._v11 whenever a statement was re-downloaded, and because the parser
        globbed the whole folder, every one of those copies was parsed again --
        that is where the 554 duplicate transactions came from. A content hash
        makes a re-download overwrite itself instead.

        `skip_if_seen(sha256, message_id) -> bool` lets the caller avoid
        decrypting a statement that is already in the database.
        `details` is an optional list that receives one dict per saved file so
        the caller can ingest exactly the new files.
        """
        successful_decryptions = 0
        failed_decryptions = 0
        skipped = 0

        os.makedirs(output_dir, exist_ok=True)

        print(f"\n🔓 Starting decryption of {len(emails_with_pdfs)} PDF(s)...")
        print("=" * 60)

        for i, (msg, email_date, email_id, filename, pdf_data) in enumerate(emails_with_pdfs, 1):
            try:
                print(f"\n📄 Processing PDF {i}/{len(emails_with_pdfs)}: {filename}")
                print(f"📅 Email date: {email_date.strftime('%d/%m/%Y %H:%M:%S')}")

                file_sha256 = hashlib.sha256(pdf_data).hexdigest()

                if skip_if_seen and skip_if_seen(file_sha256, email_id):
                    print(f"⏭️ Already imported, skipping: {filename}")
                    skipped += 1
                    continue

                pdf_reader = PdfReader(io.BytesIO(pdf_data))

                if pdf_reader.is_encrypted:
                    if not pdf_reader.decrypt(pdf_password):
                        print(f"❌ Failed to decrypt {filename} - Incorrect password")
                        failed_decryptions += 1
                        continue

                pdf_writer = PdfWriter()
                for page in pdf_reader.pages:
                    pdf_writer.add_page(page)

                date_str = email_date.strftime("%Y-%m-%d")
                output_filename = os.path.join(
                    output_dir, f"SBI_Statement_{date_str}_{file_sha256[:12]}.pdf"
                )

                with open(output_filename, "wb") as output_file:
                    pdf_writer.write(output_file)

                print(f"✅ Successfully saved as: {output_filename}")
                successful_decryptions += 1

                if details is not None:
                    details.append({
                        'path': output_filename,
                        'file_sha256': file_sha256,
                        'gmail_message_id': email_id,
                        'email_date': email_date,
                        'file_name': filename,
                    })

            except Exception as e:
                print(f"❌ Error processing {filename}: {e}")
                failed_decryptions += 1

        print("\n" + "=" * 60)
        print("📊 GMAIL EXTRACTION SUMMARY:")
        print(f"✅ Successfully decrypted: {successful_decryptions} PDF(s)")
        print(f"⏭️ Already imported: {skipped} PDF(s)")
        print(f"❌ Failed to decrypt: {failed_decryptions} PDF(s)")
        print(f"📁 Files saved in: {os.path.abspath(output_dir)}")

        return successful_decryptions, failed_decryptions

    def process_gmail_extraction(self):
        """Main method for Gmail extraction"""
        print("\n" + "=" * 70)
        print("🌟 STEP 1: GMAIL EXTRACTION")
        print("=" * 70)

        mail = self.connect_to_mailbox()
        if not mail:
            return 0

        try:
            mail.select('inbox')

            # Get date range from user
            from_date, to_date = self.get_date_range()
            if not from_date or not to_date:
                return 0

            # Find all emails in date range
            filtered_emails = self.find_target_emails(mail, from_date, to_date)
            if not filtered_emails:
                print("❌ No emails found in the specified date range")
                return 0

            # Extract PDF attachments from all emails
            print(f"\n📎 Extracting PDF attachments from {len(filtered_emails)} email(s)...")
            emails_with_pdfs = []

            for msg, email_date, email_id in filtered_emails:
                print(f"\n📧 Processing email from {email_date.strftime('%d/%m/%Y %H:%M')}")
                filename, pdf_data = self.extract_pdf_attachment(msg)

                if filename and pdf_data:
                    emails_with_pdfs.append((msg, email_date, email_id, filename, pdf_data))
                    print(f"  ✅ PDF found: {filename} (Size: {len(pdf_data)} bytes)")
                else:
                    print(f"  ⚠️ No PDF attachment found")

            if not emails_with_pdfs:
                print("❌ No PDF attachments found in any of the emails")
                return 0

            print(f"\n📊 Found {len(emails_with_pdfs)} email(s) with PDF attachments")

            # Get password once for all PDFs
            pdf_password = self.get_pdf_password()
            if not pdf_password:
                print("❌ No password provided")
                return 0

            # Decrypt all PDFs
            successful, failed = self.decrypt_multiple_pdfs(emails_with_pdfs, pdf_password)
            return successful

        finally:
            print("\n🔒 Closing Gmail connection...")
            try:
                mail.close()
                mail.logout()
            except:
                pass

    def process_gmail_extraction_oauth(self, creds, from_date_str, to_date_str, pdf_password,
                                       output_dir='.', skip_if_seen=None, details=None):
        """Main method for Gmail extraction using OAuth credentials (for web UI)"""
        print("\n" + "=" * 70)
        print("🌟 STEP 1: GMAIL EXTRACTION (OAUTH WEB UI MODE)")
        print("=" * 70)

        service = self.gmail_service_from_credentials(creds)
        if not service:
            return 0

        account_email = self.get_authenticated_email(service)
        if account_email:
            print(f"👤 Signed in as: {account_email}")

        # Get date range from parameters
        from_date, to_date = self.get_date_range_with_params(from_date_str, to_date_str)
        if not from_date or not to_date:
            return 0

        # Find all emails in date range
        filtered_emails = self.find_target_emails_gmail_api(service, from_date, to_date)
        if not filtered_emails:
            print("❌ No emails found in the specified date range")
            return 0

        # Extract PDF attachments from all emails
        print(f"\n📎 Extracting PDF attachments from {len(filtered_emails)} email(s)...")
        emails_with_pdfs = []

        for msg, email_date, email_id in filtered_emails:
            print(f"\n📧 Processing email from {email_date.strftime('%d/%m/%Y %H:%M')}")
            filename, pdf_data = self.extract_pdf_attachment(msg)

            if filename and pdf_data:
                emails_with_pdfs.append((msg, email_date, email_id, filename, pdf_data))
                print(f"  ✅ PDF found: {filename} (Size: {len(pdf_data)} bytes)")
            else:
                print(f"  ⚠️ No PDF attachment found")

        if not emails_with_pdfs:
            print("❌ No PDF attachments found in any of the emails")
            return 0

        print(f"\n📊 Found {len(emails_with_pdfs)} email(s) with PDF attachments")

        # Decrypt all PDFs using provided password
        successful, failed = self.decrypt_multiple_pdfs(
            emails_with_pdfs, pdf_password,
            output_dir=output_dir, skip_if_seen=skip_if_seen, details=details
        )
        return successful

    # ==================== PDF ANALYSIS METHODS ====================

    def find_sbi_statement_files(self):
        """Find all SBI statement PDF files in the current directory"""
        # Look for files starting with "SBI_Statement"
        pattern = "SBI_Statement*.pdf"
        files = glob.glob(pattern)

        if not files:
            # Also check for files that might have been manually placed starting with "decrypted"
            pattern2 = "decrypted*.pdf"
            files = glob.glob(pattern2)

        if files:
            files.sort()  # Sort files for consistent processing
            print(f"\n📂 Found {len(files)} SBI statement PDF file(s):")
            for i, file in enumerate(files, 1):
                print(f"  {i}. {file}")
        else:
            print("\n⚠️ No SBI statement PDF files found in current directory.")
            print("Looking for files matching patterns:")
            print("  - SBI_Statement*.pdf")
            print("  - decrypted*.pdf")

        return files

    def extract_account_holder(self, pdf_file):
        """Return the account holder name printed on the statement, or None.

        SBI's first page carries it twice: 'Welcome Mr. BHAVY GUPTA' at the top
        and a 'My Name Mr. BHAVY GUPTA' field below. Knowing it lets
        self-transfers be told apart from third-party payments, because SBI
        truncates the counterparty name to 8 characters ('BHAVY GU') and that
        prefix is only meaningful against the owner's real name.
        """
        try:
            with pdfplumber.open(pdf_file) as pdf:
                if not pdf.pages:
                    return None
                text = pdf.pages[0].extract_text() or ""
        except Exception as e:
            print(f"⚠️ Could not read account holder from {pdf_file}: {e}")
            return None

        # 'My Name' is the labelled field, so prefer it over the greeting. The
        # name runs into the next field on the same line ('... GUPTA My Address'),
        # so match whole all-caps words only -- that stops at 'My' on its own.
        patterns = [
            r'My\s+Name\s+(?:Mr|Mrs|Ms|Dr|Shri|Smt)?\.?\s*((?:[A-Z]{2,}\s+)*[A-Z]{2,})',
            r'Welcome\s+(?:Mr|Mrs|Ms|Dr|Shri|Smt)?\.?\s*((?:[A-Z]{2,}\s+)*[A-Z]{2,})',
        ]
        for pattern in patterns:
            match = re.search(pattern, text)
            if not match:
                continue
            name = ' '.join(match.group(1).split())
            if len(name) >= 3:
                return name
        return None

    def extract_lines_from_pdf(self, pdf_file):
        """Extract text lines from PDF"""
        lines = []
        try:
            with pdfplumber.open(pdf_file) as pdf:
                print(f"📄 Processing {len(pdf.pages)} pages from {pdf_file}...")
                for page_num, page in enumerate(pdf.pages, 1):
                    txt = page.extract_text() or ""
                    for ln in txt.splitlines():
                        lines.append(ln.rstrip())
            return lines
        except Exception as e:
            print(f"❌ Error reading PDF {pdf_file}: {str(e)}")
            return []

    def normalize_lines(self, lines):
        """Normalize and merge split transaction lines"""
        date_re = re.compile(r'^\d{2}-\d{2}-\d{2}')
        normalized = []
        i = 0
        n = len(lines)

        while i < n:
            ln = lines[i].strip()
            if not ln:
                i += 1
                continue

            if date_re.match(ln):
                if re.search(r'\d+\.\d{2}\s*$', ln):
                    normalized.append(ln)
                    i += 1
                else:
                    merged = ln
                    j = i + 1
                    while j < n and not re.search(r'\d+\.\d{2}\s*$', merged):
                        merged += ' ' + lines[j].strip()
                        j += 1
                    normalized.append(merged)
                    i = j
            else:
                desc_parts = [ln]
                j = i + 1
                while j < n and not date_re.match(lines[j].strip()):
                    desc_parts.append(lines[j].strip())
                    j += 1

                if j < n and date_re.match(lines[j].strip()):
                    date_line = lines[j].strip()
                    m = re.match(r'^(\d{2}-\d{2}-\d{2})(.*)$', date_line)
                    if m:
                        date_part = m.group(1)
                        rest = m.group(2).strip()
                        description = ' '.join(desc_parts).strip()
                        combined = f"{date_part} {description} {rest}".strip()
                        normalized.append(combined)
                        i = j + 1
                    else:
                        i = j + 1
                else:
                    i = j

        return normalized

    def parse_normalized(self, normalized_lines):
        """Parse normalized lines into structured data"""
        rows = []

        for ln in normalized_lines:
            if not re.search(r'\d+\.\d{2}\s*$', ln):
                continue

            toks = ln.split()
            if len(toks) < 5:
                continue

            date_tok = toks[0]
            ref_tok = toks[-4] if len(toks) >= 5 else '-'
            credit_tok = toks[-3] if len(toks) >= 4 else '-'
            debit_tok = toks[-2] if len(toks) >= 3 else '-'
            balance_tok = toks[-1]

            desc_tokens = toks[1:len(toks)-4] if len(toks) > 4 else toks[1:-3]
            description = ' '.join(desc_tokens).strip()

            # Skip header/footer lines
            low = description.lower()
            skip_phrases = ['visit', 'customer care', 'welcome', 'transaction details',
                           'your opening balance', 'closing balance', 'transaction overview',
                           'branch', 'statement period', 'account number', 'page no']

            if any(x in low for x in skip_phrases):
                continue

            # Parse date
            try:
                parsed_date = pd.to_datetime(date_tok, dayfirst=True, errors='coerce')
                if pd.isna(parsed_date):
                    continue
                date_str = parsed_date.strftime("%Y-%m-%d")
            except:
                continue

            # Parse amounts
            def to_float(x):
                if not x or x.strip() == '-' or x.strip() == '':
                    return 0.0
                try:
                    return float(x.replace(',', ''))
                except:
                    cleaned = re.sub(r'[^\d.]', '', x)
                    return float(cleaned) if cleaned else 0.0

            credit = to_float(credit_tok)
            debit = to_float(debit_tok)
            balance = to_float(balance_tok)

            txn_type = 'Credit' if credit > 0 else 'Debit'
            amount = credit if credit > 0 else debit

            rows.append({
                "Date": date_str,
                "Description": description,
                "RefNo": ref_tok,
                "Credit": credit,
                "Debit": debit,
                "Balance": balance,
                "Type": txn_type,
                "Amount": amount
            })

        return pd.DataFrame(rows)

    def categorize_transaction(self, description, txn_type=None):
        """Categorize a transaction.

        Delegates to the `categorizer` module, which matches keywords against
        the merchant portion of the description only. Matching the whole string
        used to put ~60% of spending in Transfer (because every SBI description
        contains "UPI") and labelled debits as Income (because the trailing note
        field reads "Payme").
        """
        return categorizer.categorize(
            description,
            payee=categorizer.extract_payee(description),
            txn_type=txn_type,
            self_names=self.self_names,
        )

    def process_dataframe(self, df, source_file):
        """Process and clean the dataframe"""
        if df.empty:
            return df

        # Payee is the counterparty pulled out of the description. Stored
        # alongside the row so category overrides and merchant views can group
        # on it instead of re-parsing text every time.
        df['Payee'] = df['Description'].apply(categorizer.extract_payee)
        df['Category'] = df.apply(
            lambda r: self.categorize_transaction(r['Description'], r.get('Type')),
            axis=1
        )
        df['Source_File'] = source_file

        # Sort by date
        df['Date'] = pd.to_datetime(df['Date'])
        df = df.sort_values('Date').reset_index(drop=True)
        df['Date'] = df['Date'].dt.strftime("%Y-%m-%d")

        # Add month and year columns for analysis
        df['Month'] = pd.to_datetime(df['Date']).dt.strftime('%Y-%m')
        df['Year'] = pd.to_datetime(df['Date']).dt.year

        return df

    def process_single_pdf(self, pdf_file):
        """Process a single PDF file"""
        print(f"\n🔎 Processing: {pdf_file}")
        print("-" * 50)

        # Extract and process
        lines = self.extract_lines_from_pdf(pdf_file)
        if not lines:
            print(f"⚠️ No text extracted from {pdf_file}")
            return pd.DataFrame()

        print(f"➡️ Extracted {len(lines)} raw lines")

        normalized = self.normalize_lines(lines)
        print(f"➡️ Normalized to {len(normalized)} candidate lines")

        df = self.parse_normalized(normalized)
        if df.empty:
            print(f"⚠️ No transactions parsed from {pdf_file}")
            return df

        df = self.process_dataframe(df, pdf_file)
        print(f"✅ Parsed {len(df)} transactions from {pdf_file}")

        return df

    def process_all_pdfs(self):
        """Process all SBI statement PDFs in the directory"""
        print("\n" + "=" * 70)
        print("🌟 STEP 2: PDF ANALYSIS")
        print("=" * 70)

        pdf_files = self.find_sbi_statement_files()
        if not pdf_files:
            return None

        all_dataframes = []
        for pdf_file in pdf_files:
            df = self.process_single_pdf(pdf_file)
            if not df.empty:
                all_dataframes.append(df)

        if not all_dataframes:
            print("\n❌ No transactions were successfully parsed from any PDF files")
            return None

        # Combine all dataframes
        combined_df = pd.concat(all_dataframes, ignore_index=True)

        # Sort by date
        combined_df['Date'] = pd.to_datetime(combined_df['Date'])
        combined_df = combined_df.sort_values('Date').reset_index(drop=True)
        combined_df['Date'] = combined_df['Date'].dt.strftime("%Y-%m-%d")

        # Update month and year after combining
        combined_df['Month'] = pd.to_datetime(combined_df['Date']).dt.strftime('%Y-%m')
        combined_df['Year'] = pd.to_datetime(combined_df['Date']).dt.year

        self.all_statements_df = combined_df

        print("\n" + "=" * 70)
        print("📊 COMBINED ANALYSIS SUMMARY")
        print("=" * 70)
        print(f"✅ Successfully processed {len(pdf_files)} PDF file(s)")
        print(f"📈 Total transactions parsed: {len(combined_df)}")
        print(f"📅 Date range: {combined_df['Date'].min()} to {combined_df['Date'].max()}")
        print(f"💰 Total credits: ₹{combined_df['Credit'].sum():,.2f}")
        print(f"💸 Total debits: ₹{combined_df['Debit'].sum():,.2f}")
        print(f"📊 Net flow: ₹{(combined_df['Credit'].sum() - combined_df['Debit'].sum()):,.2f}")

        return combined_df

    def save_results(self, df, filename_prefix="combined_sbi_transactions"):
        """Save results to JSON file"""
        if df is None or df.empty:
            print("⚠️ No data to save")
            return None

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")

        # Convert DataFrame to JSON-compatible format
        # Handle datetime and numeric types properly
        df_json = df.copy()

        # Convert any datetime columns to strings
        for col in df_json.columns:
            if df_json[col].dtype == 'datetime64[ns]':
                df_json[col] = df_json[col].dt.strftime('%Y-%m-%d')

        # Create comprehensive JSON structure
        json_data = {
            "metadata": {
                "export_timestamp": datetime.now().isoformat(),
                "total_transactions": len(df_json),
                "date_range": {
                    "start_date": df_json['Date'].min(),
                    "end_date": df_json['Date'].max()
                },
                "financial_summary": {
                    "total_credits": float(df_json['Credit'].sum()),
                    "total_debits": float(df_json['Debit'].sum()),
                    "net_flow": float(df_json['Credit'].sum() - df_json['Debit'].sum())
                },
                "files_processed": df_json['Source_File'].unique().tolist() if 'Source_File' in df_json.columns else [],
                "categories": df_json['Category'].value_counts().to_dict() if 'Category' in df_json.columns else {}
            },
            "transactions": df_json.to_dict('records')
        }

        # Save to JSON file with proper formatting
        json_filename = f"{filename_prefix}_{timestamp}.json"
        with open(json_filename, 'w', encoding='utf-8') as f:
            json.dump(json_data, f, indent=2, ensure_ascii=False, default=str)

        print(f"\n✅ Saved {len(df_json)} transactions to: {json_filename}")
        print(f"📊 JSON structure includes:")
        print(f"  • Metadata with summary statistics")
        print(f"  • Complete transaction records")
        print(f"  • File processing information")
        print(f"  • Category breakdown")

        return json_filename

    def print_detailed_summary(self, df):
        """Print detailed transaction summary"""
        if df is None or df.empty:
            print("⚠️ No transactions to summarize.")
            return

        print("\n" + "=" * 80)
        print("📊 DETAILED TRANSACTION ANALYSIS")
        print("=" * 80)

        # Basic stats
        total_credits = df['Credit'].sum()
        total_debits = df['Debit'].sum()
        net_flow = total_credits - total_debits

        print(f"Total Credits: ₹{total_credits:>15,.2f}")
        print(f"Total Debits: ₹{total_debits:>15,.2f}")
        print(f"Net Flow: ₹{net_flow:>15,.2f}")
        print(f"Transaction Count: {len(df):>11}")

        # Date range
        start_date = df['Date'].min()
        end_date = df['Date'].max()
        print(f"Period: {start_date} to {end_date}")

        # File breakdown
        print(f"\n📁 TRANSACTIONS BY FILE:")
        print("-" * 50)
        file_summary = df.groupby('Source_File').agg({
            'Amount': 'count',
            'Credit': 'sum',
            'Debit': 'sum'
        }).round(2)
        file_summary.columns = ['Count', 'Total_Credits', 'Total_Debits']
        file_summary['Net_Flow'] = file_summary['Total_Credits'] - file_summary['Total_Debits']

        for file, row in file_summary.iterrows():
            print(f"{file}")
            print(f"  Transactions: {int(row['Count'])}")
            print(f"  Credits: ₹{row['Total_Credits']:,.2f}")
            print(f"  Debits: ₹{row['Total_Debits']:,.2f}")
            print(f"  Net: ₹{row['Net_Flow']:,.2f}")
            print()

        # Monthly breakdown
        print(f"📈 MONTHLY BREAKDOWN:")
        print("-" * 60)
        monthly_summary = df.groupby('Month').agg({
            'Amount': 'count',
            'Credit': 'sum',
            'Debit': 'sum'
        }).round(2)
        monthly_summary.columns = ['Count', 'Credits', 'Debits']
        monthly_summary['Net'] = monthly_summary['Credits'] - monthly_summary['Debits']

        for month, row in monthly_summary.iterrows():
            print(f"{month}: {int(row['Count'])} txns | Credits: ₹{row['Credits']:>10,.2f} | Debits: ₹{row['Debits']:>10,.2f} | Net: ₹{row['Net']:>10,.2f}")

        # Category breakdown
        print(f"\n📊 SPENDING BY CATEGORY:")
        print("-" * 60)
        category_summary = df[df['Type'] == 'Debit'].groupby('Category')['Amount'].agg(['count', 'sum']).round(2)
        category_summary.columns = ['Count', 'Total_Amount']
        category_summary = category_summary.sort_values('Total_Amount', ascending=False)

        for category, row in category_summary.iterrows():
            percentage = (row['Total_Amount'] / total_debits) * 100 if total_debits > 0 else 0
            print(f"{category:<20} {int(row['Count']):>4} txns | ₹{row['Total_Amount']:>12,.2f} ({percentage:>5.1f}%)")

        # Recent transactions
        print(f"\n🔍 RECENT TRANSACTIONS (Last 15):")
        print("-" * 100)
        recent = df.tail(15)[['Date', 'Description', 'Type', 'Amount', 'Category', 'Source_File']]
        for _, row in recent.iterrows():
            print(f"{row['Date']} | {row['Type']:<6} | ₹{row['Amount']:>10,.2f} | {row['Description'][:35]:<35} | {row['Category']:<15} | {row['Source_File']}")

    def create_comprehensive_visualizations(self, df):
        """Create comprehensive visualization charts"""
        if df is None or df.empty:
            print("⚠️ No data to visualize.")
            return

        print("\n📈 Creating comprehensive visualizations...")

        # Set up the plotting style
        plt.style.use('default')
        fig, axes = plt.subplots(3, 2, figsize=(20, 18))
        fig.suptitle('Comprehensive SBI Statement Analysis', fontsize=20, fontweight='bold')

        # 1. Monthly spending and income trend
        monthly_data = df.groupby(['Month', 'Type'])['Amount'].sum().unstack(fill_value=0)
        if len(monthly_data) > 1:
            if 'Debit' in monthly_data.columns:
                axes[0, 0].plot(monthly_data.index, monthly_data['Debit'], marker='o', linewidth=3,
                               markersize=8, color='red', label='Expenses')
            if 'Credit' in monthly_data.columns:
                axes[0, 0].plot(monthly_data.index, monthly_data['Credit'], marker='s', linewidth=3,
                               markersize=8, color='green', label='Income')

            axes[0, 0].set_title('Monthly Income vs Expenses Trend', fontsize=14, fontweight='bold')
            axes[0, 0].set_xlabel('Month')
            axes[0, 0].set_ylabel('Amount (₹)')
            axes[0, 0].legend()
            axes[0, 0].tick_params(axis='x', rotation=45)
            axes[0, 0].grid(True, alpha=0.3)

        # 2. Category wise spending (pie chart)
        category_spending = df[df['Type'] == 'Debit'].groupby('Category')['Amount'].sum()
        if not category_spending.empty:
            # Show only top 8 categories, combine rest as 'Others'
            top_categories = category_spending.nlargest(8)
            if len(category_spending) > 8:
                others_sum = category_spending[~category_spending.index.isin(top_categories.index)].sum()
                if others_sum > 0:
                    top_categories['Others'] = others_sum

            colors = plt.cm.Set3(range(len(top_categories)))
            axes[0, 1].pie(top_categories.values, labels=top_categories.index, autopct='%1.1f%%',
                          startangle=90, colors=colors)
            axes[0, 1].set_title('Spending Distribution by Category', fontsize=14, fontweight='bold')

        # 3. Daily balance trend
        daily_balance = df.groupby('Date')['Balance'].last().sort_index()
        if len(daily_balance) > 1:
            axes[1, 0].plot(pd.to_datetime(daily_balance.index), daily_balance.values,
                           color='blue', linewidth=2, alpha=0.8)
            axes[1, 0].set_title('Account Balance Trend', fontsize=14, fontweight='bold')
            axes[1, 0].set_xlabel('Date')
            axes[1, 0].set_ylabel('Balance (₹)')
            axes[1, 0].tick_params(axis='x', rotation=45)
            axes[1, 0].grid(True, alpha=0.3)
            # Format y-axis to show currency
            axes[1, 0].yaxis.set_major_formatter(plt.FuncFormatter(lambda x, p: f'₹{x:,.0f}'))

        # 4. Top spending categories (horizontal bar chart)
        if not category_spending.empty:
            top_10_categories = category_spending.nlargest(10)
            bars = axes[1, 1].barh(range(len(top_10_categories)), top_10_categories.values,
                                  color=plt.cm.viridis(range(len(top_10_categories))))
            axes[1, 1].set_title('Top 10 Spending Categories', fontsize=14, fontweight='bold')
            axes[1, 1].set_xlabel('Amount (₹)')
            axes[1, 1].set_yticks(range(len(top_10_categories)))
            axes[1, 1].set_yticklabels(top_10_categories.index)
            axes[1, 1].xaxis.set_major_formatter(plt.FuncFormatter(lambda x, p: f'₹{x:,.0f}'))

            # Add value labels on bars
            for i, (bar, value) in enumerate(zip(bars, top_10_categories.values)):
                axes[1, 1].text(bar.get_width() + value*0.01, bar.get_y() + bar.get_height()/2,
                               f'₹{value:,.0f}', ha='left', va='center', fontsize=9)

        # 5. Transaction volume by day of week
        df_temp = df.copy()
        df_temp['DayOfWeek'] = pd.to_datetime(df_temp['Date']).dt.day_name()
        day_order = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday']
        daily_volume = df_temp.groupby('DayOfWeek')['Amount'].count()
        daily_volume = daily_volume.reindex(day_order, fill_value=0)

        bars = axes[2, 0].bar(daily_volume.index, daily_volume.values, color='skyblue', alpha=0.8)
        axes[2, 0].set_title('Transaction Volume by Day of Week', fontsize=14, fontweight='bold')
        axes[2, 0].set_xlabel('Day of Week')
        axes[2, 0].set_ylabel('Number of Transactions')
        axes[2, 0].tick_params(axis='x', rotation=45)

        # Add value labels on bars
        for bar, value in zip(bars, daily_volume.values):
            axes[2, 0].text(bar.get_x() + bar.get_width()/2, bar.get_height() + 0.5,
                           str(int(value)), ha='center', va='bottom', fontsize=10)

        # 6. Income vs Expense comparison by month
        monthly_comparison = df.groupby(['Month', 'Type'])['Amount'].sum().unstack(fill_value=0)
        if not monthly_comparison.empty and len(monthly_comparison.columns) > 1:
            x = range(len(monthly_comparison.index))
            width = 0.35

            if 'Credit' in monthly_comparison.columns:
                axes[2, 1].bar([i - width/2 for i in x], monthly_comparison['Credit'],
                              width, label='Income', color='green', alpha=0.8)
            if 'Debit' in monthly_comparison.columns:
                axes[2, 1].bar([i + width/2 for i in x], monthly_comparison['Debit'],
                              width, label='Expenses', color='red', alpha=0.8)

            axes[2, 1].set_title('Monthly Income vs Expenses Comparison', fontsize=14, fontweight='bold')
            axes[2, 1].set_xlabel('Month')
            axes[2, 1].set_ylabel('Amount (₹)')
            axes[2, 1].set_xticks(x)
            axes[2, 1].set_xticklabels(monthly_comparison.index, rotation=45)
            axes[2, 1].legend()
            axes[2, 1].yaxis.set_major_formatter(plt.FuncFormatter(lambda x, p: f'₹{x:,.0f}'))

        plt.tight_layout()

        # Save the plot
        plot_filename = f"comprehensive_sbi_analysis_{datetime.now().strftime('%Y%m%d_%H%M%S')}.png"
        plt.savefig(plot_filename, dpi=300, bbox_inches='tight', facecolor='white')
        print(f"✅ Comprehensive charts saved to: {plot_filename}")

        try:
            plt.show()
        except:
            print("📈 Charts created successfully (display not available in current environment)")

    def run_complete_analysis(self):
        """Main method to run the complete analysis"""
        print("=" * 80)
        print("🏦 COMBINED SBI STATEMENT PROCESSOR - JSON VERSION")
        print("=" * 80)
        print("This tool will:")
        print("1. 📧 Extract SBI statements from Gmail (optional)")
        print("2. 📄 Process all PDF statements in current directory")
        print("3. 📊 Generate comprehensive analysis and visualizations")
        print("4. 💾 Export data in JSON format")
        print("=" * 80)

        try:
            # Ask user if they want to extract from Gmail first
            extract_choice = self.safe_input("\n❓ Do you want to extract new statements from Gmail? (y/n): ")
            if not extract_choice:
                return
            extract_choice = extract_choice.strip().lower()

            if extract_choice in ['y', 'yes']:
                extracted_count = self.process_gmail_extraction()
                if extracted_count > 0:
                    print(f"\n✅ Successfully extracted {extracted_count} new PDF(s) from Gmail")
                else:
                    print("\n⚠️ No new PDFs were extracted from Gmail")
            else:
                print("\n⏭️ Skipping Gmail extraction. Processing existing PDFs...")

            # Process all PDFs in directory
            combined_df = self.process_all_pdfs()
            if combined_df is None or combined_df.empty:
                print("\n❌ No transaction data to analyze. Exiting...")
                return

            # Save combined results in JSON format
            json_filename = self.save_results(combined_df)

            # Print detailed summary
            self.print_detailed_summary(combined_df)

            # Create comprehensive visualizations
            try:
                self.create_comprehensive_visualizations(combined_df)
            except Exception as e:
                print(f"⚠️ Could not create visualizations: {str(e)}")

            print("\n" + "=" * 80)
            print("🎉 ANALYSIS COMPLETED SUCCESSFULLY!")
            print("=" * 80)
            print("📁 Generated files:")
            if json_filename:
                print(f"  • {json_filename} (transaction data in JSON format)")
            print(f"  • comprehensive_sbi_analysis_*.png (charts)")

            print("\n💡 You can now:")
            print("  • Review the detailed analysis above")
            print("  • Open the JSON file for structured data access")
            print("  • View the generated charts for visual insights")
            print("  • Access the data programmatically using processor.all_statements_df")

            print("\n🔧 JSON Format Benefits:")
            print("  • Structured metadata with summary statistics")
            print("  • Easy integration with web applications")
            print("  • Better data type preservation")
            print("  • Nested data organization")

        except KeyboardInterrupt:
            print("\n\n⚠️ Process interrupted by user")
        except Exception as e:
            print(f"\n❌ Unexpected error during analysis: {e}")
            import traceback
            print("Full error details:")
            traceback.print_exc()

def main():
    """Main function for easy execution"""
    processor = CombinedSBIProcessor()
    processor.run_complete_analysis()

if __name__ == "__main__":
    main()
