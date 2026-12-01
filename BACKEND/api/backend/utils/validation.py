"""
Email validation utilities.
"""
import json
import re
import asyncio
from typing import List, Tuple


def extract_emails_from_text(text: str) -> List[str]:
    """
    Extract email addresses from text using regex pattern.
    
    Args:
        text: Text to search for email addresses
    
    Returns:
        List of unique email addresses found
    """
    if not text:
        return []
    
    # Email regex pattern
    email_pattern = r'[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}'
    matches = re.findall(email_pattern, text)
    
    # Return unique emails, preserving order
    seen = set()
    unique_emails = []
    for email in matches:
        email_lower = email.lower()
        if email_lower not in seen:
            seen.add(email_lower)
            unique_emails.append(email)
    
    return unique_emails


def extract_primary_email(email_str: str) -> str:
    """
    Extract primary email from JSON array or return as-is.
    Handles cases where notificationemail is stored as '["email@example.com"]'.
    
    Args:
        email_str: Email string that might be JSON array or plain email
        
    Returns:
        Primary email address as string
    """
    if not email_str:
        return ""
    if email_str.startswith('['):
        try:
            parsed = json.loads(email_str)
            if isinstance(parsed, list) and len(parsed) > 0:
                return parsed[0]
        except json.JSONDecodeError:
            pass
    return email_str


async def validate_and_filter_emails(
    email_list: List[str],
    check_deliverability: bool = True
) -> Tuple[List[str], List[str]]:
    """
    Validate email addresses and separate valid from invalid.
    Runs validation in a thread to avoid blocking the event loop during MX lookups.
    
    Args:
        email_list: List of email addresses to validate
        check_deliverability: Whether to check MX records (slower but more accurate)
    
    Returns:
        Tuple of (valid_emails, invalid_emails)
    """
    from email_validator import validate_email, EmailNotValidError
    
    def _sync_validate(emails: List[str]) -> Tuple[List[str], List[str]]:
        """Synchronous validation to run in thread."""
        valid = []
        invalid = []
        for email_str in emails:
            try:
                validated = validate_email(
                    email_str.strip(),
                    check_deliverability=check_deliverability
                )
                valid.append(validated.normalized)
            except EmailNotValidError as e:
                invalid.append(email_str)
                print(f"Invalid email '{email_str}': {str(e)}")
            except Exception as e:
                invalid.append(email_str)
                print(f"Error validating email '{email_str}': {str(e)}")
        return valid, invalid
    
    # Run blocking validation in thread to avoid blocking event loop
    valid_emails, invalid_emails = await asyncio.to_thread(_sync_validate, email_list)
    
    return valid_emails, invalid_emails
