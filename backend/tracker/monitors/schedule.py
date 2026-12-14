"""Pure refresh policy shared by batch collectors and per-subject monitors."""
from dataclasses import dataclass, replace
from datetime import datetime, timedelta


def needs_retry(observation):
    status = observation.get('status')
    if status != 'partial':
        return status == 'error'
    scopes = observation.get('scope_checks')
    # Unscoped partial checks (such as security enrichment) remain retryable.
    return not scopes or any(scope['status'] == 'error' for scope in scopes.values())


@dataclass(frozen=True)
class Schedule:
    interval_seconds: int
    retry_seconds: int = 300
    max_retry_seconds: int = 3600

    def __post_init__(self):
        for value in (self.interval_seconds, self.retry_seconds, self.max_retry_seconds):
            if type(value) is not int or not 1 <= value <= 604800:
                raise ValueError('refresh delays must be integers in 1..604800')
        if self.retry_seconds > self.max_retry_seconds:
            raise ValueError('refresh retry must not exceed its maximum')

    def override(self, values):
        if not isinstance(values, dict) or set(values) - {
            'interval_seconds', 'retry_seconds', 'max_retry_seconds'
        }:
            raise ValueError('unknown refresh setting')
        return replace(self, **values)

    def delay(self, failures=0):
        if failures <= 0:
            return self.interval_seconds
        return min(self.retry_seconds * 2 ** min(failures - 1, 20), self.max_retry_seconds)

    def deadline(self, previous):
        stamp = previous.get('attempted_at') or previous.get('checked_at')
        failures = (max(1, previous.get('failures', 0))
                    if needs_retry(previous) else 0)
        try:
            previous_at = datetime.fromisoformat(stamp)
            if previous_at.tzinfo is not None:
                return previous_at, previous_at + timedelta(seconds=self.delay(failures))
        except (ValueError, TypeError, OverflowError):
            pass
        return None

    def due(self, previous, fingerprint, now):
        if previous.get('fingerprint') != fingerprint:
            return True
        timing = self.deadline(previous)
        return timing is None or now >= timing[1] or timing[0] - now > timedelta(minutes=5)
