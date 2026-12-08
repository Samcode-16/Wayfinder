"""End-to-end FastAPI HTTP, SSE streaming, SQLite checkpoint, and post-approval re-planning tests."""
import json
from datetime import date, timedelta

from fastapi.testclient import TestClient
from langchain_core.messages import HumanMessage

import app.config as cfg
import app.graph as g
import app.main as m
from app.schemas import Activity, DayPlan, DayWeather, ItineraryItem, TripPlan, TripRequest

START = (date.today() + timedelta(days=60)).isoformat()
END = (date.today() + timedelta(days=63)).isoformat()


class FakeLLM:
    def __init__(self, schema):
        self.schema = schema

    async def ainvoke(self, messages):
        if self.schema is TripRequest:
            text = " ".join(m.content for m in messages if isinstance(m, HumanMessage)).lower()
            has_dest = "amsterdam" in text
            return TripRequest(
                origin="Madrid",
                origin_iata="MAD",
                destination="Amsterdam" if has_dest else None,
                destination_iata="AMS" if has_dest else None,
                start_date=START,
                end_date=END,
                travelers=2,
                budget=4000,
                currency="EUR",
            )
        content = messages[-1].content
        has_feedback = '"feedback": null' not in content and '"feedback"' in content
        return TripPlan(
            title="Amsterdam Escape",
            summary="Revised plan" if has_feedback else "Initial plan",
            days=[
                DayPlan(
                    date=START,
                    theme="Canals" + (" (updated)" if has_feedback else ""),
                    items=[
                        ItineraryItem(
                            time_of_day="morning",
                            title="Museum Walk",
                            description="Explore the canal ring.",
                            place="Rijksmuseum",
                            est_cost=25,
                        )
                    ],
                )
                for _ in range(4)
            ],
            local_currency="EUR",
            tips=["Walk along the canals."],
        )


def _parse_sse(raw_text: str) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    for block in raw_text.strip().split("\n\n"):
        if not block.strip():
            continue
        ev_name = None
        data_line = None
        for line in block.splitlines():
            if line.startswith("event: "):
                ev_name = line[len("event: "):].strip()
            elif line.startswith("data: "):
                data_line = line[len("data: "):].strip()
        if ev_name and data_line is not None:
            events.append((ev_name, json.loads(data_line)))
    return events


def _patch_runtime(monkeypatch, tmp_path):
    monkeypatch.setattr(cfg.settings, "db_path", str(tmp_path / "e2e.sqlite"))
    monkeypatch.setattr(cfg.settings, "serpapi_api_key", None)
    monkeypatch.setattr(g, "structured_llm", lambda schema: FakeLLM(schema))

    async def fake_geocode(query: str):
        return {"lat": 52.3676, "lon": 4.9041, "name": query, "country_code": "NL" if "amsterdam" in query.lower() else "ES"}

    async def fake_attractions(lat: float, lon: float):
        return [Activity(name="Rijksmuseum", category="museum", lat=52.36, lon=4.8852)]

    async def fake_weather(lat: float, lon: float, start, end):
        return [DayWeather(date=START, summary="Clear", tmax=18.0, tmin=10.0, rain_prob=10, kind="forecast")]

    async def fake_rate(base: str, target: str):
        return 1.0

    monkeypatch.setattr(g, "geocode", fake_geocode)
    monkeypatch.setattr(g, "find_attractions", fake_attractions)
    monkeypatch.setattr(g, "get_weather", fake_weather)
    monkeypatch.setattr(g, "get_rate", fake_rate)
    monkeypatch.setattr(
        "app.tools.email.Settings",
        lambda: cfg.Settings(smtp_host=None, resend_api_key=None, brevo_api_key=None),
    )


def test_health_and_validation(monkeypatch, tmp_path):
    _parse_sse("")  # ensure helper handles empty input
    _patch_runtime(monkeypatch, tmp_path)

    with TestClient(m.app) as client:
        h = client.get("/api/health")
        assert h.status_code == 200
        body = h.json()
        assert body["status"] == "ok"
        assert "llm_providers" in body

        bad = client.post("/api/chat", json={})
        assert bad.status_code == 400

        unknown = client.get("/api/threads/non-existent-id")
        assert unknown.status_code == 404


def test_full_http_sse_lifecycle_and_post_approval_replanning(monkeypatch, tmp_path):
    _patch_runtime(monkeypatch, tmp_path)

    with TestClient(m.app) as client:
        # 1) Start trip missing destination -> clarify interrupt via SSE
        r1 = client.post("/api/chat", json={"message": "Trip from Madrid next month"})
        assert r1.status_code == 200
        ev1 = _parse_sse(r1.text)
        thread_id = next(d["thread_id"] for name, d in ev1 if name == "thread")
        clarify = next(d for name, d in ev1 if name == "interrupt")
        assert clarify["type"] == "clarify"
        assert clarify["missing"] == ["destination"]
        assert ev1[-1][0] == "done"

        # 2) Resume clarification -> parallel fan-out -> optimize -> compose -> approval interrupt
        r2 = client.post("/api/chat", json={"thread_id": thread_id, "resume": "Amsterdam please"})
        assert r2.status_code == 200
        ev2 = _parse_sse(r2.text)
        step_nodes = {d["node"] for name, d in ev2 if name == "step"}
        assert {"prepare", "flights", "hotels", "activities", "weather", "optimize", "compose"}.issubset(step_nodes)
        approval = next(d for name, d in ev2 if name == "interrupt")
        assert approval["type"] == "approval"
        assert approval["plan"]["days"][0]["items"][0]["lat"] == 52.36  # grounded coordinate

        # 3) Thread state restoration check (GET /api/threads/{thread_id})
        snap = client.get(f"/api/threads/{thread_id}")
        assert snap.status_code == 200
        snap_data = snap.json()
        assert snap_data["pending_interrupt"]["type"] == "approval"
        flights = snap_data["state"]["flights"]
        hotels = snap_data["state"]["hotels"]
        initial_sel = snap_data["state"]["selection"]
        assert len(flights) > 1 and len(hotels) > 1

        # 4) Pre-approval re-plan via text feedback
        r3 = client.post(
            "/api/chat",
            json={"thread_id": thread_id, "resume": {"approved": False, "feedback": "Add more museums"}},
        )
        ev3 = _parse_sse(r3.text)
        approval_fb = next(d for name, d in ev3 if name == "interrupt")
        assert approval_fb["plan"]["summary"] == "Revised plan"

        # 5) Approve plan -> graph reaches END (no pending interrupt)
        r4 = client.post("/api/chat", json={"thread_id": thread_id, "resume": {"approved": True}})
        ev4 = _parse_sse(r4.text)
        assert not any(name == "interrupt" for name, _ in ev4)
        snap_done = client.get(f"/api/threads/{thread_id}").json()
        assert snap_done["pending_interrupt"] is None

        # 6) Post-END interactive re-planning: switch flight & hotel when no interrupt is active
        other_hotel = next(h for h in hotels if h["id"] != initial_sel["hotel_id"])
        r5 = client.post("/api/chat", json={"thread_id": thread_id, "select": {"hotel_id": other_hotel["id"]}})
        assert r5.status_code == 200
        ev5 = _parse_sse(r5.text)
        post_approval = next(d for name, d in ev5 if name == "interrupt")
        assert post_approval["type"] == "approval"
        assert post_approval["selection"]["hotel_id"] == other_hotel["id"]
        assert post_approval["plan"]["summary"] == "Revised plan"

        # Approve again, then test post-END text feedback injection via resume
        client.post("/api/chat", json={"thread_id": thread_id, "resume": {"approved": True}})
        other_flight = next(f for f in flights if f["id"] != initial_sel["flight_id"])
        r6 = client.post("/api/chat", json={"thread_id": thread_id, "resume": {"flight_id": other_flight["id"]}})
        ev6 = _parse_sse(r6.text)
        post_flight_approval = next(d for name, d in ev6 if name == "interrupt")
        assert post_flight_approval["selection"]["flight_id"] == other_flight["id"]
        assert post_flight_approval["selection"]["hotel_id"] == other_hotel["id"]

        # 7) In-chat email detection & /api/email endpoint using SQLite state
        r_ask_email = client.post("/api/chat", json={"thread_id": thread_id, "message": "Please email my itinerary"})
        ev_ask = _parse_sse(r_ask_email.text)
        assert next(d for name, d in ev_ask if name == "interrupt")["type"] == "ask_email"

        r_send_chat = client.post(
            "/api/chat", json={"thread_id": thread_id, "message": "send to traveler@example.com"}
        )
        ev_sent = _parse_sse(r_send_chat.text)
        sent_it = next(d for name, d in ev_sent if name == "interrupt")
        assert sent_it["type"] == "email_confirmation"
        assert sent_it["email"] == "traveler@example.com"

        # Direct /api/email checks
        bad_email = client.post("/api/email", json={"email": "not-an-email", "thread_id": thread_id})
        assert bad_email.status_code == 400

        no_plan = client.post("/api/email", json={"email": "traveler@example.com"})
        assert no_plan.status_code == 400

        ok_email = client.post("/api/email", json={"email": "traveler@example.com", "thread_id": thread_id})
        assert ok_email.status_code == 200
        assert ok_email.json()["ok"] is True
