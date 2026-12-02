"""Output trimming helpers."""

from trimming.models import TrimmedResult
from trimming.trimmer import trim_result
from trimming.store import ResultStore, expand
from trimming.metrics import (
    count_tokens,
    report_trim_metrics,
    add_metric_hook,
    clear_metric_hooks,
)

__all__ = [
    "TrimmedResult",
    "trim_result",
    "ResultStore",
    "expand",
    "count_tokens",
    "report_trim_metrics",
    "add_metric_hook",
    "clear_metric_hooks",
]
