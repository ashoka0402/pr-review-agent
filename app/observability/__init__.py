"""
Observability module for logging, metrics, and error tracking.

This module provides:
- Structured logging setup
- Performance metrics collection
- Error tracking and reporting
"""

from app.observability.errors import ErrorTracker, capture_exception, get_error_tracker
from app.observability.logging import LogContext, get_logger, setup_logging
from app.observability.metrics import MetricsCollector, get_metrics_collector, record_metric

__all__ = [
    "setup_logging",
    "get_logger",
    "LogContext",
    "MetricsCollector",
    "get_metrics_collector",
    "record_metric",
    "ErrorTracker",
    "get_error_tracker",
    "capture_exception",
]
