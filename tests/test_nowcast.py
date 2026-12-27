"""Unit tests for SACHET nowcast parsing and filtering (no network)."""

import json
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from unittest.mock import MagicMock, patch

import pytest
import requests

from imdfetch.constants import SACHET_ALERT_PREFIX, SACHET_RSS_URL
from imdfetch.exceptions import DataParsingError, NetworkError
from imdfetch.weather import Nowcast, NowcastReport

FEED_URL = SACHET_RSS_URL
ALERT = SACHET_ALERT_PREFIX + "?identifier="
IST = timezone(timedelta(hours=5, minutes=30))


def _info(effective, expires, language="en-IN", area="Chennai district of Tamil Nadu"):
    return f"""<cap:info>
<cap:language>{language}</cap:language>
<cap:event>Moderate Rain</cap:event>
<cap:severity>Severe</cap:severity>
<cap:effective>{effective.isoformat()}</cap:effective>
<cap:expires>{expires.isoformat()}</cap:expires>
<cap:headline>Rain in {area} in next 3 hours.</cap:headline>
<cap:area><cap:areaDesc>{area}</cap:areaDesc></cap:area>
</cap:info>"""


def _alert(*infos, identifier="A1", msg_type="Alert", references="", status="Actual"):
    body = "".join(infos)
    return f"""<cap:alert xmlns:cap="urn:oasis:names:tc:emergency:cap:1.2">
<cap:identifier>{identifier}</cap:identifier>
<cap:sender>IMD-Chennai</cap:sender>
<cap:status>{status}</cap:status>
<cap:msgType>{msg_type}</cap:msgType>
<cap:references>{references}</cap:references>{body}</cap:alert>""".encode()


def _item(link, published, author="controlroom@ndma.gov.in (IMD Chennai)"):
    return f"""<item><link>{link}</link><author>{author}</author>
<pubDate>{format_datetime(published)}</pubDate></item>"""


def _feed(*items):
    return f"<rss><channel>{''.join(items)}</channel></rss>".encode()


def _serve(pages):
    """A verified_get stand-in serving {url: bytes}; an Exception value is raised."""

    def fake_get(url, **_kwargs):
        page = pages[url]
        if isinstance(page, Exception):
            raise page
        return MagicMock(content=page)

    return fake_get


NOW = datetime(2026, 11, 9, 6, 0, tzinfo=timezone.utc)


class FixedDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW


@pytest.fixture(autouse=True)
def frozen_clock():
    with patch("imdfetch.nowcast.datetime", FixedDatetime):
        yield


def _active():
    return _alert(_info(NOW - timedelta(hours=1), NOW + timedelta(hours=2)))


class TestParseCapAlert:
    def test_extracts_fields(self):
        from imdfetch.nowcast import parse_cap_alert

        start, end = NOW.astimezone(IST), (NOW + timedelta(hours=3)).astimezone(IST)
        n = parse_cap_alert(_alert(_info(start, end)))

        assert n.sender == "IMD-Chennai"
        assert n.event == "Moderate Rain"
        assert n.severity == "Severe"
        assert n.area == "Chennai district of Tamil Nadu"
        assert n.headline.endswith("in next 3 hours.")
        assert n.effective == start.isoformat()
        assert n.expires == end.isoformat()

    def test_prefers_english_block(self):
        from imdfetch.nowcast import parse_cap_alert

        end = NOW + timedelta(hours=3)
        doc = _alert(
            _info(NOW, end, language="hi-IN", area="regional"),
            _info(NOW, end, area="Chennai"),
        )
        assert parse_cap_alert(doc).area == "Chennai"

    def test_long_validity_is_not_a_nowcast(self):
        from imdfetch.nowcast import parse_cap_alert

        assert parse_cap_alert(_alert(_info(NOW, NOW + timedelta(hours=20)))) is None

    def test_missing_expiry_is_unusable_rather_than_absent(self):
        from imdfetch.nowcast import parse_cap_alert

        with pytest.raises(DataParsingError):
            parse_cap_alert(_alert("<cap:info/>"))

    def test_missing_effective_defaults_to_sent(self):
        from imdfetch.nowcast import parse_cap_alert

        sent = NOW.isoformat()
        end = (NOW + timedelta(hours=3)).isoformat()
        doc = f"""<cap:alert xmlns:cap="urn:oasis:names:tc:emergency:cap:1.2">
<cap:sent>{sent}</cap:sent><cap:status>Actual</cap:status>
<cap:msgType>Alert</cap:msgType>
<cap:info><cap:expires>{end}</cap:expires></cap:info></cap:alert>""".encode()

        assert parse_cap_alert(doc).effective == sent

    @pytest.mark.parametrize("doc", [b"<html></html>", b"<not-xml"])
    def test_non_cap_document_is_unusable(self, doc):
        from imdfetch.nowcast import parse_cap_alert

        with pytest.raises(DataParsingError):
            parse_cap_alert(doc)

    @pytest.mark.parametrize(
        "kwargs", [{"status": "Test"}, {"status": "Exercise"}, {"msg_type": "Error"}]
    )
    def test_non_real_messages_are_not_nowcasts(self, kwargs):
        from imdfetch.nowcast import parse_cap_alert

        info = _info(NOW, NOW + timedelta(hours=3))
        assert parse_cap_alert(_alert(info, **kwargs)) is None

    def test_all_areas_are_kept(self):
        from imdfetch.nowcast import parse_cap_alert

        second = "<cap:area><cap:areaDesc>Kanchipuram</cap:areaDesc></cap:area>"
        info = _info(NOW, NOW + timedelta(hours=3)).replace(
            "</cap:info>", f"{second}</cap:info>"
        )
        area = parse_cap_alert(_alert(info)).area
        assert "Chennai" in area and "Kanchipuram" in area


class TestFetchNowcasts:
    RECENT = NOW - timedelta(hours=1)

    @patch("imdfetch.nowcast.verified_get")
    def test_keeps_only_unexpired_alerts(self, mock_get):
        from imdfetch.nowcast import fetch_nowcasts

        expired = _alert(_info(NOW - timedelta(hours=4), NOW - timedelta(minutes=1)))
        self._two(mock_get, _active(), expired)

        assert len(fetch_nowcasts().alerts) == 1

    def _two(self, mock_get, first, second):
        mock_get.side_effect = _serve(
            {
                FEED_URL: _feed(
                    _item(ALERT + "1", self.RECENT), _item(ALERT + "2", self.RECENT)
                ),
                ALERT + "1": first,
                ALERT + "2": second,
            }
        )

    @patch("imdfetch.nowcast.verified_get")
    def test_update_replaces_the_alert_it_references(self, mock_get):
        from imdfetch.nowcast import fetch_nowcasts

        info = _info(NOW - timedelta(hours=1), NOW + timedelta(hours=2))
        update = _alert(
            info,
            identifier="A2",
            msg_type="Update",
            references="IMD-Chennai,A1,2026-11-09T10:00:00+05:30",
        )
        self._two(mock_get, _alert(info), update)

        assert [a.identifier for a in fetch_nowcasts().alerts] == ["A2"]

    @patch("imdfetch.nowcast.verified_get")
    def test_cancel_removes_alert_and_is_not_itself_active(self, mock_get):
        from imdfetch.nowcast import fetch_nowcasts

        info = _info(NOW - timedelta(hours=1), NOW + timedelta(hours=2))
        cancel = _alert(
            info,
            identifier="A2",
            msg_type="Cancel",
            references="IMD-Chennai,A1,2026-11-09T10:00:00+05:30",
        )
        self._two(mock_get, _alert(info), cancel)

        assert fetch_nowcasts().alerts == []

    @patch("imdfetch.nowcast.verified_get")
    def test_alert_not_yet_in_effect_is_excluded(self, mock_get):
        from imdfetch.nowcast import fetch_nowcasts

        later = _alert(_info(NOW + timedelta(hours=1), NOW + timedelta(hours=3)))
        self._two(mock_get, later, _active())
        assert len(fetch_nowcasts().alerts) == 1

    @patch("imdfetch.nowcast.verified_get")
    def test_every_alert_failing_is_an_error_not_an_all_clear(self, mock_get):
        from imdfetch.nowcast import fetch_nowcasts

        self._two(mock_get, NetworkError("down"), NetworkError("down"))

        with pytest.raises(NetworkError):
            fetch_nowcasts()

    @patch("imdfetch.nowcast.verified_get")
    def test_skips_old_foreign_and_offsite_items_without_fetching(self, mock_get):
        from imdfetch.nowcast import fetch_nowcasts

        mock_get.side_effect = _serve(
            {
                FEED_URL: _feed(
                    _item(ALERT + "old", NOW - timedelta(hours=7)),
                    _item(
                        ALERT + "sdma", self.RECENT, author="x (Andhra Pradesh SDMA)"
                    ),
                    _item("https://evil.test/alert", self.RECENT),
                )
            }
        )

        assert fetch_nowcasts().alerts == []
        assert mock_get.call_count == 1

    @patch("imdfetch.nowcast.verified_get")
    def test_area_filter_is_case_insensitive(self, mock_get):
        from imdfetch.nowcast import fetch_nowcasts

        pages = {
            FEED_URL: _feed(_item(ALERT + "1", self.RECENT)),
            ALERT + "1": _active(),
        }
        mock_get.side_effect = _serve(pages)

        assert len(fetch_nowcasts("chennai").alerts) == 1
        assert fetch_nowcasts("Mumbai").alerts == []

    @patch("imdfetch.nowcast.verified_get")
    def test_one_failed_alert_does_not_lose_the_rest(self, mock_get):
        from imdfetch.nowcast import fetch_nowcasts

        self._two(mock_get, NetworkError("down"), _active())

        report = fetch_nowcasts()
        assert len(report.alerts) == 1
        assert report.unreadable == 1

    REFERENCE = "IMD-Chennai,A1,2026-11-09T10:00:00+05:30"

    @patch("imdfetch.nowcast.verified_get")
    def test_cancel_without_info_still_withdraws_alert(self, mock_get):
        from imdfetch.nowcast import fetch_nowcasts

        cancel = _alert(identifier="A2", msg_type="Cancel", references=self.REFERENCE)
        self._two(mock_get, _active(), cancel)

        report = fetch_nowcasts()
        assert report.alerts == []
        assert report.unreadable == 0

    @patch("imdfetch.nowcast.verified_get")
    def test_long_update_still_replaces_earlier_alert(self, mock_get):
        from imdfetch.nowcast import fetch_nowcasts

        update = _alert(
            _info(NOW - timedelta(hours=1), NOW + timedelta(hours=20)),
            identifier="A2",
            msg_type="Update",
            references=self.REFERENCE,
        )
        self._two(mock_get, _active(), update)

        assert fetch_nowcasts().alerts == []

    @patch("imdfetch.nowcast.verified_get")
    def test_unusable_document_counts_as_unreadable(self, mock_get):
        from imdfetch.nowcast import fetch_nowcasts

        self._two(mock_get, b"<html></html>", _active())

        report = fetch_nowcasts()
        assert (len(report.alerts), report.unreadable) == (1, 1)

    @pytest.mark.parametrize(
        "published", ["garbage", "", "Mon, 09 Nov 2026 05:00:00 -0000"]
    )
    @patch("imdfetch.nowcast.verified_get")
    def test_unclear_publish_date_is_checked_not_skipped(self, mock_get, published):
        from imdfetch.nowcast import fetch_nowcasts

        item = f"""<item><link>{ALERT}1</link><author>x (IMD Chennai)</author>
<pubDate>{published}</pubDate></item>"""
        mock_get.side_effect = _serve({FEED_URL: _feed(item), ALERT + "1": _active()})

        assert len(fetch_nowcasts().alerts) == 1

    @pytest.mark.parametrize(
        "feed", [b"<rss><channel/></rss>", b"<html><body>maintenance</body></html>"]
    )
    @patch("imdfetch.nowcast.verified_get")
    def test_feed_without_items_is_not_an_all_clear(self, mock_get, feed):
        from imdfetch.nowcast import fetch_nowcasts

        mock_get.side_effect = _serve({FEED_URL: feed})

        with pytest.raises(DataParsingError):
            fetch_nowcasts()

    @patch("imdfetch.nowcast.verified_get")
    def test_area_matches_whole_names_only(self, mock_get):
        from imdfetch.nowcast import fetch_nowcasts

        alert = _alert(
            _info(
                NOW - timedelta(hours=1),
                NOW + timedelta(hours=2),
                area="Goalpara district of Assam",
            )
        )
        mock_get.side_effect = _serve(
            {FEED_URL: _feed(_item(ALERT + "1", self.RECENT)), ALERT + "1": alert}
        )

        assert fetch_nowcasts("Goa").alerts == []
        assert len(fetch_nowcasts("goalpara").alerts) == 1

    @pytest.mark.parametrize("bad_url", [FEED_URL, ALERT + "1"])
    @patch("imdfetch.http.time.sleep")
    @patch("imdfetch.http.requests.request")
    def test_requests_refuse_unverified_tls(self, mock_request, _sleep, bad_url):
        from imdfetch.nowcast import fetch_nowcasts

        serve = _serve(
            {FEED_URL: _feed(_item(ALERT + "1", self.RECENT)), ALERT + "1": _active()}
        )

        def fake_request(_method, url, **_kwargs):
            if url == bad_url:
                raise requests.exceptions.SSLError("bad cert")
            return serve(url)

        mock_request.side_effect = fake_request

        with pytest.raises(NetworkError):
            fetch_nowcasts()

        assert all(c.kwargs["verify"] is True for c in mock_request.call_args_list)

    @patch("imdfetch.nowcast.verified_get")
    def test_malformed_feed_raises(self, mock_get):
        from imdfetch.nowcast import fetch_nowcasts

        mock_get.side_effect = _serve({FEED_URL: b"<not-xml"})

        with pytest.raises(DataParsingError):
            fetch_nowcasts()


class FakeClient:
    def __init__(self, nowcasts, unreadable=0):
        self.report = NowcastReport(alerts=nowcasts, unreadable=unreadable)

    def get_nowcasts(self, area=None):
        return self.report


SAMPLE = Nowcast(
    headline="Rain likely in next 3 hours.",
    event="Moderate Rain",
    severity="Severe",
    sender="IMD-Chennai",
    area="Chennai district of Tamil Nadu",
    effective="2026-11-09T11:00:00+05:30",
    expires="2026-11-09T14:00:00+05:30",
    identifier="A1",
    msg_type="Alert",
)


class TestCli:
    def test_says_when_nothing_is_active(self, capsys):
        from imdfetch.cli import show_nowcast

        show_nowcast(FakeClient([]), "Chennai")

        assert "No active" in capsys.readouterr().out

    def test_never_gives_all_clear_when_alerts_were_unreadable(self, capsys):
        from imdfetch.cli import show_nowcast

        show_nowcast(FakeClient([], unreadable=2))

        out = capsys.readouterr().out
        assert "No active" not in out
        assert "2" in out and "incomplete" in out

    def test_prints_alert_and_validity(self, capsys):
        from imdfetch.cli import show_nowcast

        show_nowcast(FakeClient([SAMPLE]))

        out = capsys.readouterr().out
        assert "Rain likely in next 3 hours." in out
        assert "Chennai district of Tamil Nadu" in out
        assert "2026-11-09T14:00:00+05:30" in out

    def test_json_output(self, capsys):
        from imdfetch.cli import show_nowcast

        show_nowcast(FakeClient([SAMPLE]), output_format="json")

        data = json.loads(capsys.readouterr().out)
        assert data["alerts"][0]["event"] == "Moderate Rain"
        assert data["unreadable"] == 0
