"""Unit tests for external metadata providers — OMDB poster search."""

from __future__ import annotations

import http.client
import io
import json
import logging
import threading
from typing import Any
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError, URLError

import pytest

from filmoteka.infrastructure import metadata_providers
from filmoteka.infrastructure.metadata_providers import (
    CleanedTitle,
    OmdbQuotaExceeded,
    OmdbSearchCancelled,
    OmdbSearchContext,
    _omdb_request,
    clean_title_for_omdb,
    detect_search_type,
    omdb_search_poster,
    omdb_search_poster_v2,
)

PATCH_TARGET = "filmoteka.infrastructure.metadata_providers.urlopen"


@pytest.fixture(autouse=True)
def _fast_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    """Disable retry pauses so the retry tests run instantly."""
    monkeypatch.setattr(metadata_providers, "OMDB_RETRY_BASE_DELAY", 0.0)


def _mock_response(status: int, body: bytes) -> MagicMock:
    m = MagicMock()
    m.status = status
    m.read.return_value = body
    return m


# ---------------------------------------------------------------------------
# clean_title_for_omdb
# ---------------------------------------------------------------------------


class TestCleanTitleForOmdb:
    """clean_title_for_omdb — strip tech markers, normalise, extract year."""

    def test_removes_tech_markers(self) -> None:
        """HDTVRip, resolution, codec and language markers are stripped."""
        result = clean_title_for_omdb(
            "Брат.1997.WEB-DLRip-AVC_[New-team]_by_AVP_Studio",
        )
        assert result.title == "Брат"
        assert result.year == 1997

    def test_removes_multiple_markers(self) -> None:
        """Multiple tech markers are all stripped."""
        result = clean_title_for_omdb(
            "The.Matrix.1999.1080p.BluRay.x264.DTS.RUS",
        )
        assert result.title == "The Matrix"
        assert result.year == 1999

    def test_removes_broadcast_tails(self) -> None:
        """Fight/broadcast tails like Main Card, Prelims are removed."""
        result = clean_title_for_omdb("UFC 300 Main Card 2024")
        assert "Main Card" not in result.title
        assert "UFC" not in result.title

    def test_removes_bracketed_groups(self) -> None:
        """[group] style markers are removed."""
        result = clean_title_for_omdb("Movie (2020) [BluRay] [New Team]")
        assert result.title == "Movie"
        assert result.year == 2020

    def test_normalises_separators(self) -> None:
        """Dots, underscores and extra spaces become single spaces."""
        result = clean_title_for_omdb("Star.Wars.Episode.IV")
        assert "  " not in result.title
        assert result.title.startswith("Star Wars")

    def test_extracts_year_from_parentheses(self) -> None:
        """Year in (1999) is extracted."""
        result = clean_title_for_omdb("The Lion King (1994)")
        assert result.title == "The Lion King"
        assert result.year == 1994

    def test_extracts_year_standalone(self) -> None:
        """Year as bare digits is extracted."""
        result = clean_title_for_omdb("Inception 2010")
        assert result.title == "Inception"
        assert result.year == 2010

    def test_handles_series_title(self) -> None:
        """Series title with dots and year is cleaned."""
        result = clean_title_for_omdb("The.Mandalorian.2019")
        assert result.title == "The Mandalorian"
        assert result.year == 2019

    def test_clean_title_preserves_cyrillic(self) -> None:
        """Cyrillic titles are preserved correctly."""
        result = clean_title_for_omdb("Брат 2 (2000) HDRip")
        assert result.title == "Брат 2"
        assert result.year == 2000

    def test_normalises_dashes(self) -> None:
        """Em-dash and en-dash become regular dash."""
        result = clean_title_for_omdb("Star Wars — The Force Awakens 2015")
        assert "—" not in result.title
        assert result.year == 2015

    def test_removes_russian_marker(self) -> None:
        """Cyrillic 'PУС' marker is stripped."""
        result = clean_title_for_omdb("Avatar PУС 2009")
        assert "PУС" not in result.title


# ---------------------------------------------------------------------------
# detect_search_type
# ---------------------------------------------------------------------------


class TestDetectSearchType:
    """detect_search_type — heuristic type detection for OMDB."""

    def test_series_when_series_id(self) -> None:
        """series_id is set → type=series."""
        assert detect_search_type("Any Title", series_id=1) == "series"

    def test_series_keyword_in_title(self) -> None:
        """'Season' in title → type=series."""
        assert detect_search_type("Show Season 1", series_id=None) == "series"

    def test_episode_keyword(self) -> None:
        """'Episode' in title → type=series."""
        assert detect_search_type("S01E01 Pilot", series_id=None) == "series"

    def test_movie_by_default(self) -> None:
        """No series indicators → type=movie."""
        assert detect_search_type("The Matrix", series_id=None) == "movie"

    def test_movie_with_year_in_title(self) -> None:
        """Plain movie title → type=movie."""
        assert detect_search_type("Inception 2010", series_id=None) == "movie"


# ---------------------------------------------------------------------------
# omdb_search_poster_v2
# ---------------------------------------------------------------------------


class TestOmdbSearchPosterV2:
    """omdb_search_poster_v2 — type-aware multi-step search."""

    API_KEY = "test_key_v2"

    def test_exact_match_with_type(self) -> None:
        """Exact match with type=series returns poster."""
        body = b"""
        {
            "Title": "The Mandalorian",
            "Year": "2019",
            "Poster": "https://m.media-amazon.com/images/M/series.jpg",
            "Response": "True"
        }
        """
        with patch(PATCH_TARGET, return_value=_mock_response(200, body)):
            result = omdb_search_poster_v2(
                CleanedTitle("The Mandalorian", 2019), self.API_KEY, type_="series",
            )

        assert result is not None
        url, source = result
        assert url == "https://m.media-amazon.com/images/M/series.jpg"
        assert source == "omdb"

    def test_exact_with_type_in_url(self) -> None:
        """type=series is passed in the ?t= URL."""
        body = (
            b'{"Title": "The Mandalorian", "Poster": "http://p.jpg", '
            b'"Response": "True"}'
        )
        with patch(PATCH_TARGET) as mock_urlopen:
            mock_urlopen.return_value = _mock_response(200, body)
            omdb_search_poster_v2(
                CleanedTitle("The Mandalorian", 2019), self.API_KEY, type_="series",
            )

        call_url = mock_urlopen.call_args[0][0].full_url
        assert "type=series" in call_url
        assert "t=The+Mandalorian" in call_url

    def test_exact_fails_search_succeeds(self) -> None:
        """?t= returns no poster, ?s= finds one."""
        def side_effect(req: Any, **kw: Any) -> MagicMock:
            url = str(getattr(req, "full_url", ""))
            if "?t=" in url or "&t=" in url:
                return _mock_response(200, b"""
                    {"Response": "False", "Error": "Movie not found!"}
                """)
            if "?i=" in url or "&i=" in url:
                return _mock_response(200, b"""
                    {"Title": "Found Movie", "Poster": "http://found.jpg",
                     "Response": "True"}
                """)
            return _mock_response(200, b"""
                {
                    "Search": [
                        {"Title": "Found Movie", "Year": "2020",
                         "Poster": "N/A", "imdbID": "tt9999999"},
                        {"Title": "Wrong Movie", "Year": "2021",
                         "Poster": "N/A", "imdbID": "tt8888888"}
                    ],
                    "totalResults": "2",
                    "Response": "True"
                }
            """)

        with patch(PATCH_TARGET, side_effect=side_effect):
            result = omdb_search_poster_v2(
                CleanedTitle("Found Movie", 2020), self.API_KEY,
            )

        assert result is not None
        url, source = result
        assert url == "http://found.jpg"
        assert source == "omdb"

    def test_search_poster_direct(self) -> None:
        """?s= returns results where best candidate has a poster."""
        body = b"""
        {
            "Search": [
                {"Title": "My Movie", "Year": "2020",
                 "Poster": "https://m.media-amazon.com/images/M/p.jpg",
                 "imdbID": "tt123"},
                {"Title": "Other", "Year": "2021",
                 "Poster": "N/A", "imdbID": "tt456"}
            ],
            "totalResults": "2",
            "Response": "True"
        }
        """
        def side_effect(req: Any, **kw: Any) -> MagicMock:
            url = str(getattr(req, "full_url", ""))
            if "?t=" in url or "&t=" in url:
                return _mock_response(200, b"""
                    {"Response": "False", "Error": "Movie not found!"}
                """)
            return _mock_response(200, body)

        with patch(PATCH_TARGET, side_effect=side_effect):
            result = omdb_search_poster_v2(
                CleanedTitle("My Movie", 2020), self.API_KEY,
            )

        assert result is not None
        url, source = result
        assert url == "https://m.media-amazon.com/images/M/p.jpg"

    def test_imdb_id_fallback(self) -> None:
        """?s= finds candidate with N/A poster, ?i= returns poster."""
        call_log: list[str] = []

        def side_effect(req: Any, **kw: Any) -> MagicMock:
            url = str(getattr(req, "full_url", ""))
            call_log.append(url)
            if "?t=" in url or "&t=" in url:
                return _mock_response(200, b"""
                    {"Response": "False", "Error": "Movie not found!"}
                """)
            if "?i=" in url or "&i=" in url:
                return _mock_response(200, b"""
                    {"Title": "IMDB Movie", "Poster": "http://imdb.jpg",
                     "Response": "True"}
                """)
            return _mock_response(200, b"""
                {
                    "Search": [
                        {"Title": "My Movie", "Year": "2020",
                         "Poster": "N/A", "imdbID": "tt9990000"},
                        {"Title": "Other", "Year": "2021",
                         "Poster": "N/A", "imdbID": "tt9991111"}
                    ],
                    "totalResults": "2",
                    "Response": "True"
                }
            """)

        with patch(PATCH_TARGET, side_effect=side_effect):
            result = omdb_search_poster_v2(
                CleanedTitle("My Movie", 2020), self.API_KEY,
            )

        assert result is not None
        url, source = result
        assert url == "http://imdb.jpg"
        assert source == "omdb"
        # 3 calls: ?t=, ?s=, ?i=
        assert len(call_log) == 3

    def test_chain_length_when_type_none(self) -> None:
        """No type → exact, search, then one final fallback (3 requests)."""
        call_log: list[str] = []

        def side_effect(req: Any, **kw: Any) -> MagicMock:
            url = str(getattr(req, "full_url", ""))
            call_log.append(url)
            return _mock_response(200, b"""
                {"Response": "False", "Error": "Not found!"}
            """)

        with patch(PATCH_TARGET, side_effect=side_effect):
            result = omdb_search_poster_v2(
                CleanedTitle("Unknown", 2000), self.API_KEY,
            )

        assert result is None  # nothing found
        # exact ?t= → search ?s= → fallback ?s= (no year/type)
        assert len(call_log) == 3
        assert "t=Unknown" in call_log[0]
        assert "s=Unknown" in call_log[1]
        assert "y=2000" not in call_log[2]
        assert "type=" not in " ".join(call_log)

    def test_chain_length_with_concrete_type(self) -> None:
        """Concrete type → exact then search only, no fallback or type sweep."""
        call_log: list[str] = []

        def side_effect(req: Any, **kw: Any) -> MagicMock:
            url = str(getattr(req, "full_url", ""))
            call_log.append(url)
            return _mock_response(200, b"""
                {"Response": "False", "Error": "Not found!"}
            """)

        with patch(PATCH_TARGET, side_effect=side_effect):
            result = omdb_search_poster_v2(
                CleanedTitle("Unknown", 2000), self.API_KEY, type_="movie",
            )

        assert result is None
        assert len(call_log) == 2
        assert all("type=movie" in url for url in call_log)
        assert "t=Unknown" in call_log[0]
        assert "s=Unknown" in call_log[1]

    def test_type_is_passed_in_url(self) -> None:
        """When type_=series, the URL contains type=series."""
        body = b'{"Title": "T", "Poster": "http://p.jpg", "Response": "True"}'
        with patch(PATCH_TARGET) as mock_urlopen:
            mock_urlopen.return_value = _mock_response(200, body)
            omdb_search_poster_v2(
                CleanedTitle("My Show", 2021), self.API_KEY, type_="series",
            )

        call_url = mock_urlopen.call_args[0][0].full_url
        assert "type=series" in call_url

    def test_not_found_returns_none(self) -> None:
        """No poster found anywhere returns None."""
        body = b'{"Response": "False", "Error": "Movie not found!"}'
        with patch(PATCH_TARGET, return_value=_mock_response(200, body)):
            result = omdb_search_poster_v2(
                CleanedTitle("Absent", 1999), self.API_KEY,
            )

        assert result is None


# ---------------------------------------------------------------------------
# Quota detection, context cache and job circuit breaker
# ---------------------------------------------------------------------------


class TestOmdbQuotaAndCache:
    """Quota recognition, error classification and per-job caching."""

    API_KEY = "test_key_quota"
    LOGGER = "filmoteka.infrastructure.metadata_providers"

    def test_http_401_request_limit_reached_raises_quota(
        self, caplog: pytest.LogCaptureFixture,
    ) -> None:
        """HTTP 401 Request limit reached → OmdbQuotaExceeded, one warning."""
        body = b'{"Response": "False", "Error": "Request limit reached!"}'
        http_err = HTTPError(
            "http://www.omdbapi.com/?t=Any", 401, "Unauthorized", {}, io.BytesIO(body),
        )
        context = OmdbSearchContext()
        with caplog.at_level(logging.WARNING, logger=self.LOGGER), patch(
            PATCH_TARGET, side_effect=http_err,
        ) as mock_urlopen:
            with pytest.raises(OmdbQuotaExceeded):
                omdb_search_poster_v2(
                    CleanedTitle("Any", 2000), self.API_KEY,
                    type_="movie", context=context,
                )

            assert context.quota_exhausted is True
            # Subsequent call in the same job must not hit the network.
            with pytest.raises(OmdbQuotaExceeded):
                omdb_search_poster_v2(
                    CleanedTitle("Other", 2001), self.API_KEY,
                    type_="movie", context=context,
                )

        assert mock_urlopen.call_count == 1
        warnings = [
            r for r in caplog.records
            if r.levelno == logging.WARNING and r.name == self.LOGGER
        ]
        assert len(warnings) == 1
        assert warnings[0].exc_info is None
        assert "quota" in warnings[0].getMessage().lower()

    def test_response_status_401_request_limit_reached_raises_quota(
        self, caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Non-raising 401 response with quota body is also recognized."""
        body = b'{"Response": "False", "Error": "Request limit reached!"}'
        response = _mock_response(401, body)
        with caplog.at_level(logging.WARNING, logger=self.LOGGER), patch(
            PATCH_TARGET, return_value=response,
        ), pytest.raises(OmdbQuotaExceeded):
            omdb_search_poster_v2(
                CleanedTitle("Any", 2000), self.API_KEY, type_="movie",
            )

        warnings = [
            r for r in caplog.records
            if r.levelno == logging.WARNING and r.name == self.LOGGER
        ]
        assert len(warnings) == 1

    def test_http_401_invalid_api_key_is_not_quota(
        self, caplog: pytest.LogCaptureFixture,
    ) -> None:
        """HTTP 401 Invalid API key is handled as a warning, not a quota."""
        body = b'{"Response": "False", "Error": "Invalid API key!"}'
        with caplog.at_level(logging.WARNING, logger=self.LOGGER), patch(
            PATCH_TARGET,
            side_effect=lambda *_a, **_kw: HTTPError(
                "http://www.omdbapi.com/?t=Any", 401, "Unauthorized", {},
                io.BytesIO(body),
            ),
        ):
            result = omdb_search_poster_v2(
                CleanedTitle("Any", 2000), self.API_KEY, type_="movie",
            )

        assert result is None
        warnings = [
            r for r in caplog.records
            if r.levelno == logging.WARNING and r.name == self.LOGGER
        ]
        assert warnings
        assert all("invalid api key" in r.getMessage().lower() for r in warnings)
        assert not any("quota" in r.getMessage().lower() for r in warnings)

    def test_network_error_still_logged_as_before(
        self, caplog: pytest.LogCaptureFixture,
    ) -> None:
        """URLError remains a logged network error returning None."""
        with caplog.at_level(logging.WARNING, logger=self.LOGGER), patch(
            PATCH_TARGET, side_effect=URLError("connection refused"),
        ):
            result = omdb_search_poster(
                "Any", 2000, self.API_KEY,
            )

        assert result is None
        errors = [
            r for r in caplog.records
            if r.name == self.LOGGER and "network error" in r.getMessage().lower()
        ]
        assert errors
        assert errors[0].exc_info is not None

    def test_cache_hit_positive_skips_second_request(self) -> None:
        """Same normalized title/year/type returns cached poster, one HTTP call."""
        body = b'{"Title": "My Movie", "Poster": "http://p.jpg", "Response": "True"}'
        context = OmdbSearchContext()
        with patch(PATCH_TARGET) as mock_urlopen:
            mock_urlopen.return_value = _mock_response(200, body)
            first = omdb_search_poster_v2(
                CleanedTitle("My Movie", 2020), self.API_KEY,
                type_="movie", context=context,
            )
            second = omdb_search_poster_v2(
                CleanedTitle("my  movie", 2020), self.API_KEY,
                type_="movie", context=context,
            )

        assert first == ("http://p.jpg", "omdb")
        assert second == first
        assert mock_urlopen.call_count == 1

    def test_cache_hit_negative_skips_second_request(self) -> None:
        """Negative results are cached too (no repeated HTTP on a miss)."""
        body = b'{"Response": "False", "Error": "Movie not found!"}'
        context = OmdbSearchContext()
        with patch(PATCH_TARGET) as mock_urlopen:
            mock_urlopen.return_value = _mock_response(200, body)
            first = omdb_search_poster_v2(
                CleanedTitle("Missing", 1999), self.API_KEY,
                type_="movie", context=context,
            )
            calls_after_first = mock_urlopen.call_count
            second = omdb_search_poster_v2(
                CleanedTitle("MISSING", 1999), self.API_KEY,
                type_="movie", context=context,
            )

        assert first is None
        assert second is None
        assert calls_after_first == 2  # exact + search
        assert mock_urlopen.call_count == calls_after_first

    def test_contexts_are_isolated_between_jobs(self) -> None:
        """A fresh context does not inherit cache or quota from another job."""
        body = b'{"Response": "False", "Error": "Movie not found!"}'
        ctx1 = OmdbSearchContext()
        ctx2 = OmdbSearchContext()
        ctx1.mark_quota_exhausted()
        assert ctx1.quota_exhausted is True
        assert ctx2.quota_exhausted is False

        with patch(PATCH_TARGET) as mock_urlopen:
            mock_urlopen.return_value = _mock_response(200, body)
            result = omdb_search_poster_v2(
                CleanedTitle("Missing", 1999), self.API_KEY,
                type_="movie", context=ctx2,
            )

        assert result is None
        assert mock_urlopen.call_count == 2


# ---------------------------------------------------------------------------
# Transient-network retries (POSTER-011)
# ---------------------------------------------------------------------------


class TestOmdbRetries:
    """_omdb_request retries transient network failures, not client errors."""

    API_KEY = "test_key_retry"
    LOGGER = "filmoteka.infrastructure.metadata_providers"

    @staticmethod
    def _ok_body(title: str = "My Movie", poster: str = "http://p.jpg") -> bytes:
        return (
            '{"Title": "' + title + '", "Poster": "' + poster + '", '
            '"Response": "True"}'
        ).encode()

    def test_urlerror_retried_then_success(
        self, caplog: pytest.LogCaptureFixture,
    ) -> None:
        """URLError on the first attempt → same request retried and succeeds."""
        with caplog.at_level(logging.WARNING, logger=self.LOGGER), patch(
            PATCH_TARGET,
            side_effect=[
                URLError("connection reset by peer"),
                _mock_response(200, self._ok_body()),
            ],
        ) as mock_urlopen:
            result = omdb_search_poster_v2(
                CleanedTitle("My Movie", 2020), self.API_KEY, type_="movie",
            )

        assert result == ("http://p.jpg", "omdb")
        assert mock_urlopen.call_count == 2
        retry_warnings = [
            r for r in caplog.records
            if r.name == self.LOGGER
            and r.levelno == logging.WARNING
            and "attempt 1/3" in r.getMessage()
        ]
        assert len(retry_warnings) == 1
        assert retry_warnings[0].exc_info is None

    def test_timeout_retried_then_success(self) -> None:
        """TimeoutError on the first attempt is retried and succeeds."""
        with patch(
            PATCH_TARGET,
            side_effect=[
                TimeoutError("timed out"),
                _mock_response(200, self._ok_body()),
            ],
        ) as mock_urlopen:
            result = omdb_search_poster_v2(
                CleanedTitle("My Movie", 2020), self.API_KEY, type_="movie",
            )

        assert result == ("http://p.jpg", "omdb")
        assert mock_urlopen.call_count == 2

    def test_connection_reset_retried_then_success(self) -> None:
        """ConnectionResetError on the first attempt is retried."""
        with patch(
            PATCH_TARGET,
            side_effect=[
                ConnectionResetError("reset by peer"),
                _mock_response(200, self._ok_body()),
            ],
        ) as mock_urlopen:
            result = omdb_search_poster_v2(
                CleanedTitle("My Movie", 2020), self.API_KEY, type_="movie",
            )

        assert result == ("http://p.jpg", "omdb")
        assert mock_urlopen.call_count == 2

    @pytest.mark.parametrize("status", [429, 500, 502, 503, 504, 521])
    def test_transient_http_status_is_retried(self, status: int) -> None:
        """HTTPError 429/5xx is retried, then the next success is returned."""
        def side_effect(req: Any, **kw: Any) -> MagicMock:
            if call_count[0] == 0:
                call_count[0] += 1
                raise HTTPError(
                    "http://www.omdbapi.com/?t=Any", status, "err", {},
                    io.BytesIO(b""),
                )
            return _mock_response(200, self._ok_body())

        call_count = [0]
        with patch(PATCH_TARGET, side_effect=side_effect) as mock_urlopen:
            result = omdb_search_poster_v2(
                CleanedTitle("My Movie", 2020), self.API_KEY, type_="movie",
            )

        assert result == ("http://p.jpg", "omdb")
        assert mock_urlopen.call_count == 2

    def test_non_raising_503_response_is_retried(self) -> None:
        """A returned HTTP 503 response object (not HTTPError) is retried."""
        with patch(
            PATCH_TARGET,
            side_effect=[
                _mock_response(503, b""),
                _mock_response(200, self._ok_body()),
            ],
        ) as mock_urlopen:
            result = omdb_search_poster_v2(
                CleanedTitle("My Movie", 2020), self.API_KEY, type_="movie",
            )

        assert result == ("http://p.jpg", "omdb")
        assert mock_urlopen.call_count == 2

    def test_quota_after_transient_stops_immediately(self) -> None:
        """A quota error on the retry attempt is raised without more retries."""
        quota_body = b'{"Response": "False", "Error": "Request limit reached!"}'

        def side_effect(req: Any, **kw: Any) -> MagicMock:
            if call_count[0] == 0:
                call_count[0] += 1
                raise HTTPError(
                    "http://www.omdbapi.com/?t=Any", 503, "err", {},
                    io.BytesIO(b""),
                )
            raise HTTPError(
                "http://www.omdbapi.com/?t=Any", 401, "Unauthorized", {},
                io.BytesIO(quota_body),
            )

        call_count = [0]
        with (
            patch(PATCH_TARGET, side_effect=side_effect) as mock_urlopen,
            pytest.raises(OmdbQuotaExceeded),
        ):
            omdb_search_poster_v2(
                CleanedTitle("My Movie", 2020), self.API_KEY, type_="movie",
            )

        assert mock_urlopen.call_count == 2

    def test_http_401_quota_has_no_retries(self) -> None:
        """Quota error on HTTP 401 raises OmdbQuotaExceeded on the 1st call."""
        body = b'{"Response": "False", "Error": "Request limit reached!"}'
        with patch(
            PATCH_TARGET,
            side_effect=lambda *_a, **_kw: HTTPError(
                "http://www.omdbapi.com/?t=Any", 401, "Unauthorized", {},
                io.BytesIO(body),
            ),
        ) as mock_urlopen, pytest.raises(OmdbQuotaExceeded):
            omdb_search_poster_v2(
                CleanedTitle("My Movie", 2020), self.API_KEY, type_="movie",
            )

        assert mock_urlopen.call_count == 1

    def test_invalid_api_key_has_no_retries(self) -> None:
        """Invalid API key is not retried (only the normal exact+search chain)."""
        body = b'{"Response": "False", "Error": "Invalid API key!"}'
        with patch(
            PATCH_TARGET,
            side_effect=lambda *_a, **_kw: HTTPError(
                "http://www.omdbapi.com/?t=Any", 401, "Unauthorized", {},
                io.BytesIO(body),
            ),
        ) as mock_urlopen:
            result = omdb_search_poster_v2(
                CleanedTitle("My Movie", 2020), self.API_KEY, type_="movie",
            )

        assert result is None
        # No retries: one exact (?t=) and one search (?s=) request.
        assert mock_urlopen.call_count == 2

    @pytest.mark.parametrize("status", [400, 404])
    def test_client_errors_have_no_retries(self, status: int) -> None:
        """Other 4xx responses are not retried."""
        with patch(
            PATCH_TARGET,
            side_effect=lambda *_a, **_kw: HTTPError(
                "http://www.omdbapi.com/?t=Any", status, "client error", {},
                io.BytesIO(b"{}"),
            ),
        ) as mock_urlopen:
            result = omdb_search_poster_v2(
                CleanedTitle("My Movie", 2020), self.API_KEY, type_="movie",
            )

        assert result is None
        assert mock_urlopen.call_count == 2

    def test_not_found_has_no_retries(self) -> None:
        """An OMDB 'not found' body is not retried."""
        with patch(
            PATCH_TARGET,
            return_value=_mock_response(
                200, b'{"Response": "False", "Error": "Movie not found!"}',
            ),
        ) as mock_urlopen:
            result = omdb_search_poster_v2(
                CleanedTitle("My Movie", 2020), self.API_KEY, type_="movie",
            )

        assert result is None
        assert mock_urlopen.call_count == 2  # exact + search, no per-call retries

    def test_exhausted_attempts_returns_none_like_before(
        self, caplog: pytest.LogCaptureFixture,
    ) -> None:
        """All attempts fail → None, final network error logged with traceback."""
        with caplog.at_level(logging.WARNING, logger=self.LOGGER), patch(
            PATCH_TARGET, side_effect=URLError("network unreachable"),
        ) as mock_urlopen:
            result = _omdb_request(
                {"apikey": self.API_KEY, "t": "Any"}, "Any",
            )

        assert result is None
        assert mock_urlopen.call_count == 3
        retry_warnings = [
            r for r in caplog.records
            if r.name == self.LOGGER and "attempt" in r.getMessage().lower()
        ]
        assert len(retry_warnings) == 2
        assert all(r.exc_info is None for r in retry_warnings)
        final_errors = [
            r for r in caplog.records
            if r.name == self.LOGGER and "network error" in r.getMessage().lower()
        ]
        assert len(final_errors) == 1
        assert final_errors[0].exc_info is not None

    def test_http_exception_bad_status_line_is_retried(self) -> None:
        """http.client.HTTPException (not OSError) is a transient retry."""
        with patch(
            PATCH_TARGET,
            side_effect=[
                http.client.BadStatusLine("server closed connection"),
                _mock_response(200, self._ok_body()),
            ],
        ) as mock_urlopen:
            result = omdb_search_poster_v2(
                CleanedTitle("My Movie", 2020), self.API_KEY, type_="movie",
            )

        assert result == ("http://p.jpg", "omdb")
        assert mock_urlopen.call_count == 2

    def test_http_exception_exhausts_attempts_and_returns_none(self) -> None:
        """Repeated HTTPException stops after OMDB_MAX_ATTEMPTS."""
        with patch(
            PATCH_TARGET,
            side_effect=http.client.BadStatusLine("bad status"),
        ) as mock_urlopen:
            result = _omdb_request(
                {"apikey": self.API_KEY, "t": "Any"}, "Any",
            )

        assert result is None
        assert mock_urlopen.call_count == 3

    @pytest.mark.parametrize("status", [429, 503])
    def test_non_raising_error_status_quota_json_raises_without_retry(
        self, status: int,
    ) -> None:
        """Quota JSON in a non-HTTPError 429/5xx body raises immediately."""
        quota_body = b'{"Response": "False", "Error": "Request limit reached!"}'
        context = OmdbSearchContext()
        with patch(
            PATCH_TARGET, return_value=_mock_response(status, quota_body),
        ) as mock_urlopen, pytest.raises(OmdbQuotaExceeded):
            omdb_search_poster_v2(
                CleanedTitle("My Movie", 2020), self.API_KEY,
                type_="movie", context=context,
            )

        assert context.quota_exhausted is True
        assert mock_urlopen.call_count == 1

    def test_non_raising_error_status_invalid_key_json_not_retried(
        self, caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Invalid API key JSON in a non-HTTPError 5xx body is not retried."""
        body = b'{"Response": "False", "Error": "Invalid API key!"}'
        with caplog.at_level(logging.WARNING, logger=self.LOGGER), patch(
            PATCH_TARGET, return_value=_mock_response(503, body),
        ) as mock_urlopen:
            result = _omdb_request(
                {"apikey": self.API_KEY, "t": "Any"}, "Any",
            )

        assert result is None
        assert mock_urlopen.call_count == 1
        assert any(
            "invalid api key" in r.getMessage().lower()
            for r in caplog.records
        )

    def test_non_raising_error_status_non_json_body_is_retried(self) -> None:
        """A non-JSON 5xx body is bounded, ignored, and the status retried."""
        with patch(
            PATCH_TARGET,
            side_effect=[
                _mock_response(503, b"<html>Bad Gateway</html>"),
                _mock_response(200, self._ok_body()),
            ],
        ) as mock_urlopen:
            result = omdb_search_poster_v2(
                CleanedTitle("My Movie", 2020), self.API_KEY, type_="movie",
            )

        assert result == ("http://p.jpg", "omdb")
        assert mock_urlopen.call_count == 2

    def test_retry_delay_bounded_and_disabled_by_zero(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Backoff is bounded by max delay; zero base disables pauses."""
        monkeypatch.setattr(metadata_providers, "OMDB_RETRY_BASE_DELAY", 0.3)
        monkeypatch.setattr(metadata_providers, "OMDB_RETRY_MAX_DELAY", 1.0)
        delay1 = metadata_providers._retry_delay(1)
        delay2 = metadata_providers._retry_delay(2)
        delay3 = metadata_providers._retry_delay(3)
        assert 0.3 <= delay1 <= 0.36
        assert 0.6 <= delay2 <= 0.72
        assert 0.8 <= delay3 <= 1.0

        monkeypatch.setattr(metadata_providers, "OMDB_RETRY_BASE_DELAY", 0.0)
        assert metadata_providers._retry_delay(1) == 0.0


class _WaitCancelsEvent(threading.Event):
    """Event whose first wait() call simulates cancellation during backoff."""

    def wait(self, timeout: float | None = None) -> bool:
        self.set()
        return True


class TestOmdbCancellation:
    """OmdbSearchContext cancel_event stops OMDB retries and backoff waits."""

    API_KEY = "test_key_cancel"
    LOGGER = "filmoteka.infrastructure.metadata_providers"

    @staticmethod
    def _ok_body() -> bytes:
        return (
            b'{"Title": "My Movie", "Poster": "http://p.jpg", '
            b'"Response": "True"}'
        )

    def test_cancel_before_first_attempt_makes_no_request_and_does_not_cache(
        self,
    ) -> None:
        """Cancel before the call → OmdbSearchCancelled, zero network calls."""
        event = threading.Event()
        event.set()
        context = OmdbSearchContext(cancel_event=event)
        cleaned = CleanedTitle("My Movie", 2020)
        with patch(PATCH_TARGET) as mock_urlopen, pytest.raises(
            OmdbSearchCancelled,
        ):
            omdb_search_poster_v2(
                cleaned, self.API_KEY, type_="movie", context=context,
            )

        assert mock_urlopen.call_count == 0
        assert context.quota_exhausted is False
        key = context.cache_key(cleaned.title, cleaned.year, "movie")
        assert context.get_cached(key) == (False, None)

        # Clearing the cancel flag allows a fresh lookup that is not poisoned.
        event.clear()
        with patch(
            PATCH_TARGET, return_value=_mock_response(200, self._ok_body()),
        ) as mock_urlopen:
            result = omdb_search_poster_v2(
                cleaned, self.API_KEY, type_="movie", context=context,
            )
        assert result == ("http://p.jpg", "omdb")
        assert mock_urlopen.call_count == 1

    def test_cancel_during_backoff_aborts_wait_and_retry(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Cancel during retry backoff interrupts wait() and skips attempt 2."""
        monkeypatch.setattr(metadata_providers, "OMDB_RETRY_BASE_DELAY", 1.0)
        monkeypatch.setattr(
            metadata_providers.time,
            "sleep",
            lambda _delay: pytest.fail("time.sleep must not be used on cancel"),
        )
        event = _WaitCancelsEvent()
        context = OmdbSearchContext(cancel_event=event)
        with patch(
            PATCH_TARGET, side_effect=URLError("connection reset"),
        ) as mock_urlopen, pytest.raises(OmdbSearchCancelled):
            omdb_search_poster_v2(
                CleanedTitle("My Movie", 2020), self.API_KEY,
                type_="movie", context=context,
            )

        assert event.is_set()
        assert mock_urlopen.call_count == 1

    def test_cancel_set_between_attempts_prevents_next_attempt(self) -> None:
        """Cancel set by the first failure stops before the second attempt."""
        event = threading.Event()

        def side_effect(*_a: object, **_kw: object) -> object:
            event.set()
            raise URLError("connection reset")

        context = OmdbSearchContext(cancel_event=event)
        with patch(
            PATCH_TARGET, side_effect=side_effect,
        ) as mock_urlopen, pytest.raises(OmdbSearchCancelled):
            omdb_search_poster_v2(
                CleanedTitle("My Movie", 2020), self.API_KEY,
                type_="movie", context=context,
            )

        assert mock_urlopen.call_count == 1

    def test_quota_exhausted_by_other_worker_stops_retry_without_attempt(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Shared context marked quota-exhausted → no retry attempt starts."""
        monkeypatch.setattr(metadata_providers, "OMDB_RETRY_BASE_DELAY", 0.0)
        context = OmdbSearchContext()

        def side_effect(*_a: object, **_kw: object) -> object:
            context.mark_quota_exhausted()
            raise URLError("connection reset")

        with patch(
            PATCH_TARGET, side_effect=side_effect,
        ) as mock_urlopen, pytest.raises(OmdbQuotaExceeded):
            omdb_search_poster_v2(
                CleanedTitle("My Movie", 2020), self.API_KEY,
                type_="movie", context=context,
            )

        assert mock_urlopen.call_count == 1
        assert context.quota_exhausted is True


# ---------------------------------------------------------------------------
# omdb_search_poster (legacy) — must still work
# ---------------------------------------------------------------------------


class TestOmdbSearchPoster:
    """omdb_search_poster — poster URL lookup via OMDB API."""

    API_KEY = "test_key_123"

    def test_found_exact_with_year(self) -> None:
        """Happy path — exact match via ?t, poster found, year matches."""
        body = b"""
        {
            "Title": "The Matrix",
            "Year": "1999",
            "Poster": "https://m.media-amazon.com/images/M/abc123.jpg",
            "Response": "True"
        }
        """
        with patch(PATCH_TARGET, return_value=_mock_response(200, body)):
            result = omdb_search_poster("The Matrix", 1999, self.API_KEY)

        assert result is not None
        url, source = result
        assert url == "https://m.media-amazon.com/images/M/abc123.jpg"
        assert source == "omdb"

    def test_found_exact_without_year(self) -> None:
        """Exact match when year is None."""
        body = b"""
        {
            "Title": "Some Movie",
            "Poster": "https://m.media-amazon.com/images/M/xyz789.jpg",
            "Response": "True"
        }
        """
        with patch(PATCH_TARGET, return_value=_mock_response(200, body)):
            result = omdb_search_poster("Some Movie", None, self.API_KEY)

        assert result is not None
        url, source = result
        assert url == "https://m.media-amazon.com/images/M/xyz789.jpg"
        assert source == "omdb"

    def test_exact_not_found_fallback_to_search(self) -> None:
        """Exact match returns N/A, falls back to ?s search."""
        def side_effect(req: Any, **kw: Any) -> MagicMock:
            url = str(getattr(req, "full_url", ""))
            if "?t=" in url or "&t=" in url:
                return _mock_response(200, b"""
                    {"Response": "False", "Error": "Movie not found!"}
                """)
            return _mock_response(200, b"""
                {
                    "Search": [
                        {"Title": "Test Movie", "Year": "2020",
                         "Poster": "https://m.media-amazon.com/images/M/poster.jpg",
                         "imdbID": "tt1234567"},
                        {"Title": "Test Movie 2", "Year": "2021",
                         "Poster": "N/A", "imdbID": "tt7654321"}
                    ],
                    "totalResults": "2",
                    "Response": "True"
                }
            """)

        with patch(PATCH_TARGET, side_effect=side_effect):
            result = omdb_search_poster("Test Movie", 2020, self.API_KEY)

        assert result is not None
        url, source = result
        assert url == "https://m.media-amazon.com/images/M/poster.jpg"
        assert source == "omdb"

    def test_both_levels_na(self) -> None:
        """Both exact and search return N/A poster — returns None."""
        def side_effect(req: Any, **kw: Any) -> MagicMock:
            url = str(getattr(req, "full_url", ""))
            if "?t=" in url or "&t=" in url:
                return _mock_response(200, b"""
                    {"Title": "No Poster", "Poster": "N/A", "Response": "True"}
                """)
            return _mock_response(200, b"""
                {"Search": [], "totalResults": "0", "Response": "True"}
            """)

        with patch(PATCH_TARGET, side_effect=side_effect):
            result = omdb_search_poster("No Poster", 2000, self.API_KEY)

        assert result is None

    def test_no_results_at_all(self) -> None:
        """Exact not found, search returns empty — None."""
        def side_effect(req: Any, **kw: Any) -> MagicMock:
            url = str(getattr(req, "full_url", ""))
            if "?t=" in url or "&t=" in url:
                return _mock_response(200, b"""
                    {"Response": "False", "Error": "Movie not found!"}
                """)
            return _mock_response(200, b"""
                {"Search": [], "totalResults": "0", "Response": "True"}
            """)

        with patch(PATCH_TARGET, side_effect=side_effect):
            result = omdb_search_poster("Unknown Movie", 2020, self.API_KEY)

        assert result is None

    def test_http_error(self) -> None:
        """Non-200 status code is handled gracefully."""
        with patch(PATCH_TARGET, return_value=_mock_response(401, b"{}")):
            result = omdb_search_poster("Any", 2000, self.API_KEY)

        assert result is None

    def test_network_error(self) -> None:
        """Network/connection error is handled gracefully."""
        with patch(PATCH_TARGET, side_effect=Exception("Connection refused")):
            result = omdb_search_poster("Any", 2000, self.API_KEY)

        assert result is None

    def test_invalid_json_response(self) -> None:
        """Malformed JSON response is handled gracefully."""
        with patch(PATCH_TARGET, return_value=_mock_response(200, b"not json")):
            result = omdb_search_poster("Any", 2000, self.API_KEY)

        assert result is None

    def test_year_param_in_url(self) -> None:
        """Year parameter is included in the URL when provided."""
        body = b'{"Title": "Test", "Poster": "http://poster.jpg", "Response": "True"}'
        with patch(PATCH_TARGET) as mock_urlopen:
            mock_urlopen.return_value = _mock_response(200, body)
            omdb_search_poster("Test", 2022, self.API_KEY)

        call_url = mock_urlopen.call_args[0][0].full_url
        assert "y=2022" in call_url
        assert "apikey=test_key_123" in call_url
        assert "t=Test" in call_url

    def test_search_parameter_in_url(self) -> None:
        """When exact fails, search uses ?s parameter."""
        call_log: list[str] = []

        def side_effect(req: Any, **kw: Any) -> MagicMock:
            url = str(getattr(req, "full_url", ""))
            call_log.append(url)
            if "?t=" in url or "&t=" in url:
                return _mock_response(200, b"""
                    {"Response": "False", "Error": "Movie not found!"}
                """)
            return _mock_response(200, b"""
                {"Search": [{"Title": "M", "Poster": "http://p.jpg",
                              "imdbID": "tt1"}], "Response": "True"}
            """)

        with patch(PATCH_TARGET, side_effect=side_effect):
            result = omdb_search_poster("My Movie", 2020, self.API_KEY)

        assert result is not None
        assert len(call_log) == 2
        assert "t=My+Movie" in call_log[0]
        assert "s=My+Movie" in call_log[1]


# ---------------------------------------------------------------------------
# POSTER-014 — strict candidate validation, family safety
# ---------------------------------------------------------------------------


class TestPoster014StrictValidation:
    """Strict OMDB exact/search validation, episode numbers and family safety."""

    API_KEY = "test_key_poster014"

    @staticmethod
    def _json(data: dict[str, Any]) -> bytes:
        return json.dumps(data, ensure_ascii=False).encode()

    def test_exact_foreign_title_rejected_and_search_used(self) -> None:
        """Exact response with another Title is ignored; search match wins."""
        def side_effect(req: Any, **kw: Any) -> MagicMock:
            url = str(getattr(req, "full_url", ""))
            if "?t=" in url or "&t=" in url:
                return _mock_response(200, self._json({
                    "Title": "Чужой ужас", "Year": "2005",
                    "Poster": "http://evil.jpg", "Response": "True",
                }))
            return _mock_response(200, self._json({
                "Search": [{
                    "Title": "Зеленые моря", "Year": "2005",
                    "Poster": "http://good.jpg", "imdbID": "tt111",
                }],
                "Response": "True",
            }))

        with patch(PATCH_TARGET, side_effect=side_effect):
            result = omdb_search_poster_v2(
                CleanedTitle("Зеленые моря", 2005), self.API_KEY,
                type_="movie",
            )

        assert result == ("http://good.jpg", "omdb")

    def test_exact_wrong_year_rejected(self) -> None:
        """Exact response with a different year is rejected."""
        body = self._json({
            "Title": "Зеленые моря", "Year": "1999",
            "Poster": "http://wrong-year.jpg", "Response": "True",
        })
        def side_effect(req: Any, **kw: Any) -> MagicMock:
            url = str(getattr(req, "full_url", ""))
            if "?t=" in url or "&t=" in url:
                return _mock_response(200, body)
            return _mock_response(200, self._json({
                "Response": "False", "Error": "Movie not found!",
            }))

        with patch(PATCH_TARGET, side_effect=side_effect):
            result = omdb_search_poster_v2(
                CleanedTitle("Зеленые моря", 2005), self.API_KEY,
                type_="movie",
            )
        assert result is None

    def test_exact_wrong_type_rejected(self) -> None:
        """Exact response with a different Type is rejected."""
        body = self._json({
            "Title": "Зеленые моря", "Year": "2005", "Type": "series",
            "Poster": "http://wrong-type.jpg", "Response": "True",
        })
        def side_effect(req: Any, **kw: Any) -> MagicMock:
            url = str(getattr(req, "full_url", ""))
            if "?t=" in url or "&t=" in url:
                return _mock_response(200, body)
            return _mock_response(200, self._json({
                "Response": "False", "Error": "Movie not found!",
            }))

        with patch(PATCH_TARGET, side_effect=side_effect):
            result = omdb_search_poster_v2(
                CleanedTitle("Зеленые моря", 2005), self.API_KEY,
                type_="movie",
            )
        assert result is None

    def test_leading_episode_number_matches_and_clean_title_strips_it(self) -> None:
        """«05 Зеленые моря» matches «Зелёные моря» (ё/е + episode prefix)."""
        cleaned = clean_title_for_omdb("05 Зеленые моря")
        assert cleaned.title == "Зеленые моря"

        body = self._json({
            "Title": "Зелёные моря", "Year": "2005",
            "Poster": "http://green-sea.jpg", "Response": "True",
        })
        with patch(PATCH_TARGET, return_value=_mock_response(200, body)):
            result = omdb_search_poster_v2(
                CleanedTitle("05 Зеленые моря", 2005), self.API_KEY,
                type_="movie",
            )
        assert result == ("http://green-sea.jpg", "omdb")

    def test_ordinary_titles_with_numbers_not_stripped(self) -> None:
        assert clean_title_for_omdb("12 стульев").title == "12 стульев"
        assert clean_title_for_omdb("9 рота").title == "9 рота"

    @pytest.mark.parametrize("title", ["", "   ", "05", "5", "1234", "Я", "!!"])
    def test_unsearchable_titles_make_no_requests(self, title: str) -> None:
        with patch(PATCH_TARGET) as mock_urlopen:
            result = omdb_search_poster_v2(
                CleanedTitle(title, 2005), self.API_KEY, type_="movie",
            )
        assert result is None
        assert mock_urlopen.call_count == 0

    def test_year_only_fuzzy_candidate_rejected(self) -> None:
        """A search candidate matching only by year is rejected."""
        def side_effect(req: Any, **kw: Any) -> MagicMock:
            url = str(getattr(req, "full_url", ""))
            if "?t=" in url or "&t=" in url:
                return _mock_response(200, self._json({
                    "Response": "False", "Error": "Movie not found!",
                }))
            return _mock_response(200, self._json({
                "Search": [{
                    "Title": "Совсем другое кино", "Year": "2005",
                    "Poster": "http://evil.jpg", "imdbID": "tt999",
                }],
                "Response": "True",
            }))

        with patch(PATCH_TARGET, side_effect=side_effect):
            result = omdb_search_poster_v2(
                CleanedTitle("Зеленые моря", 2005), self.API_KEY,
                type_="movie",
            )
        assert result is None

    def test_loose_substring_candidate_rejected(self) -> None:
        """A partial-word candidate that old substring matching accepted."""
        def side_effect(req: Any, **kw: Any) -> MagicMock:
            url = str(getattr(req, "full_url", ""))
            if "?t=" in url or "&t=" in url:
                return _mock_response(200, self._json({
                    "Response": "False", "Error": "Movie not found!",
                }))
            return _mock_response(200, self._json({
                "Search": [{
                    "Title": "Моря", "Year": "2005",
                    "Poster": "http://evil.jpg", "imdbID": "tt888",
                }],
                "Response": "True",
            }))

        with patch(PATCH_TARGET, side_effect=side_effect):
            result = omdb_search_poster_v2(
                CleanedTitle("Зеленые моря", 2005), self.API_KEY,
                type_="movie",
            )
        assert result is None

    def test_ambiguous_equal_candidates_return_none(self) -> None:
        """Two equally good candidates are ambiguous → None."""
        def side_effect(req: Any, **kw: Any) -> MagicMock:
            url = str(getattr(req, "full_url", ""))
            if "?t=" in url or "&t=" in url:
                return _mock_response(200, self._json({
                    "Response": "False", "Error": "Movie not found!",
                }))
            return _mock_response(200, self._json({
                "Search": [
                    {"Title": "Зеленые моря", "Year": "2005",
                     "Poster": "http://a.jpg", "imdbID": "tt1"},
                    {"Title": "Зеленые моря", "Year": "2005",
                     "Poster": "http://b.jpg", "imdbID": "tt2"},
                ],
                "Response": "True",
            }))

        with patch(PATCH_TARGET, side_effect=side_effect):
            result = omdb_search_poster_v2(
                CleanedTitle("Зеленые моря", 2005), self.API_KEY,
                type_="movie",
            )
        assert result is None

    @pytest.mark.parametrize("rated,genre", [
        ("R", "Drama"),
        ("NC-17", "Drama"),
        ("X", "Drama"),
        ("TV-MA", "Drama"),
        ("PG", "Horror, Thriller"),
    ])
    def test_family_safe_exact_rejects_adult_or_horror(
        self, rated: str, genre: str,
    ) -> None:
        body = self._json({
            "Title": "Зеленые моря", "Year": "2005",
            "Rated": rated, "Genre": genre,
            "Poster": "http://unsafe.jpg", "Response": "True",
        })
        def side_effect(req: Any, **kw: Any) -> MagicMock:
            url = str(getattr(req, "full_url", ""))
            if "?t=" in url or "&t=" in url:
                return _mock_response(200, body)
            return _mock_response(200, self._json({
                "Response": "False", "Error": "Movie not found!",
            }))

        with patch(PATCH_TARGET, side_effect=side_effect):
            result = omdb_search_poster_v2(
                CleanedTitle("Зеленые моря", 2005), self.API_KEY,
                type_="movie", family_safe=True,
            )
        assert result is None

    def test_family_safe_exact_accepts_safe_rating(self) -> None:
        body = self._json({
            "Title": "Зеленые моря", "Year": "2005",
            "Rated": "PG", "Genre": "Family, Adventure",
            "Poster": "http://safe.jpg", "Response": "True",
        })
        with patch(PATCH_TARGET, return_value=_mock_response(200, body)):
            result = omdb_search_poster_v2(
                CleanedTitle("Зеленые моря", 2005), self.API_KEY,
                type_="movie", family_safe=True,
            )
        assert result == ("http://safe.jpg", "omdb")

    def test_family_safe_search_fetches_details_and_accepts_safe(self) -> None:
        call_log: list[str] = []

        def side_effect(req: Any, **kw: Any) -> MagicMock:
            url = str(getattr(req, "full_url", ""))
            call_log.append(url)
            if "?t=" in url or "&t=" in url:
                return _mock_response(200, self._json({
                    "Response": "False", "Error": "Movie not found!",
                }))
            if "?i=" in url or "&i=" in url:
                return _mock_response(200, self._json({
                    "Title": "Зеленые моря", "Year": "2005",
                    "Rated": "G", "Genre": "Animation, Family",
                    "Poster": "http://safe-details.jpg", "Response": "True",
                }))
            return _mock_response(200, self._json({
                "Search": [{
                    "Title": "Зеленые моря", "Year": "2005",
                    "Poster": "http://candidate.jpg", "imdbID": "tt123",
                }],
                "Response": "True",
            }))

        with patch(PATCH_TARGET, side_effect=side_effect):
            result = omdb_search_poster_v2(
                CleanedTitle("Зеленые моря", 2005), self.API_KEY,
                type_="movie", family_safe=True,
            )

        assert result == ("http://safe-details.jpg", "omdb")
        assert any("i=tt123" in url for url in call_log)

    def test_family_safe_search_fetches_details_and_rejects_horror(self) -> None:
        def side_effect(req: Any, **kw: Any) -> MagicMock:
            url = str(getattr(req, "full_url", ""))
            if "?t=" in url or "&t=" in url:
                return _mock_response(200, self._json({
                    "Response": "False", "Error": "Movie not found!",
                }))
            if "?i=" in url or "&i=" in url:
                return _mock_response(200, self._json({
                    "Title": "Зеленые моря", "Year": "2005",
                    "Rated": "R", "Genre": "Horror",
                    "Poster": "http://unsafe-details.jpg", "Response": "True",
                }))
            return _mock_response(200, self._json({
                "Search": [{
                    "Title": "Зеленые моря", "Year": "2005",
                    "Poster": "http://candidate.jpg", "imdbID": "tt123",
                }],
                "Response": "True",
            }))

        with patch(PATCH_TARGET, side_effect=side_effect):
            result = omdb_search_poster_v2(
                CleanedTitle("Зеленые моря", 2005), self.API_KEY,
                type_="movie", family_safe=True,
            )
        assert result is None
