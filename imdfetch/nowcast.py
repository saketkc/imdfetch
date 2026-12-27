"""IMD nowcast alerts, read from NDMA's public SACHET CAP feed."""

import logging
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import List, Optional, Tuple
from xml.etree import ElementTree

from .constants import NOWCAST_MAX_HOURS, SACHET_ALERT_PREFIX, SACHET_RSS_URL
from .exceptions import DataParsingError, IMDWeatherError
from .http import verified_get
from .weather import Nowcast, NowcastReport

logger = logging.getLogger(__name__)

_CAP_NS = "urn:oasis:names:tc:emergency:cap:1.2"
_CAP = {"cap": _CAP_NS}


def _text(element: ElementTree.Element, tag: str) -> str:
    return (element.findtext(f"cap:{tag}", namespaces=_CAP) or "").strip()


def _cap_root(xml: bytes) -> ElementTree.Element:
    try:
        root = ElementTree.fromstring(xml)
    except ElementTree.ParseError as e:
        raise DataParsingError(f"Malformed CAP document: {e}")
    if root.tag != f"{{{_CAP_NS}}}alert":
        raise DataParsingError(f"Not a CAP 1.2 alert: {root.tag}")
    return root


def _references(root: ElementTree.Element) -> List[str]:
    """Identifiers of earlier messages this one replaces or withdraws."""
    # CAP references are space-separated "sender,identifier,sent" triples.
    return [
        ref.split(",")[1]
        for ref in _text(root, "references").split()
        if ref.count(",") == 2
    ]


def _nowcast_from_root(root: ElementTree.Element) -> Optional[Nowcast]:
    if _text(root, "status") != "Actual" or _text(root, "msgType") not in (
        "Alert",
        "Update",
    ):
        return None

    infos = root.findall("cap:info", _CAP)
    if not infos:
        raise DataParsingError("CAP alert has no info block")
    info = next((i for i in infos if _text(i, "language").startswith("en")), infos[0])

    # CAP defines a missing effective time as the time the message was sent.
    effective = _text(info, "effective") or _text(root, "sent")
    expires = _text(info, "expires")
    try:
        end = datetime.fromisoformat(expires)
        if end.tzinfo is None:
            raise ValueError("timestamps have no UTC offset")
        duration = end - datetime.fromisoformat(effective)
    except (ValueError, TypeError) as e:
        raise DataParsingError(f"Unusable CAP validity times: {e}")
    # ponytail: duration is CAP's only nowcast marker; tune NOWCAST_MAX_HOURS
    if duration > timedelta(hours=NOWCAST_MAX_HOURS):
        return None

    return Nowcast(
        headline=_text(info, "headline"),
        event=_text(info, "event"),
        severity=_text(info, "severity"),
        sender=_text(root, "sender"),
        area="; ".join(_text(a, "areaDesc") for a in info.findall("cap:area", _CAP)),
        effective=effective,
        expires=expires,
        identifier=_text(root, "identifier"),
        msg_type=_text(root, "msgType"),
    )


def parse_cap_alert(xml: bytes) -> Optional[Nowcast]:
    """Build a Nowcast from a CAP document.

    Returns:
        The Nowcast, or None for a valid message that is not a real nowcast
        (a cancellation, a test, or a long-range warning).

    Raises:
        DataParsingError: If the document cannot be interpreted.
    """
    return _nowcast_from_root(_cap_root(xml))


def _may_be_recent(item: ElementTree.Element, cutoff: datetime) -> bool:
    """False only for an item that is clearly too old; unclear dates get checked."""
    try:
        published = parsedate_to_datetime(item.findtext("pubDate") or "")
    except (TypeError, ValueError):
        return True
    return published.tzinfo is None or published >= cutoff


def _recent_imd_links(feed: bytes, now: datetime) -> List[str]:
    """Links for IMD items recent enough that their nowcast could still be valid."""
    try:
        items = ElementTree.fromstring(feed).findall("./channel/item")
    except ElementTree.ParseError as e:
        raise DataParsingError(f"Malformed SACHET feed: {e}")
    # The live feed always lists its latest items, so none means a bad response.
    if not items:
        raise DataParsingError("SACHET feed contained no alert items")

    cutoff = now - timedelta(hours=NOWCAST_MAX_HOURS)
    links = [
        (item.findtext("link") or "").strip()
        for item in items
        if "IMD" in (item.findtext("author") or "") and _may_be_recent(item, cutoff)
    ]
    return [link for link in links if link.startswith(SACHET_ALERT_PREFIX)]


def _fetch_alert(link: str) -> Tuple[List[str], Optional[Nowcast]]:
    root = _cap_root(verified_get(link).content)
    return _references(root), _nowcast_from_root(root)


def _is_in_effect(alert: Nowcast, now: datetime) -> bool:
    return (
        datetime.fromisoformat(alert.effective)
        <= now
        < datetime.fromisoformat(alert.expires)
    )


def _matches_area(alert: Nowcast, area: Optional[str]) -> bool:
    if not area:
        return True
    pattern = rf"\b{re.escape(area.strip())}\b"
    return re.search(pattern, alert.area, re.IGNORECASE) is not None


def fetch_nowcasts(area: Optional[str] = None) -> NowcastReport:
    """Return IMD nowcasts in effect now, optionally for a named area.

    Alerts replaced or cancelled by a later message are dropped. The feed lists
    only its latest items, so a very active period can push older alerts out.

    Raises:
        NetworkError: If the feed cannot be reached, or no alert could be.
        DataParsingError: If the feed is unusable, or no alert could be read.
    """
    now = datetime.now(timezone.utc)
    feed = verified_get(SACHET_RSS_URL).content
    links = _recent_imd_links(feed, now)

    alerts: List[Nowcast] = []
    replaced = set()
    errors: List[IMDWeatherError] = []
    with ThreadPoolExecutor(max_workers=8) as executor:
        futures = [executor.submit(_fetch_alert, link) for link in links]
        for link, future in zip(links, futures):
            try:
                references, alert = future.result()
            except IMDWeatherError as e:
                logger.warning("Could not read SACHET alert %s: %s", link, e)
                errors.append(e)
                continue
            replaced.update(references)
            if alert is not None:
                alerts.append(alert)
    if links and len(errors) == len(links):
        raise errors[-1]

    return NowcastReport(
        alerts=[
            alert
            for alert in alerts
            if alert.identifier not in replaced
            and _is_in_effect(alert, now)
            and _matches_area(alert, area)
        ],
        unreadable=len(errors),
    )
