"""
Email service for sending dashboard PDFs, report CSVs, and notifications.
"""
import asyncio
from datetime import datetime
from io import BytesIO
from typing import List, Optional

import aiosmtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from email.mime.application import MIMEApplication
from jinja2 import Template

from services.runtime_settings import get_smtp_runtime_config


class AlertEmailService:
    @staticmethod
    async def send_alert_email(to_emails: str, context: dict, alert_type: str = "triggered"):
        """
        Sends an asynchronous alert email using SMTP to multiple recipients.

        Args:
            to_emails: Comma-separated email string OR single email
            context: Alert context dict with alert_name, value, threshold, etc.
            alert_type: "triggered" or "resolved"
        """
        alert_id = context.get('alert_id', 'unknown')
        alert_name = context.get('alert_name', 'System Alert')
        
        print(f"[ALERT_EMAIL] Starting email send for alert {alert_id} ({alert_name})")
        print(f"[ALERT_EMAIL] Recipients input: {to_emails}")
        print(f"[ALERT_EMAIL] Alert type: {alert_type}")
        
        if not to_emails:
            print(f"[ALERT_EMAIL] ❌ No recipient emails provided for alert {alert_id}. Skipping.")
            return

        # Parse comma-separated emails into list
        recipient_list = [email.strip() for email in to_emails.split(',') if email.strip()]
        print(f"[ALERT_EMAIL] Parsed recipients: {recipient_list}")

        if not recipient_list:
            print(f"[ALERT_EMAIL] ❌ No valid emails after parsing for alert {alert_id}. Skipping.")
            return

        subject_prefix = "Alert" if alert_type == "triggered" else "RESOLVED"
        subject = f"{subject_prefix}: {alert_name}"
        print(f"[ALERT_EMAIL] Subject: {subject}")
        
        smtp_config = get_smtp_runtime_config()
        print(f"[ALERT_EMAIL] SMTP config loaded: {smtp_config.get('hostname')}:{smtp_config.get('port')}")

        # 1. Prepare Message
        message = MIMEMultipart("alternative")
        message["From"] = smtp_config["sender_email"]
        message["To"] = ", ".join(recipient_list)
        message["Subject"] = subject

        # 2. Render HTML
        context["subject"] = subject
        context["type"] = alert_type
        context["timestamp"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S UTC")

        html_template = """
        <!DOCTYPE html>
        <html>
        <head>
            <style>
                body { font-family: Arial, sans-serif; line-height: 1.6; color: #333; }
                .container { max-width: 600px; margin: 0 auto; padding: 20px; }
                .header { background: {{ '#dc2626' if type == 'triggered' else '#16a34a' }}; 
                         color: white; padding: 20px; border-radius: 8px 8px 0 0; }
                .content { background: #f9fafb; padding: 20px; border-radius: 0 0 8px 8px; }
                .metric { font-size: 24px; font-weight: bold; color: {{ '#dc2626' if type == 'triggered' else '#16a34a' }}; }
                .footer { margin-top: 20px; padding-top: 20px; border-top: 1px solid #e5e7eb; 
                         font-size: 12px; color: #6b7280; }
                .button { display: inline-block; padding: 12px 24px; background: #3b82f6; 
                         color: white; text-decoration: none; border-radius: 6px; margin-top: 15px; }
            </style>
        </head>
        <body>
            <div class="container">
                <div class="header">
                    <h2>{{ subject }}</h2>
                </div>
                <div class="content">
                    <p><strong>Alert Name:</strong> {{ alert_name }}</p>
                    <p><strong>Widget:</strong> {{ widget_title }}</p>
                    <p><strong>Current Value:</strong> <span class="metric">{{ value }}</span></p>
                    <p><strong>Condition:</strong> {{ operator }} {{ threshold }}</p>
                    <p><strong>Timestamp:</strong> {{ timestamp }}</p>
                    
                    {% if dashboard_url %}
                    <a href="{{ dashboard_url }}" class="button">View Dashboard</a>
                    {% endif %}
                </div>
                <div class="footer">
                    <p>This is an automated alert from your BI system.</p>
                    <p>You're receiving this because you have alert notifications enabled.</p>
                </div>
            </div>
        </body>
        </html>
        """

        html_content = Template(html_template).render(**context)
        html_part = MIMEText(html_content, "html")
        message.attach(html_part)

        # 3. Send Async
        try:
            print(f"[ALERT_EMAIL] Attempting to send email via SMTP...")
            await aiosmtplib.send(
                message,
                hostname=smtp_config["hostname"],
                port=smtp_config["port"],
                username=smtp_config["username"],
                password=smtp_config["password"],
                start_tls=True,
                use_tls=False,
                timeout=30
            )
            print(
                f"✅ [ALERT_EMAIL] Email sent successfully to {len(recipient_list)} recipients: {', '.join(recipient_list)} for alert "
                f"'{alert_name}' (ID: {alert_id})"
            )
        except Exception as e:
            print(f"❌ [ALERT_EMAIL] Failed to send for alert {alert_id}: {str(e)}")
            import traceback
            traceback.print_exc()


async def send_dashboard_pdf_email(
    recipient_emails: List[str],
    dashboard_name: str,
    pdf_buffer: BytesIO,
    sender_name: str,
    sender_email: str,
    custom_message: Optional[str] = None,
    custom_subject: Optional[str] = None
) -> dict:
    """
    Send dashboard PDF via email to multiple recipients.
    
    Args:
        recipient_emails: List of validated email addresses
        dashboard_name: Name of the dashboard
        pdf_buffer: BytesIO buffer containing PDF data
        sender_name: Name of the person sharing
        sender_email: Email of the person sharing
        custom_message: Optional custom message to include
        custom_subject: Optional custom subject line
    
    Returns:
        Dict with sending status and details
    
    Raises:
        Exception: If email sending fails
    """
    try:
        smtp_config = get_smtp_runtime_config()
        # 1. Prepare subject line
        today = datetime.now().strftime("%B %d, %Y")
        subject = custom_subject or f"{dashboard_name} - Dashboard Report [{today}]"
        
        # 2. Create message
        message = MIMEMultipart("mixed")
        message["From"] = f"{sender_name} <{smtp_config['sender_email']}>"
        message["To"] = ", ".join(recipient_emails)
        message["Subject"] = subject
        message["Reply-To"] = sender_email
        
        # 3. Build HTML email body
        custom_msg_html = ""
        if custom_message:
            # Escape HTML and preserve line breaks
            escaped_message = custom_message.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            escaped_message = escaped_message.replace("\n", "<br>")
            custom_msg_html = f"""
            <div style="background: #f0f4f8; padding: 15px; border-left: 4px solid #3498db; margin: 15px 0;">
                <p style="margin: 0; font-style: italic;">{escaped_message}</p>
            </div>
            """
        
        html_body = f"""
        <!DOCTYPE html>
        <html>
        <head>
            <meta charset="UTF-8">
            <meta name="viewport" content="width=device-width, initial-scale=1.0">
        </head>
        <body style="margin: 0; padding: 0; font-family: 'Segoe UI', Arial, sans-serif; background-color: #f5f5f5;">
            <div style="max-width: 600px; margin: 20px auto; background: white; border-radius: 8px; overflow: hidden; box-shadow: 0 2px 8px rgba(0,0,0,0.1);">
                
                <!-- Header -->
                <div style="background: linear-gradient(135deg, #667eea 0%, #764ba2 100%); padding: 30px 20px; text-align: center;">
                    <h1 style="color: white; margin: 0; font-size: 24px; font-weight: 600;">
                        📊 Dashboard Report Shared
                    </h1>
                </div>
                
                <!-- Content -->
                <div style="padding: 30px 20px;">
                    <p style="margin: 0 0 15px 0; font-size: 16px; color: #2c3e50; line-height: 1.6;">
                        Hi there,
                    </p>
                    
                    {custom_msg_html}
                    
                    <p style="margin: 15px 0; font-size: 15px; color: #34495e; line-height: 1.6;">
                        <strong>{sender_name}</strong> has shared a dashboard report with you. 
                        The PDF document is attached to this email for your review.
                    </p>
                    
                    <!-- Dashboard Info Box -->
                    <div style="background: #f8f9fa; padding: 20px; border-radius: 6px; margin: 20px 0; border: 1px solid #e9ecef;">
                        <table style="width: 100%; border-collapse: collapse;">
                            <tr>
                                <td style="padding: 8px 0; color: #6c757d; font-size: 13px; font-weight: 600; width: 120px;">
                                    📈 DASHBOARD
                                </td>
                                <td style="padding: 8px 0; color: #2c3e50; font-size: 14px;">
                                    {dashboard_name}
                                </td>
                            </tr>
                            <tr>
                                <td style="padding: 8px 0; color: #6c757d; font-size: 13px; font-weight: 600;">
                                    📅 GENERATED
                                </td>
                                <td style="padding: 8px 0; color: #2c3e50; font-size: 14px;">
                                    {datetime.now().strftime("%B %d, %Y at %I:%M %p")}
                                </td>
                            </tr>
                            <tr>
                                <td style="padding: 8px 0; color: #6c757d; font-size: 13px; font-weight: 600;">
                                    📄 FORMAT
                                </td>
                                <td style="padding: 8px 0; color: #2c3e50; font-size: 14px;">
                                    PDF Document
                                </td>
                            </tr>
                            <tr>
                                <td style="padding: 8px 0; color: #6c757d; font-size: 13px; font-weight: 600;">
                                    👤 SHARED BY
                                </td>
                                <td style="padding: 8px 0; color: #2c3e50; font-size: 14px;">
                                    {sender_name} ({sender_email})
                                </td>
                            </tr>
                        </table>
                    </div>
                    
                    <p style="margin: 20px 0 10px 0; font-size: 14px; color: #34495e;">
                        Please check the attached PDF file to view the complete dashboard report.
                    </p>
                </div>
                
                <!-- Footer -->
                <div style="background: #f8f9fa; padding: 20px; border-top: 1px solid #e9ecef;">
                    <p style="margin: 0; font-size: 12px; color: #6c757d; line-height: 1.5; text-align: center;">
                        This is an automated email from your Business Intelligence Analytics platform.<br>
                        If you have questions about this report, please reply to this email or contact {sender_name}.
                    </p>
                    <p style="margin: 10px 0 0 0; font-size: 11px; color: #adb5bd; text-align: center;">
                        © {datetime.now().year} BI Analytics Platform. All rights reserved.
                    </p>
                </div>
                
            </div>
        </body>
        </html>
        """
        
        # 4. Attach HTML body
        html_part = MIMEText(html_body, "html", "utf-8")
        message.attach(html_part)
        
        # 5. Attach PDF
        pdf_buffer.seek(0)
        pdf_data = pdf_buffer.read()
        
        pdf_attachment = MIMEApplication(pdf_data, _subtype="pdf")
        
        # Create safe filename
        safe_filename = "".join(
            c if c.isalnum() or c in (' ', '-', '_') else '_' 
            for c in dashboard_name
        ).strip()
        safe_filename = safe_filename[:50]  # Limit length
        filename = f"{safe_filename}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.pdf"
        
        pdf_attachment.add_header(
            'Content-Disposition',
            'attachment',
            filename=filename
        )
        message.attach(pdf_attachment)
        
        # 6. Send email
        await aiosmtplib.send(
            message,
            hostname=smtp_config["hostname"],
            port=smtp_config["port"],
            username=smtp_config["username"],
            password=smtp_config["password"],
            start_tls=True,
            use_tls=False,
            timeout=30
        )
        
        # 7. Return success info
        return {
            "success": True,
            "recipients": recipient_emails,
            "recipient_count": len(recipient_emails),
            "subject": subject,
            "filename": filename,
            "sent_at": datetime.now().isoformat()
        }
        
    except Exception as e:
        # Log error
        print(f"❌ Email sending failed: {str(e)}")
        raise Exception(f"Failed to send email: {str(e)}")


async def send_failure_notification(
    sender_email: str,
    sender_name: str,
    dashboard_id: int,
    error_message: str
):
    """Send notification to sender if PDF generation/sending fails."""
    try:
        smtp_config = get_smtp_runtime_config()
        message = MIMEMultipart()
        message["From"] = smtp_config["sender_email"]
        message["To"] = sender_email
        message["Subject"] = "Dashboard PDF Sharing Failed"
        
        html_body = f"""
        <html>
        <body style="font-family: Arial, sans-serif; padding: 20px;">
            <h2 style="color: #e74c3c;">Dashboard PDF Sharing Failed</h2>
            <p>Hi {sender_name},</p>
            <p>We encountered an error while trying to share your dashboard report (ID: {dashboard_id}).</p>
            <p><strong>Error:</strong> {error_message}</p>
            <p>Please try again or contact support if the issue persists.</p>
        </body>
        </html>
        """
        
        message.attach(MIMEText(html_body, "html"))
        
        await aiosmtplib.send(
            message,
            hostname=smtp_config["hostname"],
            port=smtp_config["port"],
            username=smtp_config["username"],
            password=smtp_config["password"],
            start_tls=True,
            timeout=15
        )
    except Exception as e:
        print(f"Failed to send failure notification: {str(e)}")


async def send_report_csv_email(
    recipient_emails: List[str],
    report_name: str,
    csv_content: str,
    sender_name: str,
    sender_email: str,
    custom_message: Optional[str] = None,
    custom_subject: Optional[str] = None
) -> dict:
    """
    Send report CSV via email to multiple recipients.
    
    Args:
        recipient_emails: List of validated email addresses
        report_name: Name of the report
        csv_content: CSV data as string
        sender_name: Name of the person sharing
        sender_email: Email of the person sharing
        custom_message: Optional custom message to include
        custom_subject: Optional custom subject line
    
    Returns:
        Dict with sending status and details
    """
    try:
        smtp_config = get_smtp_runtime_config()
        # 1. Prepare subject line
        today = datetime.now().strftime("%B %d, %Y")
        subject = custom_subject or f"{report_name} - Scheduled Report [{today}]"
        
        # 2. Create message
        message = MIMEMultipart("mixed")
        message["From"] = f"{sender_name} <{smtp_config['sender_email']}>"
        message["To"] = ", ".join(recipient_emails)
        message["Subject"] = subject
        message["Reply-To"] = sender_email
        
        # 3. Build HTML email body
        custom_msg_html = ""
        if custom_message:
            escaped_message = custom_message.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            escaped_message = escaped_message.replace("\n", "<br>")
            custom_msg_html = f"""
            <div style="background: #f0f4f8; padding: 15px; border-left: 4px solid #27ae60; margin: 15px 0;">
                <p style="margin: 0; font-style: italic;">{escaped_message}</p>
            </div>
            """
        
        html_body = f"""
        <!DOCTYPE html>
        <html>
        <head>
            <meta charset="UTF-8">
            <meta name="viewport" content="width=device-width, initial-scale=1.0">
        </head>
        <body style="margin: 0; padding: 0; font-family: 'Segoe UI', Arial, sans-serif; background-color: #f5f5f5;">
            <div style="max-width: 600px; margin: 20px auto; background: white; border-radius: 8px; overflow: hidden; box-shadow: 0 2px 8px rgba(0,0,0,0.1);">
                
                <!-- Header -->
                <div style="background: linear-gradient(135deg, #27ae60 0%, #2ecc71 100%); padding: 30px 20px; text-align: center;">
                    <h1 style="color: white; margin: 0; font-size: 24px; font-weight: 600;">
                        📊 Scheduled Report Delivered
                    </h1>
                </div>
                
                <!-- Content -->
                <div style="padding: 30px 20px;">
                    <p style="margin: 0 0 15px 0; font-size: 16px; color: #2c3e50; line-height: 1.6;">
                        Hi there,
                    </p>
                    
                    {custom_msg_html}
                    
                    <p style="margin: 15px 0; font-size: 15px; color: #34495e; line-height: 1.6;">
                        Your scheduled report <strong>{report_name}</strong> is attached to this email as a CSV file.
                    </p>
                    
                    <!-- Report Info Box -->
                    <div style="background: #f8f9fa; padding: 20px; border-radius: 6px; margin: 20px 0; border: 1px solid #e9ecef;">
                        <table style="width: 100%; border-collapse: collapse;">
                            <tr>
                                <td style="padding: 8px 0; color: #6c757d; font-size: 13px; font-weight: 600; width: 120px;">
                                    📈 REPORT
                                </td>
                                <td style="padding: 8px 0; color: #2c3e50; font-size: 14px;">
                                    {report_name}
                                </td>
                            </tr>
                            <tr>
                                <td style="padding: 8px 0; color: #6c757d; font-size: 13px; font-weight: 600;">
                                    📅 GENERATED
                                </td>
                                <td style="padding: 8px 0; color: #2c3e50; font-size: 14px;">
                                    {datetime.now().strftime("%B %d, %Y at %I:%M %p")}
                                </td>
                            </tr>
                            <tr>
                                <td style="padding: 8px 0; color: #6c757d; font-size: 13px; font-weight: 600;">
                                    📄 FORMAT
                                </td>
                                <td style="padding: 8px 0; color: #2c3e50; font-size: 14px;">
                                    CSV (Comma Separated Values)
                                </td>
                            </tr>
                            <tr>
                                <td style="padding: 8px 0; color: #6c757d; font-size: 13px; font-weight: 600;">
                                    👤 FROM
                                </td>
                                <td style="padding: 8px 0; color: #2c3e50; font-size: 14px;">
                                    {sender_name} ({sender_email})
                                </td>
                            </tr>
                        </table>
                    </div>
                    
                    <p style="margin: 20px 0 10px 0; font-size: 14px; color: #34495e;">
                        Open the attached CSV file with Excel, Google Sheets, or any spreadsheet application.
                    </p>
                </div>
                
                <!-- Footer -->
                <div style="background: #f8f9fa; padding: 20px; border-top: 1px solid #e9ecef;">
                    <p style="margin: 0; font-size: 12px; color: #6c757d; line-height: 1.5; text-align: center;">
                        This is a scheduled automated email from your Business Intelligence Analytics platform.<br>
                        To modify or cancel this schedule, visit your report settings.
                    </p>
                    <p style="margin: 10px 0 0 0; font-size: 11px; color: #adb5bd; text-align: center;">
                        © {datetime.now().year} BI Analytics Platform. All rights reserved.
                    </p>
                </div>
                
            </div>
        </body>
        </html>
        """
        
        # 4. Attach HTML body
        html_part = MIMEText(html_body, "html", "utf-8")
        message.attach(html_part)
        
        # 5. Attach CSV
        csv_attachment = MIMEText(csv_content, "csv", "utf-8")
        
        # Create safe filename
        safe_filename = "".join(
            c if c.isalnum() or c in (' ', '-', '_') else '_' 
            for c in report_name
        ).strip()
        safe_filename = safe_filename[:50]  # Limit length
        filename = f"{safe_filename}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
        
        csv_attachment.add_header(
            'Content-Disposition',
            'attachment',
            filename=filename
        )
        message.attach(csv_attachment)
        
        # 6. Send email with retry logic for AWS SES
        max_retries = 3
        retry_delay = 2  # seconds
        
        for attempt in range(max_retries):
            try:
                print(f"📧 Attempting to send email (attempt {attempt + 1}/{max_retries})...")
                await aiosmtplib.send(
                    message,
                    hostname=smtp_config["hostname"],
                    port=smtp_config["port"],
                    username=smtp_config["username"],
                    password=smtp_config["password"],
                    start_tls=True,
                    use_tls=False,
                    timeout=60  # Increased timeout for AWS SES connection
                )
                print(f"✅ Email sent successfully on attempt {attempt + 1}")
                break  # Success, exit retry loop
            except (aiosmtplib.errors.SMTPConnectTimeoutError, 
                    aiosmtplib.errors.SMTPReadTimeoutError,
                    asyncio.TimeoutError) as e:
                if attempt < max_retries - 1:
                    print(f"⚠️ SMTP connection timeout on attempt {attempt + 1}/{max_retries}. Retrying in {retry_delay}s...")
                    print(f"   Error: {str(e)}")
                    await asyncio.sleep(retry_delay)
                    retry_delay *= 2  # Exponential backoff
                else:
                    # Last attempt failed, raise the error with helpful message
                    error_msg = (
                        f"Failed to connect to AWS SES SMTP server after {max_retries} attempts. "
                        f"This could be due to:\n"
                        f"1. Network/firewall blocking SMTP connection to {smtp_config['hostname']}:{smtp_config['port']}\n"
                        f"2. AWS SES account restrictions or throttling\n"
                        f"3. Incorrect SMTP credentials\n"
                        f"4. AWS SES endpoint unreachable\n"
                        f"Last error: {str(e)}"
                    )
                    print(f"❌ {error_msg}")
                    raise Exception(error_msg)
            except Exception as e:
                # For other errors (auth, etc.), don't retry
                print(f"❌ SMTP error (non-retryable): {str(e)}")
                raise Exception(f"Failed to send report email: {str(e)}")
        
        # 7. Return success info
        return {
            "success": True,
            "recipients": recipient_emails,
            "recipient_count": len(recipient_emails),
            "subject": subject,
            "filename": filename,
            "sent_at": datetime.now().isoformat()
        }
        
    except Exception as e:
        print(f"❌ Report CSV email failed: {str(e)}")
        raise Exception(f"Failed to send report email: {str(e)}")


async def send_kb_ready_email(
    recipient_email: str,
    user_name: str,
    total_records: int,
) -> None:
    """
    Notify a user that their KB pipeline completed and the knowledge base is ready.
    Fire-and-forget — callers should wrap in try/except.
    """
    smtp_config = get_smtp_runtime_config()
    subject = "Your Knowledge Base is Ready"
    now = datetime.now().strftime("%B %d, %Y at %I:%M %p")

    html_body = f"""
    <!DOCTYPE html>
    <html>
    <head><meta charset="UTF-8"></head>
    <body style="margin:0;padding:0;font-family:'Segoe UI',Arial,sans-serif;background:#f5f5f5;">
      <div style="max-width:600px;margin:20px auto;background:white;border-radius:8px;overflow:hidden;box-shadow:0 2px 8px rgba(0,0,0,0.1);">
        <div style="background:linear-gradient(135deg,#10b981 0%,#059669 100%);padding:30px 20px;text-align:center;">
          <h1 style="color:white;margin:0;font-size:24px;font-weight:600;">Knowledge Base Ready</h1>
        </div>
        <div style="padding:30px 20px;">
          <p style="font-size:16px;color:#2c3e50;">Hi {user_name},</p>
          <p style="font-size:15px;color:#34495e;line-height:1.6;">
            Your knowledge base pipeline has completed successfully.
            <strong>{total_records} knowledge records</strong> are now available and ready to query.
          </p>
          <div style="background:#f0fdf4;border:1px solid #bbf7d0;border-radius:6px;padding:20px;margin:20px 0;">
            <p style="margin:0 0 12px 0;font-weight:600;color:#166534;">Next steps</p>
            <ul style="margin:0;padding-left:20px;color:#15803d;line-height:1.8;">
              <li>Start asking technical questions about your data in the chat</li>
              <li>Explore your schema and table recommendations</li>
              <li>Run queries to validate the knowledge base output</li>
            </ul>
          </div>
          <p style="font-size:13px;color:#6b7280;">Completed on {now}</p>
        </div>
        <div style="background:#f8f9fa;padding:16px 20px;border-top:1px solid #e9ecef;text-align:center;">
          <p style="margin:0;font-size:12px;color:#6b7280;">
            This is an automated notification from your BI Analytics platform.
          </p>
        </div>
      </div>
    </body>
    </html>
    """

    message = MIMEMultipart("alternative")
    message["From"] = smtp_config["sender_email"]
    message["To"] = recipient_email
    message["Subject"] = subject
    message.attach(MIMEText(html_body, "html", "utf-8"))

    await aiosmtplib.send(
        message,
        hostname=smtp_config["hostname"],
        port=smtp_config["port"],
        username=smtp_config["username"],
        password=smtp_config["password"],
        start_tls=True,
        use_tls=False,
        timeout=30,
    )
    print(f"✅ KB ready notification sent to {recipient_email} ({total_records} records)")
