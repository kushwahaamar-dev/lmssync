#!/usr/bin/env python3
"""Canvas to Outlook Task Sync - CLI Entry Point."""

import argparse
import json
import logging
import sys
from pathlib import Path

if __name__ == "__main__" and __package__ is None:
    sys.path.insert(0, str(Path(__file__).parent.parent))

from config.settings import ConfigurationError, load_settings
from src.canvas.client import CanvasAPIError, CanvasClient
from src.outlook.client import AuthenticationError, GraphAPIError, OutlookClient
from src.storage.state_store import StateStore
from src.sync.engine import SyncEngine


class JSONFormatter(logging.Formatter):
    """JSON formatter for structured logging output."""

    def format(self, record: logging.LogRecord) -> str:
        log_data = {
            "timestamp": self.formatTime(record),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if record.exc_info:
            log_data["exception"] = self.formatException(record.exc_info)
        return json.dumps(log_data)


def setup_logging(verbose: bool = False, json_logs: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    formatter = (
        JSONFormatter()
        if json_logs
        else logging.Formatter(
            fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
    )
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(formatter)

    root_logger = logging.getLogger()
    root_logger.setLevel(level)
    root_logger.handlers.clear()
    root_logger.addHandler(handler)

    for noisy in ("urllib3", "msal", "requests"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Sync Canvas LMS assignments to Microsoft Outlook Tasks",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="store_true", help="Show version information and exit")
    parser.add_argument("--dry-run", action="store_true", help="Preview changes without modifying")
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable verbose/debug logging")
    parser.add_argument("--env", type=Path, help="Path to .env file")
    parser.add_argument("--reset-auth", action="store_true", help="Clear cached Microsoft tokens")
    parser.add_argument("--status", action="store_true", help="Show sync status without syncing")
    parser.add_argument("--health", action="store_true", help="Check Canvas & Graph API connectivity")
    parser.add_argument("--courses", action="store_true", help="List enrolled Canvas courses")
    parser.add_argument("--json-logs", action="store_true", help="Output logs in JSON format")
    return parser.parse_args()


def show_status(state_store: StateStore) -> None:
    logger = logging.getLogger(__name__)
    total = state_store.count(include_archived=True)
    active = state_store.count(include_archived=False)
    states = state_store.get_all(include_archived=False)
    submitted = sum(1 for s in states if s.was_submitted)

    logger.info(
        f"Sync Status | total={total} active={active} archived={total - active} "
        f"submitted={submitted} pending={active - submitted}"
    )


def show_version() -> None:
    print("Canvas to Outlook Task Sync\nVersion: 1.0.0\nPython:  3.10+\nLicense: MIT")


def health_check(canvas_client: CanvasClient, outlook_client: OutlookClient) -> bool:
    logger = logging.getLogger(__name__)
    all_passed = True
    try:
        courses = canvas_client.get_active_courses()
        logger.info(f"Canvas API: OK ({len(courses)} active courses)")
    except Exception as e:
        logger.error(f"Canvas API: FAILED - {e}")
        all_passed = False

    try:
        task_lists = outlook_client.get_task_lists()
        logger.info(f"Microsoft Graph: OK ({len(task_lists)} task lists)")
    except Exception as e:
        logger.error(f"Microsoft Graph: FAILED - {e}")
        all_passed = False

    return all_passed


def list_courses(canvas_client: CanvasClient) -> None:
    logger = logging.getLogger(__name__)
    courses = canvas_client.get_active_courses()
    if not courses:
        logger.info("No active courses found.")
        return
    for course in courses:
        logger.info(f"  [{course.code}] {course.name} (ID: {course.id})")
    logger.info(f"Total: {len(courses)} active courses")


def main() -> int:
    args = parse_args()
    if args.version:
        show_version()
        return 0

    setup_logging(verbose=args.verbose, json_logs=args.json_logs)
    logger = logging.getLogger(__name__)

    try:
        settings = load_settings(env_file=args.env)
    except ConfigurationError as e:
        logger.error(f"Configuration error: {e}")
        return 1

    if args.reset_auth and settings.microsoft.token_cache_path:
        token_path = settings.microsoft.token_cache_path
        if token_path.exists():
            token_path.unlink()

    state_store = StateStore(settings.storage.database_path)
    if args.status:
        try:
            show_status(state_store)
            return 0
        finally:
            state_store.close()

    canvas_client = None
    outlook_client = None
    try:
        canvas_client = CanvasClient(
            base_url=settings.canvas.base_url,
            access_token=settings.canvas.access_token,
            max_retries=settings.sync.max_retries,
        )
        outlook_client = OutlookClient(
            client_id=settings.microsoft.client_id,
            tenant_id=settings.microsoft.tenant_id,
            redirect_uri=settings.microsoft.redirect_uri,
            scopes=settings.microsoft.scopes,
            token_cache_path=settings.microsoft.token_cache_path,
            max_retries=settings.sync.max_retries,
        )
        try:
            outlook_client.authenticate()
        except AuthenticationError as e:
            logger.error(f"Microsoft authentication failed: {e}")
            return 1

        if args.courses:
            list_courses(canvas_client)
            return 0
        if args.health:
            return 0 if health_check(canvas_client, outlook_client) else 1

        engine = SyncEngine(
            canvas_client=canvas_client,
            outlook_client=outlook_client,
            state_store=state_store,
            task_list_name=settings.sync.task_list_name,
            dry_run=args.dry_run or settings.sync.dry_run,
            max_retries=settings.sync.max_retries,
            retry_delay=settings.sync.retry_delay_seconds,
            batch_size=settings.sync.batch_size,
        )
        stats = engine.sync()
        logger.info(str(stats))
        return 1 if stats.errors > 0 else 0
    except (CanvasAPIError, GraphAPIError) as e:
        logger.error(f"API error: {e}")
        return 1
    except KeyboardInterrupt:
        logger.info("Sync interrupted by user")
        return 130
    except Exception as e:
        logger.error(f"Unexpected error: {e}", exc_info=True)
        return 1
    finally:
        if canvas_client:
            canvas_client.close()
        if outlook_client:
            outlook_client.close()
        state_store.close()


if __name__ == "__main__":
    sys.exit(main())
