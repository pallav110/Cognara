from datetime import datetime

# Simple logging function
def log_error(message: str, error: Exception = None):
    """Log error messages to console"""
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if error:
        print(f"[{timestamp}] ERROR: {message} - {str(error)}")
    else:
        print(f"[{timestamp}] ERROR: {message}")