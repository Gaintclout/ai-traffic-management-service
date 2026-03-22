#!/usr/bin/env python3
"""
scripts/simulate_camera.py
==========================
Simulates 4 camera feeds sending vehicle detection data to the API.
Use this to test the full pipeline without real cameras or YOLO.

What it does:
  1. Creates (or reuses) a test junction via POST /api/junctions
  2. Registers 4 cameras (N/S/E/W)
  3. Every 10 seconds, sends synthetic vehicle counts for each camera
  4. Every 30 seconds, prints the current signal decision
  5. Simulates special events (emergency, bottleneck, accident) on demand

Usage:
    # Basic simulation (runs forever)
    python scripts/simulate_camera.py

    # Simulate emergency vehicle after 30 seconds
    python scripts/simulate_camera.py --with-emergency

    # Simulate accident on north lane
    python scripts/simulate_camera.py --with-accident

    # Point at a different API host
    python scripts/simulate_camera.py --api-url http://myserver:8000
"""
import asyncio
import argparse
import random
import sys
import os
import time
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    import httpx
except ImportError:
    print("❌  httpx not installed. Run: pip install httpx")
    sys.exit(1)


# ── Traffic patterns (vehicles per 10-second window) ─────
# Each tuple: (min_2w, max_2w, min_4w, max_4w, min_hv, max_hv)
PATTERNS = {
    "light":    (0, 3,  0, 2,  0, 0),
    "moderate": (2, 8,  2, 5,  0, 1),
    "heavy":    (5, 15, 4, 10, 1, 3),
    "gridlock": (8, 20, 6, 15, 2, 5),
}

LANE_PATTERNS = {
    "north": "heavy",
    "south": "moderate",
    "east":  "light",
    "west":  "moderate",
}

QUEUE_SEED_RANGES = {
    "light":    ((0, 2), (0, 1), (0, 1), (0, 0)),
    "moderate": ((3, 7), (1, 3), (2, 4), (0, 1)),
    "heavy":    ((8, 16), (2, 5), (5, 10), (1, 3)),
    "gridlock": ((16, 28), (4, 8), (10, 18), (2, 5)),
}


def random_counts(pattern: str) -> dict:
    p = PATTERNS[pattern]
    count_2w = random.randint(p[0], p[1])
    count_4w = random.randint(p[2], p[3])
    count_hv = random.randint(p[4], p[5])
    count_3w = random.randint(0, max(1, count_2w // 3))
    flow_speed = random.uniform(5.0, 60.0) if count_4w > 0 else 0.0
    if pattern == "gridlock":
        flow_speed = random.uniform(0.0, 8.0)
    return {
        "count_2w": count_2w,
        "count_3w": count_3w,
        "count_4w": count_4w,
        "count_hv": count_hv,
        "flow_speed_kmh": round(flow_speed, 1),
    }


def seeded_queue(pattern: str) -> dict:
    ranges = QUEUE_SEED_RANGES[pattern]
    return {
        "count_2w": random.randint(*ranges[0]),
        "count_3w": random.randint(*ranges[1]),
        "count_4w": random.randint(*ranges[2]),
        "count_hv": random.randint(*ranges[3]),
    }


class TrafficSimulator:
    def __init__(self, api_url: str, with_emergency: bool, with_accident: bool):
        self.api_url       = api_url.rstrip("/")
        self.with_emergency = with_emergency
        self.with_accident  = with_accident
        self.junction_id   = None
        self.cameras: dict[str, str] = {}   # direction → camera_id
        self.lane_queues: dict[str, dict[str, int]] = {}
        self.current_green_direction: str | None = None
        self.active_emergency_direction: str | None = None
        self.accident_active_directions: set[str] = set()
        self.tick          = 0

    async def setup(self, client: httpx.AsyncClient):
        print(f"\n{'─'*60}")
        print(f"  Traffic Simulator → {self.api_url}")
        print(f"{'─'*60}")

        # Create junction
        payload = {
            "name": f"Simulation Junction {int(time.time())}",
            "scenario_type": "junction",
            "lat": 12.9751, "lng": 77.6099,
            "city": "Bengaluru",
            "description": "Synthetic test junction",
            "road_config": {
                "road_width_m": 14.0, "lanes": 4,
                "surface_type": "asphalt",
                "official_speed_cap_kmh": 50,
            }
        }
        resp = await client.post(f"{self.api_url}/api/junctions", json=payload)
        resp.raise_for_status()
        self.junction_id = resp.json()["id"]
        print(f"\n  ✅  Junction created:  {self.junction_id}")

        # Create 4 cameras
        for direction in ["north", "south", "east", "west"]:
            cam_payload = {
                "rtsp_url": f"rtsp://sim-host/junction/{direction}",
                "lane_direction": direction,
                "position_label": f"{direction.title()} simulation camera",
            }
            resp = await client.post(
                f"{self.api_url}/api/junctions/{self.junction_id}/cameras",
                json=cam_payload
            )
            resp.raise_for_status()
            self.cameras[direction] = resp.json()["id"]
            self.lane_queues[direction] = seeded_queue(LANE_PATTERNS[direction])
            print(f"  ✅  Camera [{direction}]:   {self.cameras[direction]}")

        print(f"\n  Dashboard: {self.api_url}/docs")
        print(f"  WebSocket: ws://localhost:8000/ws/{self.junction_id}")
        print(f"\n  Starting simulation (Ctrl+C to stop)...\n")

    def _arrivals_for_lane(self, direction: str) -> dict:
        pattern = LANE_PATTERNS[direction]
        if direction == "north" and self.tick % 5 == 0 and self.tick > 0:
            pattern = "gridlock"
        if direction in self.accident_active_directions:
            pattern = "gridlock"
        return random_counts(pattern)

    def _drain_rate_for_lane(self, direction: str) -> float:
        if self.active_emergency_direction == direction:
            return 0.90
        if direction in self.accident_active_directions:
            return 0.0
        if self.current_green_direction == direction:
            return 0.65
        return 0.05

    def _apply_queue_dynamics(self, direction: str) -> dict:
        arrivals = self._arrivals_for_lane(direction)
        queue = self.lane_queues[direction]
        drain_rate = self._drain_rate_for_lane(direction)

        updated: dict[str, int] = {}
        for key in ("count_2w", "count_3w", "count_4w", "count_hv"):
            queued = queue[key]
            incoming = arrivals[key]
            discharged = min(
                queued + incoming,
                int(round(incoming * drain_rate + queued * drain_rate))
            )
            updated[key] = max(0, queued + incoming - discharged)

        if (
            direction not in self.accident_active_directions
            and (self.current_green_direction == direction or self.active_emergency_direction == direction)
        ):
            updated["count_2w"] = min(updated["count_2w"], random.randint(2, 5))
            updated["count_3w"] = min(updated["count_3w"], random.randint(0, 2))
            updated["count_4w"] = min(updated["count_4w"], random.randint(1, 3))
            updated["count_hv"] = min(updated["count_hv"], random.randint(0, 1))

        self.lane_queues[direction] = updated
        return updated

    def _flow_speed_for_lane(self, direction: str, counts: dict) -> float:
        queued_total = sum(counts.values())
        if direction in self.accident_active_directions:
            return round(random.uniform(0.0, 4.0), 1)
        if self.active_emergency_direction == direction:
            return round(random.uniform(35.0, 55.0), 1)
        if self.current_green_direction == direction and queued_total <= 4:
            return round(random.uniform(28.0, 48.0), 1)
        if queued_total == 0:
            return 0.0
        if queued_total > 20:
            return round(random.uniform(2.0, 10.0), 1)
        return round(random.uniform(8.0, 28.0), 1)

    async def send_counts(self, client: httpx.AsyncClient):
        """Send queue snapshots for all 4 cameras."""
        for direction, camera_id in self.cameras.items():
            counts = self._apply_queue_dynamics(direction)
            payload = {
                **counts,
                "flow_speed_kmh": self._flow_speed_for_lane(direction, counts),
                "camera_id": camera_id,
                "bucket": datetime.now(timezone.utc).isoformat(),
            }

            try:
                resp = await client.post(
                    f"{self.api_url}/api/detections/ingest",
                    params={"junction_id": self.junction_id},
                    json=payload,
                )
                if resp.status_code != 201:
                    print(f"  ⚠️  Ingest failed [{direction}]: {resp.text[:80]}")
            except Exception as e:
                print(f"  ⚠️  Ingest error [{direction}]: {e}")

    async def print_decision(self, client: httpx.AsyncClient):
        """Fetch and print the current signal decision."""
        try:
            resp = await client.post(
                f"{self.api_url}/api/decisions/{self.junction_id}/compute"
            )
            if resp.status_code == 200:
                d = resp.json()
                phase    = d.get("signal_phase", "?").upper()
                duration = d.get("green_duration_s", "-")
                reason   = d.get("trigger_reason", "?")
                emerg    = "🚨 EMERGENCY" if d.get("emergency_active") else ""
                snapshot = d.get("factor_snapshot") or {}
                self.current_green_direction = None
                active_lane = "-"
                if d.get("emergency_active"):
                    self.current_green_direction = snapshot.get("emergency_direction")
                    active_lane = snapshot.get("emergency_direction", "-")
                elif phase == "GREEN":
                    self.current_green_direction = snapshot.get("winning_lane")
                    active_lane = snapshot.get("winning_lane", "-")
                print(
                    f"  [{datetime.now().strftime('%H:%M:%S')}] "
                    f"Signal: {phase:6s} | Lane: {str(active_lane).upper():5s} | {duration}s | {reason:<20s} {emerg}"
                )
        except Exception as e:
            print(f"  ⚠️  Decision error: {e}")

    async def print_pcu(self, client: httpx.AsyncClient):
        """Print live PCU per lane."""
        try:
            resp = await client.get(
                f"{self.api_url}/api/detections/{self.junction_id}/live-pcu"
            )
            if resp.status_code == 200:
                rows = resp.json()
                parts = [f"{r['lane_direction'][:1].upper()}:{r['lane_pcu']:.1f}" for r in rows]
                print(f"  {'':20s} PCU: {' | '.join(parts)}")
        except Exception:
            pass

    async def trigger_emergency(self, client: httpx.AsyncClient):
        """Inject a simulated ambulance event."""
        print(f"\n  🚨  SIMULATING EMERGENCY VEHICLE (ambulance, north lane)")
        try:
            self.active_emergency_direction = "north"
            self.current_green_direction = "north"
            resp = await client.post(
                f"{self.api_url}/api/emergency/{self.junction_id}",
                json={
                    "camera_id":          self.cameras["north"],
                    "vehicle_type":       "ambulance",
                    "direction":          "north",
                    "preempt_duration_s": 60,
                }
            )
            event_id = resp.json()["id"]
            print(f"  🚨  Emergency event created: {event_id}")
            await asyncio.sleep(65)   # let it play out
            await client.post(
                f"{self.api_url}/api/emergency/{self.junction_id}/{event_id}/clear"
            )
            self.active_emergency_direction = None
            print(f"  ✅  Emergency cleared — resuming normal operation\n")
        except Exception as e:
            self.active_emergency_direction = None
            print(f"  ⚠️  Emergency simulation error: {e}")

    async def trigger_accident(self, client: httpx.AsyncClient):
        """Inject a simulated accident on the north camera."""
        print(f"\n  💥  SIMULATING ACCIDENT (north lane, critical)")
        try:
            self.accident_active_directions.add("north")
            resp = await client.post(
                f"{self.api_url}/api/incidents/{self.junction_id}",
                json={
                    "camera_id":    self.cameras["north"],
                    "incident_type": "accident",
                    "severity":     "critical",
                    "description":  "Simulated collision — north approach",
                }
            )
            inc_id = resp.json()["id"]
            print(f"  💥  Incident created: {inc_id} (signal should force RED)")
            await asyncio.sleep(30)
            await client.post(
                f"{self.api_url}/api/incidents/{self.junction_id}/{inc_id}/resolve",
                json={"operator_id": "sim-operator", "notes": "Road cleared"}
            )
            self.accident_active_directions.discard("north")
            print(f"  ✅  Accident resolved — resuming normal operation\n")
        except Exception as e:
            self.accident_active_directions.discard("north")
            print(f"  ⚠️  Accident simulation error: {e}")

    async def run(self):
        async with httpx.AsyncClient(timeout=10.0) as client:
            # Verify API is up
            try:
                resp = await client.get(f"{self.api_url}/health")
                resp.raise_for_status()
                health = resp.json()
                print(f"\n  API status: {health.get('status')} | DB: {health.get('db_ok')} | ML: {health.get('ml_ready')}")
            except Exception as e:
                print(f"\n❌  Cannot reach API at {self.api_url}: {e}")
                print("   Is the server running? Run: uvicorn main:app --reload")
                return

            await self.setup(client)

            # Schedule special events
            if self.with_emergency:
                asyncio.create_task(self._delayed(30, self.trigger_emergency(client)))
            if self.with_accident:
                asyncio.create_task(self._delayed(20, self.trigger_accident(client)))

            print(f"  {'Time':10s} {'Action':30s}")
            print(f"  {'─'*50}")

            while True:
                self.tick += 1
                await self.send_counts(client)

                if self.tick % 3 == 0:   # every 30s (3 × 10s ticks)
                    await self.print_decision(client)
                    await self.print_pcu(client)

                await asyncio.sleep(10)

    @staticmethod
    async def _delayed(seconds: float, coro):
        await asyncio.sleep(seconds)
        await coro


def main():
    parser = argparse.ArgumentParser(description="Traffic camera simulator")
    parser.add_argument("--api-url",       default="http://localhost:8000")
    parser.add_argument("--with-emergency", action="store_true")
    parser.add_argument("--with-accident",  action="store_true")
    args = parser.parse_args()

    sim = TrafficSimulator(
        api_url       = args.api_url,
        with_emergency = args.with_emergency,
        with_accident  = args.with_accident,
    )

    try:
        asyncio.run(sim.run())
    except KeyboardInterrupt:
        print("\n\n  Simulation stopped.")


if __name__ == "__main__":
    main()
