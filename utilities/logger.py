from __future__ import annotations

import html
import json
import logging
import multiprocessing
import re
import shutil
import threading
from collections.abc import Iterable
from logging.handlers import QueueHandler, QueueListener, RotatingFileHandler
from typing import Optional

from simple_logger.logger import DuplicateFilter, RedactingFilter, WrapperLogFormatter

from utilities.data_collector import redact_secret

LOGGER = logging.getLogger(__name__)

_REDACTED_VALUE = "***"

_REGISTERED_SECRETS_LOCK = threading.Lock()
_registered_secrets: tuple[str, ...] = ()
_registered_bounded_patterns: tuple[re.Pattern[str], ...] = ()

# Credential keys whose value must never reach the console or the log file. simple_logger ships the
# redaction filter, so masking belongs on the handlers every record passes through - not in the
# individual writers that happen to remember it.
#
# Two groups, because a key is only a credential when it is assigned: RedactingFilter masks the next
# token after any match, so a bare "secret" would also eat the value in a message such as
# "Storing Secret auto-abc123 in fixture store". Assignment keys therefore require a ':' or '=' and
# a value, while "bearer" keeps the prefix form for "Authorization: Bearer <jwt>".
_ASSIGNMENT_LOG_KEYS: list[str] = [
    "password",
    "passphrase",
    "secret",
    "token",
    "api_key",
    "api-key",
    "apikey",
    "authorization",
]
# Minimum length for unrestricted literal substring registration; shorter values (such as "a" or
# "123") use bounded-token matching so they are still masked without corrupting unrelated words.
_MIN_REGISTERED_SECRET_LEN = 4
# Common credential keywords that must use bounded-token matching rather than global literal
# substring replacement, preventing ordinary compound identifiers from being corrupted.
_EXCLUDED_LITERAL_SECRETS: frozenset[str] = frozenset({*_ASSIGNMENT_LOG_KEYS, "pass"})
# "Authorization: Bearer <jwt>" and "Authorization: Basic <base64>" put the credential after the
# scheme, but a bare "basic" is ordinary prose ("basic pod info"), so only bearer stands alone.
_PREFIX_LOG_PATTERNS: list[str] = [
    r"(?P<label>\bauthorization\b\W+(?:bearer|basic)\s+)\S+",
    r"(?P<label>\bbearer\s+)\S+",
    r"(?P<label>--(?:password|passphrase|token|secret|api-key)\s+)\S+",
    r"(?P<label>https?://[^/\s:@]+:)[^@\s/]+(?=@)",
]
_COMPILED_PREFIX_LOG_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(pattern, flags=re.IGNORECASE) for pattern in _PREFIX_LOG_PATTERNS
)
# Value forms matched after an assignment key. The scheme form comes first because "authorization"
# is also an assignment key. Backslash-escaped quotes use non-greedy matching so adjacent escaped
# fields stay intact, and unquoted values exclude '{' and '[' so nested JSON objects preserve their
# structure while their inner credential values still get masked.
_ASSIGNMENT_VALUE_PATTERN = (
    r"(?:(?:bearer|basic)\s+\S+"
    r"|[bBuUrR]{0,2}'(?:[^'\\]|\\.)*'"
    r'|[bBuUrR]{0,2}"(?:[^"\\]|\\.)*"'
    r'|\\"(?:[^"\\]|\\.)*?\\"'
    r"|\\'(?:[^'\\]|\\.)*?\\'"
    r"|&quot;(?:[^&]|&(?!quot;))*&quot;"
    r"|&apos;(?:[^&]|&(?!apos;))*&apos;"
    r"|[^\s,'\"{}\[\]]+)"
)
_COMPILED_ASSIGNMENT_LOG_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(
        rf"((?:\\?['\"]|&quot;|&apos;)?{pattern}(?:\\?['\"]|&quot;|&apos;)?\s*[:=]\s*){_ASSIGNMENT_VALUE_PATTERN}",
        flags=re.IGNORECASE,
    )
    for pattern in _ASSIGNMENT_LOG_KEYS
)


def _secret_variants(secret: str) -> tuple[str, ...]:
    """Return raw and escaped string representations of a secret.

    Args:
        secret (str): Raw secret string.

    Returns:
        tuple[str, ...]: Raw, HTML-escaped, backslash-escaped, Python-repr, and JSON-escaped forms.
    """
    return (
        secret,
        html.escape(secret, quote=True),
        secret.replace("\\", "\\\\"),
        repr(secret)[1:-1],
        json.dumps(secret)[1:-1],
    )


def register_redacted_secrets(secrets: Iterable[str]) -> None:
    """Register secret strings for redaction across logs and test reports.

    Secrets shorter than ``_MIN_REGISTERED_SECRET_LEN`` (after stripping whitespace) or matching
    common credential keywords in ``_EXCLUDED_LITERAL_SECRETS`` are compiled as bounded-token
    patterns so standalone values are still masked without corrupting surrounding words. Longer
    non-keyword secrets are registered for unrestricted literal replacement. For each secret, raw,
    HTML-escaped, backslash-escaped, Python-repr, and JSON-escaped representations are stored
    longest-first so longer secrets mask before shorter substrings.

    Args:
        secrets (Iterable[str]): Secret strings to register for masking.
    """
    literal_candidates: set[str] = set()
    bounded_candidates: set[str] = set()
    for secret in secrets:
        stripped = secret.strip()
        if not stripped:
            continue
        variants = _secret_variants(secret=secret)
        if len(stripped) < _MIN_REGISTERED_SECRET_LEN or stripped.lower() in _EXCLUDED_LITERAL_SECRETS:
            bounded_candidates.update(variants)
        else:
            literal_candidates.update(variants)

    if not literal_candidates and not bounded_candidates:
        return

    with _REGISTERED_SECRETS_LOCK:
        global _registered_secrets, _registered_bounded_patterns
        if literal_candidates:
            merged = set(_registered_secrets) | literal_candidates
            _registered_secrets = tuple(sorted(merged, key=lambda value: (-len(value), value)))
        if bounded_candidates:
            existing_by_pattern = {pattern.pattern: pattern for pattern in _registered_bounded_patterns}
            for variant in bounded_candidates:
                regex_str = rf"(?<![A-Za-z0-9_]){re.escape(variant)}(?![A-Za-z0-9_])"
                if regex_str not in existing_by_pattern:
                    existing_by_pattern[regex_str] = re.compile(regex_str)
            _registered_bounded_patterns = tuple(
                existing_by_pattern[key] for key in sorted(existing_by_pattern, key=lambda value: (-len(value), value))
            )


def redact_credentials(text: str) -> str:
    """Mask credential patterns and registered secrets in text.

    Pattern-based redaction runs first so credential key names remain intact while their assigned
    values are masked. Registered literal secrets are replaced next, followed by bounded-token
    patterns for short and keyword-valued secrets.

    Args:
        text (str): Text that may contain credentials.

    Returns:
        str: Text with credential patterns and registered secrets masked.
    """
    for prefix_pattern in _COMPILED_PREFIX_LOG_PATTERNS:
        text = prefix_pattern.sub(r"\g<label>*****", text)
    for assignment_pattern in _COMPILED_ASSIGNMENT_LOG_PATTERNS:
        text = assignment_pattern.sub(r"\1*****", text)

    with _REGISTERED_SECRETS_LOCK:
        registered = _registered_secrets
        bounded_patterns = _registered_bounded_patterns

    for secret in registered:
        text = redact_secret(text=text, secret=secret)
    for bounded_pattern in bounded_patterns:
        text = bounded_pattern.sub(_REDACTED_VALUE, text)
    return text


class _CredentialRedactingFilter(RedactingFilter):
    """RedactingFilter that masks assigned values, not every word after a keyword."""

    def redact(self, msg: str) -> str:
        """Replace credential values in a log record.

        Args:
            msg (str): Rendered log message.

        Returns:
            str: The message with credential values replaced.
        """
        return redact_credentials(msg)

    def filter(self, record: logging.LogRecord) -> bool:
        """Redact credentials from a log record's message, exception, and stack info.

        Args:
            record (logging.LogRecord): Log record passing through the handler.

        Returns:
            bool: Always True so the sanitized record continues to be emitted.
        """
        if record.args:
            record.msg = self.redact(record.getMessage())
            record.args = None
        else:
            record.msg = self.redact(str(record.msg))

        if record.exc_info and not record.exc_text:
            record.exc_text = self.redact(logging.Formatter().formatException(record.exc_info))
            record.exc_info = None
        elif isinstance(record.exc_text, str):
            record.exc_text = self.redact(record.exc_text)

        if isinstance(record.stack_info, str):
            record.stack_info = self.redact(record.stack_info)

        return True


def setup_logging(log_level: int, log_file: str = "/tmp/pytest-tests.log") -> QueueListener:
    """
    Setup basic/root logging using QueueHandler/QueueListener
    to consolidate log messages into a single stream to be written to multiple outputs.

    Args:
        log_level (int): log level
        log_file (str): logging output file

    Returns:
        QueueListener: Process monitoring the log Queue

    Eg:
       root QueueHandler ┐                         ┌> StreamHandler
                         ├> Queue -> QueueListener ┤
      basic QueueHandler ┘                         └> FileHandler
    """
    basic_log_formatter = logging.Formatter(fmt="%(message)s")
    root_log_formatter = WrapperLogFormatter(
        fmt="%(asctime)s %(name)s %(log_color)s%(levelname)s%(reset)s %(message)s",
        log_colors={
            "DEBUG": "cyan",
            "INFO": "green",
            "WARNING": "yellow",
            "ERROR": "red",
            "CRITICAL": "red,bg_white",
        },
        secondary_log_colors={},
    )

    console_handler = logging.StreamHandler()
    log_file_handler = RotatingFileHandler(filename=log_file, maxBytes=100 * 1024 * 1024, backupCount=20)

    redacting_filter = _CredentialRedactingFilter(patterns=[*_PREFIX_LOG_PATTERNS, *_ASSIGNMENT_LOG_KEYS])
    console_handler.addFilter(filter=redacting_filter)
    log_file_handler.addFilter(filter=redacting_filter)

    log_queue = multiprocessing.Queue(maxsize=-1)  # type: ignore[var-annotated]
    log_listener = QueueListener(
        log_queue,
        log_file_handler,
        console_handler,
    )

    basic_log_queue_handler = QueueHandler(queue=log_queue)
    basic_log_queue_handler.set_name(name="basic")
    basic_log_queue_handler.setFormatter(fmt=basic_log_formatter)

    basic_logger = logging.getLogger("basic")
    basic_logger.setLevel(level=log_level)
    basic_logger.addHandler(hdlr=basic_log_queue_handler)

    root_log_queue_handler = QueueHandler(queue=log_queue)
    root_log_queue_handler.set_name(name="root")
    root_log_queue_handler.setFormatter(fmt=root_log_formatter)

    root_logger = logging.getLogger()
    root_logger.setLevel(level=log_level)
    root_logger.addHandler(hdlr=root_log_queue_handler)
    root_logger.addFilter(filter=DuplicateFilter())

    root_logger.propagate = False
    basic_logger.propagate = False

    # Suppress noisy paramiko transport errors during tests
    # Setting to CRITICAL suppresses ERROR messages (connection resets, SSHException tracebacks)
    # while NullHandler prevents any output and propagate=False stops parent loggers from seeing it
    paramiko_transport_logger = logging.getLogger("paramiko.transport")
    paramiko_transport_logger.setLevel(logging.CRITICAL)
    paramiko_transport_logger.propagate = False
    paramiko_transport_logger.addHandler(logging.NullHandler())

    log_listener.start()
    return log_listener


def separator(symbol_: str, val: Optional[str] = None) -> str:
    terminal_width = shutil.get_terminal_size(fallback=(120, 40))[0]
    if not val:
        return f"{symbol_ * terminal_width}"

    sepa = int((terminal_width - len(val) - 2) // 2)
    return f"{symbol_ * sepa} {val} {symbol_ * sepa}"
