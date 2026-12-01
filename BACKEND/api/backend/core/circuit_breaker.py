import logging
from datetime import datetime, timedelta

logger = logging.getLogger(__name__)

class CircuitBreaker:
    def __init__(self, failure_threshold=3, cooldown_minutes=5):
        self._failures = {}
        self._tripped_at = {}
        self.threshold = failure_threshold
        self.cooldown = timedelta(minutes=cooldown_minutes)
    
    def is_open(self, connection_id: int) -> bool:
        if connection_id not in self._tripped_at:
            return False
        # auto-reset after cooldown
        if datetime.utcnow() - self._tripped_at[connection_id] > self.cooldown:
            self.reset(connection_id)
            return False
        return True
    
    def record_failure(self, connection_id: int):
        self._failures[connection_id] = self._failures.get(connection_id, 0) + 1
        if self._failures[connection_id] >= self.threshold:
            if connection_id not in self._tripped_at:
                self._tripped_at[connection_id] = datetime.utcnow()
                logger.warning(f"Circuit breaker OPEN for connection {connection_id}")
    
    def record_success(self, connection_id: int):
        self._failures.pop(connection_id, None)
        self._tripped_at.pop(connection_id, None)
    
    def reset(self, connection_id: int):
        self._failures.pop(connection_id, None)
        self._tripped_at.pop(connection_id, None)

circuit_breaker = CircuitBreaker()
