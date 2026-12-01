import logging
import json
from typing import Any
from cryptography.fernet import Fernet, InvalidToken
from config.settings import ENCRYPTION_KEY

logger = logging.getLogger(__name__)

# Initialize encryption
cipher_suite = Fernet(ENCRYPTION_KEY.encode())

def encrypt_value(value: Any) -> str:
    """Encrypt an arbitrary JSON-serializable value."""
    serialized = json.dumps(value)
    return cipher_suite.encrypt(serialized.encode()).decode()


def decrypt_value(encrypted_value: str) -> Any:
    """Decrypt an arbitrary JSON-serialized value."""
    try:
        decrypted = cipher_suite.decrypt(encrypted_value.encode()).decode()
        return json.loads(decrypted)
    except InvalidToken:
        logger.error("Failed to decrypt value: invalid token or wrong encryption key.")
        raise ValueError("Could not decrypt value. The encryption key may have changed.")
    except json.JSONDecodeError:
        logger.error("Failed to decode decrypted value as JSON.")
        raise ValueError("Could not decode decrypted value.")
    except Exception as e:
        logger.error(f"Unexpected error decrypting value: {e}")
        raise ValueError(f"Could not decrypt value: {e}")


def encrypt_password(password: str) -> str:
    """Encrypts a password using Fernet symmetric encryption."""
    return cipher_suite.encrypt(password.encode()).decode()

def decrypt_password(encrypted_password: str) -> str:
    """Decrypts a password using Fernet symmetric encryption."""
    try:
        return cipher_suite.decrypt(encrypted_password.encode()).decode()
    except InvalidToken:
        logger.error("Failed to decrypt password: invalid token or wrong encryption key.")
        raise ValueError("Could not decrypt connection password. The encryption key may have changed.")
    except Exception as e:
        logger.error(f"Unexpected error decrypting password: {e}")
        raise ValueError(f"Could not decrypt connection password: {e}")
