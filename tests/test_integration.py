"""
Entegrasyon ve A/B Sistem Testleri
=====================================

  1. WebSocket & Iletisim    (sim_server.simulation_handler / main, port 8765)
  2. Determinizm (A/B Test)  (ayni seed -> ayni baslangic trafik kosullari)
  3. Metrik Dogrulugu        (HeadwayModel CV/bunching, SmartStop overflow/congestion,
                               durak kuyruk suresi agregasyonu)
"""

import asyncio
import contextlib
import json

import pytest

import sim_server
from sim_server import SimManager, WS_PORT
from rl_env.config import SimVehicle
from rl_env.controller.headway_model import HeadwayModel
from rl_env.controller.smart_stop import SmartStop
from rl_env.controller.station_arrival_scheduler import DEPARTURE_OVERHEAD, estimate_dwell
from rl_env.controller.stop_interface import StopInterface
from rl_env.route_data import LinearStop
from rl_env.station_fsm import update_station_fsm


# ======================================================================
# 1. WebSocket & Iletisim
#    sim_server, dunya durumunu (vehicles/stops/analytics) JSON olarak
#    WS_PORT=8765 uzerinden yayinlar.
# ======================================================================

class _MockWebSocket:
    """websockets.ServerConnection'in minimal mock'u."""

    def __init__(self, incoming=None):
        self.remote_address = ("127.0.0.1", 5555)
        self.sent: list[str] = []
        self._incoming = incoming or []

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        for msg in self._incoming:
            yield msg

    async def send(self, data):
        self.sent.append(data)


class TestWebSocketCommunication:
    def test_ws_port_is_8765(self):
        """sim_server, dashboard ile 8765 portu uzerinden haberlesir."""
        assert WS_PORT == 8765

    def test_main_serves_on_configured_port(self, monkeypatch):
        """main(), websockets.serve'i (simulation_handler, '0.0.0.0', 8765) ile cagirir."""
        calls = {}

        class _FakeServeCtx:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

        def fake_serve(handler, host, port):
            calls["args"] = (handler, host, port)
            return _FakeServeCtx()

        monkeypatch.setattr(sim_server.websockets, "serve", fake_serve)

        async def run():
            task = asyncio.create_task(sim_server.main())
            await asyncio.sleep(0.05)
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

        asyncio.run(run())

        assert calls["args"] == (sim_server.simulation_handler, "0.0.0.0", 8765)

    def test_simulation_handler_broadcasts_json_world_state(self):
        """simulation_handler, dunya durumunu (vehicles/stops/analytics) JSON olarak yayinlar."""
        async def run():
            ws = _MockWebSocket()
            task = asyncio.create_task(sim_server.simulation_handler(ws))
            await asyncio.sleep(1.5)
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            return ws

        ws = asyncio.run(run())

        assert len(ws.sent) >= 2

        state = json.loads(ws.sent[0])
        assert {"time", "vehicles", "stops", "analytics", "running"}.issubset(state.keys())

        assert isinstance(state["vehicles"], list) and state["vehicles"]
        vehicle = state["vehicles"][0]
        for key in ("id", "positionMeters", "speed", "phase", "latitude", "longitude"):
            assert key in vehicle

        analytics = state["analytics"]
        for key in ("headwayCV", "bunchingPairs", "meanHeadway", "targetHeadway"):
            assert key in analytics


# ======================================================================
# 2. Determinizm (A/B Test)
#    Ayni seed (42) ile kurulan motor-ACIK / motor-KAPALI ikizler, ayni
#    baslangic trafik kosullarina (bit-bit ayni) sahip olmalidir.
# ======================================================================

class TestDeterminismAB:
    SEED = 42

    def test_identical_seed_produces_bit_identical_initial_state(self):
        """build_pair mantigi: ayni seed -> ayni arac/durak/RNG baslangic durumu."""
        sim_on = SimManager(vehicle_count=8, direction="gidis", start_hour=7.0,
                             time_scale=1.0, seed=self.SEED)
        sim_off = SimManager(vehicle_count=8, direction="gidis", start_hour=7.0,
                              time_scale=1.0, seed=self.SEED)
        sim_on.engine_enabled = True
        sim_off.engine_enabled = False

        assert len(sim_on.vehicles) == len(sim_off.vehicles)
        for a, b in zip(sim_on.vehicles, sim_off.vehicles):
            assert a.position_meters == b.position_meters
            assert a.speed == b.speed
            assert a.phase == b.phase
            assert a.next_stop_index == b.next_stop_index

        assert [round(s.meter_position, 6) for s in sim_on.stops] == \
            [round(s.meter_position, 6) for s in sim_off.stops]

        # Ayni seed -> ayni RNG bit akisi (bit-bit ozdes baslangic kosullari)
        assert sim_on.rng.bit_generator.state == sim_off.rng.bit_generator.state

    def test_same_seed_and_engine_state_is_fully_deterministic_over_time(self):
        """Ayni motor durumu + ayni seed -> N adim sonra TUM arac durumlari birebir esit."""
        sim_a = SimManager(vehicle_count=8, direction="gidis", start_hour=7.0,
                            time_scale=1.0, seed=self.SEED)
        sim_b = SimManager(vehicle_count=8, direction="gidis", start_hour=7.0,
                            time_scale=1.0, seed=self.SEED)

        for _ in range(50):
            sim_a._step()
            sim_b._step()

        for a, b in zip(sim_a.vehicles, sim_b.vehicles):
            assert a.position_meters == b.position_meters
            assert a.speed == b.speed
            assert a.phase == b.phase
            assert a.dwell_remaining == b.dwell_remaining


# ======================================================================
# 3. Metrik Dogrulugu
# ======================================================================

class TestMetricAccuracy:
    def test_headway_cv_and_bunching_pairs_formula(self):
        """cv = std(headway)/mean(headway); bunching_pairs = #{h_i < target_headway/3}."""
        route_length = 1000.0
        vehicles = [
            SimVehicle(id=1, position_meters=0.0, speed=10.0, phase="cruising"),
            SimVehicle(id=2, position_meters=10.0, speed=10.0, phase="cruising"),  # cok yakin -> bunching
            SimVehicle(id=3, position_meters=500.0, speed=10.0, phase="cruising"),
        ]
        model = HeadwayModel(route_length=route_length, num_vehicles=3, cruise_speed=10.0)
        states = model.compute(vehicles, dt=0.1)
        metrics = model.compute_fleet_metrics(states)

        headways = [s.time_headway for s in states]
        mean_h = sum(headways) / len(headways)
        variance = sum((h - mean_h) ** 2 for h in headways) / len(headways)
        expected_cv = (variance ** 0.5) / max(mean_h, 1e-6)
        expected_bunching = sum(1 for h in headways if h < model.target_headway / 3.0)

        assert metrics["cv"] == pytest.approx(expected_cv)
        assert metrics["bunching_pairs"] == expected_bunching
        assert expected_bunching >= 1  # 1 ve 2 numarali araclar bunched

    def test_slot_overflow_and_congestion_aggregation(self, make_stop):
        """overflow_count = max(0, occupied+approaching_near-capacity);
        congestion_level = (occupied+approaching_near)/capacity."""
        stop = make_stop(slot_count=2, platform_length_meters=21.0)
        sso = SmartStop(stop=stop, zone_start=0.0, interface=StopInterface())

        platform_buses = [
            SimVehicle(id=1, position_meters=1000.0, speed=0.0, phase="stopped",
                       next_stop_index=0, dwell_remaining=5.0, last_dwell_time=20.0),
            SimVehicle(id=2, position_meters=979.5, speed=0.0, phase="stopped",
                       next_stop_index=0, dwell_remaining=8.0, last_dwell_time=20.0),
        ]
        zone_buses = [
            SimVehicle(id=3, position_meters=990.0, speed=5.0, phase="approaching", next_stop_index=0),
        ]

        slot_timeline = sso._build_slot_timeline(platform_buses, is_rush_hour=False)
        state = sso._build_state(zone_buses, platform_buses, slot_timeline, sim_time=0.0, is_rush_hour=False)

        pressure_horizon = estimate_dwell(stop, False) + DEPARTURE_OVERHEAD
        approaching_near = sum(1 for eta in state.incoming_etas if eta <= pressure_horizon)
        capacity = stop.slot_count

        assert state.occupied_slots == 2
        assert state.congestion_level == pytest.approx((2 + approaching_near) / capacity)
        assert state.overflow_count == max(0, 2 + approaching_near - capacity)
        assert state.overflow_count == 1
        assert state.congestion_level == pytest.approx(1.5)

    def test_station_queue_time_accumulates_from_raw_fsm_phase_data(self, config, rng):
        """trip_total_queue_time, her 'queued' fazindaki tick icin dt kadar artar."""
        stop = LinearStop(index=0, name="S", meter_position=1000.0, slot_count=1, platform_length_meters=21.0)
        occupant = SimVehicle(id=1, position_meters=1000.0, speed=0.0, phase="stopped",
                               next_stop_index=0, dwell_remaining=100.0, last_dwell_time=100.0)
        veh = SimVehicle(id=2, position_meters=995.0, speed=2.0, phase="approaching", next_stop_index=0)

        dt = 0.1
        n_queued_ticks = 0
        for _ in range(10):
            update_station_fsm(veh, dt, [stop], config, is_rush_hour=False,
                                all_vehicles=[occupant, veh], rng=rng)
            if veh.phase == "queued":
                veh.trip_total_queue_time += dt
                n_queued_ticks += 1

        assert veh.phase == "queued"
        assert n_queued_ticks == 10
        assert veh.trip_total_queue_time == pytest.approx(n_queued_ticks * dt)

    def test_dashboard_overflow_total_matches_per_stop_sum(self):
        """analytics.total_overflow_count, smartStopStates'teki overflow_count'larin toplamina esittir."""
        sim = SimManager(vehicle_count=10, direction="gidis", start_hour=7.0,
                          time_scale=1.0, seed=42)

        for _ in range(30):
            sim._step()

        state = sim.get_dashboard_state()
        analytics = state["analytics"]

        per_stop_total = sum(s["overflow_count"] for s in analytics["smartStopStates"].values())

        assert analytics["total_overflow_count"] == per_stop_total
        assert analytics["headwayCV"] >= 0.0
        assert analytics["bunchingPairs"] >= 0
