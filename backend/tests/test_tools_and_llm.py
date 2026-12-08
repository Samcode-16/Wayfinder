"""Automated tests for LLM fallback configuration and geo/hotel/places/weather tools."""
from datetime import date, timedelta

import httpx
import pytest

import app.llm as llm_mod
from app.schemas import TripRequest
from app.tools.geo import geocode
from app.tools.hotels import search_hotels
from app.tools.places import find_attractions
from app.tools.weather import get_weather


def test_llm_configured_providers_and_missing_error(monkeypatch):
    llm_mod._candidates.cache_clear()
    monkeypatch.setattr(llm_mod.settings, "groq_api_key", None)
    monkeypatch.setattr(llm_mod.settings, "google_api_key", None)
    monkeypatch.setattr(llm_mod.settings, "hf_token", None)

    assert llm_mod.configured_providers() == []
    with pytest.raises(RuntimeError, match="No LLM configured"):
        llm_mod.structured_llm(TripRequest)
    llm_mod._candidates.cache_clear()


@pytest.mark.asyncio
async def test_geocode_geoapify_then_nominatim_fallback(monkeypatch):
    import app.tools.geo as geo_mod

    calls = []

    class MockClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, url, params=None, **kwargs):
            calls.append(url)
            if "geoapify" in url:
                return type("R", (), {"status_code": 500, "json": lambda self: {}})()
            return type(
                "R",
                (),
                {
                    "status_code": 200,
                    "raise_for_status": lambda self: None,
                    "json": lambda self: [
                        {
                            "lat": "52.3676",
                            "lon": "4.9041",
                            "display_name": "Amsterdam, Netherlands",
                            "address": {"country_code": "nl", "country": "Netherlands"},
                        }
                    ],
                },
            )()

    monkeypatch.setattr(geo_mod.settings, "geoapify_api_key", "geo_key")
    monkeypatch.setattr(httpx, "AsyncClient", MockClient)

    res = await geocode("Amsterdam")
    assert res is not None
    assert res["lat"] == 52.3676
    assert res["country_code"] == "NL"
    assert any("geoapify" in u for u in calls)
    assert any("nominatim" in u for u in calls)
    assert await geocode("") is None


@pytest.mark.asyncio
async def test_search_hotels_live_and_error_fallback(monkeypatch):
    import app.tools.hotels as hotels_mod

    req = TripRequest(
        origin="Madrid",
        destination="Amsterdam",
        start_date=(date.today() + timedelta(days=30)).isoformat(),
        end_date=(date.today() + timedelta(days=33)).isoformat(),
        travelers=2,
        currency="EUR",
    )

    # 1) No key -> demo fallback with warning
    monkeypatch.setattr(hotels_mod.settings, "serpapi_api_key", None)
    opts_demo, warns_demo = await search_hotels(req, fx=1.0)
    assert len(opts_demo) > 0 and all(h.source == "demo" for h in opts_demo)
    assert any("SERPAPI_API_KEY" in w for w in warns_demo)

    # 2) Valid SerpAPI payload
    monkeypatch.setattr(hotels_mod.settings, "serpapi_api_key", "serp_key")

    class LiveClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, url, params=None, **kwargs):
            return type(
                "R",
                (),
                {
                    "raise_for_status": lambda self: None,
                    "json": lambda self: {
                        "properties": [
                            {
                                "property_token": "tok-1",
                                "name": "Canal House",
                                "rate_per_night": {"extracted_lowest": 190},
                                "overall_rating": 4.7,
                                "hotel_class": "4-star hotel",
                                "gps_coordinates": {"latitude": 52.37, "longitude": 4.89},
                                "amenities": ["Wi-Fi", "Breakfast"],
                            }
                        ]
                    },
                },
            )()

    monkeypatch.setattr(httpx, "AsyncClient", LiveClient)
    opts_live, warns_live = await search_hotels(req, fx=1.0)
    assert len(opts_live) == 1
    assert opts_live[0].id == "tok-1"
    assert opts_live[0].stars == 4
    assert warns_live == []

    # 3) SerpAPI network failure -> demo fallback with warning
    class FailingClient(LiveClient):
        async def get(self, url, params=None, **kwargs):
            raise httpx.ReadTimeout("timeout")

    monkeypatch.setattr(httpx, "AsyncClient", FailingClient)
    opts_err, warns_err = await search_hotels(req, fx=1.0)
    assert len(opts_err) > 0 and all(h.source == "demo" for h in opts_err)
    assert any("Live hotel search failed" in w for w in warns_err)


@pytest.mark.asyncio
async def test_find_attractions_ranks_and_deduplicates(monkeypatch):
    class OverpassClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def post(self, url, data=None, **kwargs):
            return type(
                "R",
                (),
                {
                    "raise_for_status": lambda self: None,
                    "json": lambda self: {
                        "elements": [
                            {"lat": 52.36, "lon": 4.88, "tags": {"name": "Small Spot", "tourism": "viewpoint"}},
                            {
                                "center": {"lat": 52.360, "lon": 4.885},
                                "tags": {
                                    "name": "Rijksmuseum",
                                    "tourism": "museum",
                                    "wikipedia": "en:Rijksmuseum",
                                    "wikidata": "Q190804",
                                },
                            },
                            {"lat": 52.361, "lon": 4.886, "tags": {"name": "Rijksmuseum", "tourism": "museum"}},
                            {"lat": 52.362, "lon": 4.887, "tags": {"tourism": "museum"}},  # missing name -> ignored
                        ]
                    },
                },
            )()

    monkeypatch.setattr(httpx, "AsyncClient", OverpassClient)
    acts = await find_attractions(52.3676, 4.9041)
    assert [a.name for a in acts] == ["Rijksmuseum", "Small Spot"]
    assert acts[0].wikipedia == "en:Rijksmuseum"


@pytest.mark.asyncio
async def test_get_weather_forecast_vs_historical_branches(monkeypatch):
    seen_urls = []

    class WeatherClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, url, params=None, **kwargs):
            seen_urls.append(url)
            is_forecast = "forecast" in url
            payload = {
                "daily": {
                    "time": ["2026-01-01", "2026-01-02"],
                    "weather_code": [0, 61],
                    "temperature_2m_max": [20.0, 15.0],
                    "temperature_2m_min": [12.0, 9.0],
                    **(
                        {"precipitation_probability_max": [10, 80]}
                        if is_forecast
                        else {"precipitation_sum": [0.0, 4.2]}
                    ),
                }
            }
            return type("R", (), {"raise_for_status": lambda self: None, "json": lambda self: payload})()

    monkeypatch.setattr(httpx, "AsyncClient", WeatherClient)

    near_start = date.today() + timedelta(days=2)
    near_end = date.today() + timedelta(days=3)
    w_near = await get_weather(52.37, 4.90, near_start, near_end)
    assert len(w_near) == 2
    assert w_near[0].kind == "forecast" and w_near[0].summary == "Clear"
    assert w_near[1].rain_prob == 80 and w_near[1].summary == "Light rain"

    far_start = date.today() + timedelta(days=60)
    far_end = date.today() + timedelta(days=61)
    w_far = await get_weather(52.37, 4.90, far_start, far_end)
    assert len(w_far) == 2
    assert w_far[0].kind == "historical" and w_far[1].precip_mm == 4.2
    assert any("api.open-meteo.com/v1/forecast" in u for u in seen_urls)
    assert any("archive-api.open-meteo.com/v1/archive" in u for u in seen_urls)
