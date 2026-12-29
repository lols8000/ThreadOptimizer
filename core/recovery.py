"""Read one matching Kernel-Power record at launch. Never read dump contents."""
import pywintypes
import win32evtlog as events

from core.observability import get_logger

logger = get_logger("recovery")
WATCHDOG_QUERY = (
    "*[System[Provider[@Name='Microsoft-Windows-Kernel-Power'] and EventID=41 "
    "and TimeCreated[timediff(@SystemTime) <= 86400000]] "
    "and EventData[Data[@Name='BugcheckCode']=307]]"
)


def recent_watchdog():
    """Three states. If Windows denies the query, offer observation until manual review."""
    try:
        query = events.EvtQuery("System", events.EvtQueryChannelPath | events.EvtQueryReverseDirection,
                                WATCHDOG_QUERY)
        try:
            matches = events.EvtNext(query, 1, 1000, 0)
            for match in matches:
                match.Close()
            return bool(matches)
        finally:
            query.Close()
    except (pywintypes.error, OSError) as error:
        if getattr(error, "winerror", None) == 259:  # ERROR_NO_MORE_ITEMS
            return False
        logger.warning("watchdog_history_unavailable code=%s", getattr(error, "winerror", None))
        return None
