"""
Analitik Kontrol Motoru - Birim Testleri
==========================================

SmartStop / dock-projection / station_arrival_scheduler katmanindaki kapali-form
formullerin raporda tanimlanan kurallarla birebir eslestigini dogrular:

  1. Kinematik ETA            (station_arrival_scheduler.compute_eta)
  2. Gecikme Butcesi            (smart_stop.TOTAL_DELAY_BUDGET / effective_distance)
  3. Dock Projeksiyonu          (dock_projection.project_dock)
  4. Karar Algoritmasi (Kost-Fayda) (smart_stop.SmartStop._compute_recommendation)
  5. Hiz Carpani Sinirlamasi    (smart_stop.SmartStop._compute_speed_factor)
"""

import math

import pytest

import rl_env.controller.smart_stop as smart_stop_module
from rl_env.controller.dock_projection import DockResult, project_dock
from rl_env.controller.smart_stop import (
    CASCADE_FACTOR,
    DOWNSTREAM_PRESSURE_WEIGHT,
    MIN_EFFECTIVE_DISTANCE,
    MIN_QUEUE_TO_INTERVENE,
    MIN_SPEED_FACTOR,
    SmartStop,
    TOTAL_DELAY_BUDGET,
)
from rl_env.controller.station_arrival_scheduler import MIN_CRUISE_SPEED, compute_eta
from rl_env.controller.stop_interface import StopInterface

COMFORT_BRAKING = 3.5
APPROACH_DISTANCE = 150.0
MAX_SPEED = 25.0  # 90 km/h
SLOT_PITCH = 20.5  # VEHICLE_LENGTH (20.0m) + VEHICLE_GAP_METERS (0.5m)


# ======================================================================
# 1. Kinematik ETA: v_entry = min(v, sqrt(2 * a_c * d_app))
# ======================================================================

class TestKinematicETA:
    def test_long_distance_uses_two_phase_cruise_and_brake_model(self):
        """Mesafe > approach_distance: ETA = seyir suresi + sabit frenleme egrisi suresi."""
        distance, speed = 300.0, 20.0
        cruise_dist = distance - APPROACH_DISTANCE
        t_cruise = cruise_dist / speed
        v_entry = min(speed, math.sqrt(2.0 * COMFORT_BRAKING * APPROACH_DISTANCE))
        t_brake = APPROACH_DISTANCE / max(v_entry / 2.0, 0.5)

        eta = compute_eta(distance, speed, APPROACH_DISTANCE, COMFORT_BRAKING)

        assert eta == pytest.approx(t_cruise + t_brake)
        assert eta == pytest.approx(22.5)

    def test_within_braking_distance_uses_kinematic_v_entry(self):
        """Mesafe <= approach_distance: v_entry = min(v, sqrt(2*a_c*d)); ETA = d / (v_entry/2)."""
        distance, speed = 80.0, 20.0
        v_entry = min(speed, math.sqrt(2.0 * COMFORT_BRAKING * distance))
        avg_speed = max(v_entry / 2.0, 0.5)
        expected = distance / avg_speed

        eta = compute_eta(distance, speed, APPROACH_DISTANCE, COMFORT_BRAKING)

        assert v_entry == speed  # kisa mesafede hiz, frenleme egrisinden dusuk
        assert eta == pytest.approx(expected)
        assert eta == pytest.approx(8.0)

    def test_within_braking_distance_v_entry_capped_by_kinematic_curve(self):
        """Cok kisa mesafede v_entry = sqrt(2*a_c*d) < v (frenleme egrisi hizi sinirlar)."""
        distance, speed = 10.0, 20.0
        v_entry = min(speed, math.sqrt(2.0 * COMFORT_BRAKING * distance))
        avg_speed = max(v_entry / 2.0, 0.5)
        expected = distance / avg_speed

        eta = compute_eta(distance, speed, APPROACH_DISTANCE, COMFORT_BRAKING)

        assert v_entry < speed
        assert eta == pytest.approx(expected)
        assert eta == pytest.approx(2.390457218668787)

    def test_zero_or_negative_distance_gives_zero_eta(self):
        """Durak gecilmis veya tam ustunde: ETA = 0."""
        assert compute_eta(0.0, 20.0) == 0.0
        assert compute_eta(-5.0, 20.0) == 0.0

    def test_near_stationary_vehicle_uses_min_cruise_speed(self):
        """Hiz ~0 (< 0.5 m/s): ETA = mesafe / MIN_CRUISE_SPEED (3.0 m/s)."""
        distance = 15.0
        eta = compute_eta(distance, 0.2)
        assert eta == pytest.approx(distance / MIN_CRUISE_SPEED)
        assert eta == pytest.approx(5.0)


# ======================================================================
# 2. Gecikme Butcesi: d_eff = d - v * tau_budget (tau_budget = 7.5 s)
#    d_eff < MIN_EFFECTIVE_DISTANCE (30 m) -> mudahale iptal ("too_close")
# ======================================================================

class TestDelayBudget:
    def test_total_delay_budget_is_7_5_seconds(self):
        """Rapordaki tau_budget sabiti."""
        assert TOTAL_DELAY_BUDGET == 7.5

    def test_intervention_cancelled_when_effective_distance_below_threshold(
        self, make_stop, make_vehicle
    ):
        """d_eff = d - v*tau_budget < 30m -> oneri iptal edilir (reason='too_close')."""
        stop = make_stop(meter_position=1000.0, slot_count=1)
        sso = SmartStop(stop=stop, zone_start=0.0, interface=StopInterface())

        bus = make_vehicle(id=11, position_meters=975.0, speed=10.0)
        distance = stop.meter_position - bus.position_meters
        effective_distance = distance - bus.speed * TOTAL_DELAY_BUDGET
        assert effective_distance < MIN_EFFECTIVE_DISTANCE

        rec = sso._compute_recommendation(
            bus, slot_timeline=[(0, 9.0, 1)], following_buses=[],
            downstream_pressure=0.0, is_rush_hour=False,
        )

        assert rec.reason == "too_close"
        assert rec.source == "none"
        assert rec.speed_factor == 1.0

    def test_intervention_proceeds_when_effective_distance_above_threshold(
        self, make_stop, make_vehicle
    ):
        """d_eff >= 30m -> degerlendirme devam eder (too_close ile sonuclanmaz)."""
        stop = make_stop(meter_position=1000.0, slot_count=1)
        sso = SmartStop(stop=stop, zone_start=0.0, interface=StopInterface())

        bus = make_vehicle(id=10, position_meters=500.0, speed=10.0)
        distance = stop.meter_position - bus.position_meters
        effective_distance = distance - bus.speed * TOTAL_DELAY_BUDGET
        assert effective_distance >= MIN_EFFECTIVE_DISTANCE

        rec = sso._compute_recommendation(
            bus, slot_timeline=[(0, 9.0, 1)], following_buses=[],
            downstream_pressure=0.0, is_rush_hour=False,
        )

        assert rec.reason != "too_close"


# ======================================================================
# 3. Dock Projeksiyonu: slot pitch = 20.5m (20.0m arac + 0.5m bosluk)
#    flowed_through <=> queue_time < 0.5s
# ======================================================================

class TestDockProjection:
    SLOT_PITCH = SLOT_PITCH
    OVERHEAD = 4.0  # DEPARTURE_OVERHEAD: doorsClosed + departing
    SPEED = 8.5
    CAPACITY = 2
    STOP_FRONT = 0.0
    # Yaklasan otobus, dolu peronun "bekleme ucu"na ~10s mesafede konumlandirilir
    BUS_POS = -CAPACITY * SLOT_PITCH - SPEED * 10.0

    def test_slot_pitch_equals_vehicle_length_plus_gap(self):
        """slot_spacing = VEHICLE_LENGTH (20.0m) + VEHICLE_GAP_METERS (0.5m) = 20.5m."""
        assert self.SLOT_PITCH == pytest.approx(20.5)

    def test_fast_drain_flows_through_without_waiting(self):
        """On taraftaki arac otobus varmadan kalkar -> kuyruk_suresi < 0.5s, akip gecer."""
        releases = [5.0 + self.OVERHEAD, 20.0 + self.OVERHEAD]
        result = project_dock(
            self.BUS_POS, self.SPEED, releases,
            stop_front=self.STOP_FRONT, capacity=self.CAPACITY, slot_spacing=self.SLOT_PITCH,
        )

        assert result.flowed_through is True
        assert result.queue_time < 0.5
        assert result.queue_time == pytest.approx(0.08823529411761832)

    def test_slow_drain_waits_at_queue_tail(self):
        """On taraftaki arac yeterince hizli kalkmaz -> kuyruk_suresi >= 0.5s, bekler."""
        releases = [15.0 + self.OVERHEAD, 20.0 + self.OVERHEAD]
        result = project_dock(
            self.BUS_POS, self.SPEED, releases,
            stop_front=self.STOP_FRONT, capacity=self.CAPACITY, slot_spacing=self.SLOT_PITCH,
        )

        assert result.flowed_through is False
        assert result.queue_time >= 0.5
        assert result.queue_time == pytest.approx(9.088235294117682)

    def test_intersection_time_consistency(self):
        """dock_time, otobus-yorungesi ile geri-cekilen kuyruk-ucu cephelerinin kesisim anidir:
        free_flow_time + queue_time == dock_time, ve free_flow_time = (dock_pos-bus_pos)/v."""
        releases = [15.0 + self.OVERHEAD, 20.0 + self.OVERHEAD]
        result = project_dock(
            self.BUS_POS, self.SPEED, releases,
            stop_front=self.STOP_FRONT, capacity=self.CAPACITY, slot_spacing=self.SLOT_PITCH,
        )

        assert result.free_flow_time == pytest.approx((result.dock_pos - self.BUS_POS) / self.SPEED)
        assert result.dock_time == pytest.approx(result.free_flow_time + result.queue_time)
        # kenetlenme pozisyonu, slot-pitch'in tam kati olan bir slot sinirinda olmalidir
        assert result.dock_pos / self.SLOT_PITCH == pytest.approx(round(result.dock_pos / self.SLOT_PITCH))

    def test_empty_platform_docks_immediately_at_front(self):
        """Peron tamamen bosken (releases=[]) otobus hic beklemeden on slota kenetlenir."""
        result = project_dock(
            -10.0, 10.0, [], stop_front=0.0, capacity=1, slot_spacing=self.SLOT_PITCH,
        )

        assert result.flowed_through is True
        assert result.queue_time == pytest.approx(0.0)
        assert result.dock_pos == pytest.approx(0.0)
        assert result.dock_time == pytest.approx(result.free_flow_time)


# ======================================================================
# 4. Karar Algoritmasi (Kost-Fayda):
#    cascade_cost = queue_time * N_follow * CASCADE_FACTOR(0.7)
#    downstream_cost = downstream_pressure * DOWNSTREAM_PRESSURE_WEIGHT(8.0)
#    net_benefit = cascade_cost + downstream_cost - queue_time
#    net_benefit > 0 -> hiz dusurme onerisi (source='smart_stop')
# ======================================================================

class TestDecisionAlgorithm:
    @pytest.fixture
    def sso(self, make_stop):
        stop = make_stop(meter_position=1000.0, slot_count=1, platform_length_meters=21.0)
        return SmartStop(stop=stop, zone_start=0.0, interface=StopInterface())

    @pytest.fixture
    def bus(self, make_vehicle):
        # distance=500, effective_distance=500-10*7.5=425 (>= MIN_EFFECTIVE_DISTANCE)
        return make_vehicle(id=10, position_meters=500.0, speed=10.0)

    @staticmethod
    def _fake_dock(queue_time, flowed_through, free_flow_time=20.0, dock_time=30.0, dock_pos=995.0):
        def _dock(*args, **kwargs):
            return DockResult(
                dock_time=dock_time, dock_pos=dock_pos,
                queue_time=queue_time, flowed_through=flowed_through,
                free_flow_time=free_flow_time,
            )
        return _dock

    def test_flowed_through_skips_intervention(self, sso, bus, monkeypatch):
        """flowed_through=True (histerezis) -> mudahale yok, reason='on_time'."""
        monkeypatch.setattr(smart_stop_module, "project_dock", self._fake_dock(0.2, True))

        rec = sso._compute_recommendation(
            bus, slot_timeline=[(0, 9.0, 1)], following_buses=[],
            downstream_pressure=0.0, is_rush_hour=False,
        )

        assert rec.reason == "on_time"
        assert rec.source == "none"
        assert rec.speed_factor == 1.0
        assert rec.net_benefit == 0.0

    def test_cascade_cost_dominates_triggers_speed_reduction(self, sso, bus, make_vehicle, monkeypatch):
        """cascade_cost >= downstream_cost ve net_benefit>0 -> reason='cascade', hiz dusur."""
        monkeypatch.setattr(smart_stop_module, "project_dock", self._fake_dock(5.0, False))

        # 2 takip eden arac, ikisi de slot_free_time(9.0)+CASCADE_WINDOW(30) icinde varir
        followers = [make_vehicle(id=20, position_meters=950.0, speed=10.0) for _ in range(2)]

        rec = sso._compute_recommendation(
            bus, slot_timeline=[(0, 9.0, 1)], following_buses=followers,
            downstream_pressure=0.0, is_rush_hour=False,
        )

        queue_time = 5.0
        cascade_cost = queue_time * len(followers) * CASCADE_FACTOR
        downstream_cost = 0.0 * DOWNSTREAM_PRESSURE_WEIGHT
        expected_net_benefit = cascade_cost + downstream_cost - queue_time

        assert cascade_cost >= downstream_cost
        assert expected_net_benefit > 0
        assert rec.reason == "cascade"
        assert rec.source == "smart_stop"
        assert rec.net_benefit == pytest.approx(expected_net_benefit)
        assert MIN_SPEED_FACTOR <= rec.speed_factor <= 1.0

    def test_downstream_pressure_dominates_triggers_speed_reduction(self, sso, bus, monkeypatch):
        """downstream_cost > cascade_cost ve net_benefit>0 -> reason='downstream'."""
        monkeypatch.setattr(smart_stop_module, "project_dock", self._fake_dock(5.0, False))

        rec = sso._compute_recommendation(
            bus, slot_timeline=[(0, 9.0, 1)], following_buses=[],
            downstream_pressure=1.0, is_rush_hour=False,
        )

        queue_time = 5.0
        cascade_cost = queue_time * 0 * CASCADE_FACTOR
        downstream_cost = 1.0 * DOWNSTREAM_PRESSURE_WEIGHT
        expected_net_benefit = cascade_cost + downstream_cost - queue_time

        assert downstream_cost > cascade_cost
        assert expected_net_benefit > 0
        assert rec.reason == "downstream"
        assert rec.source == "smart_stop"
        assert rec.net_benefit == pytest.approx(expected_net_benefit)

    def test_overflow_triggers_when_net_benefit_negative_but_queue_above_threshold(self, sso, bus, monkeypatch):
        """net_benefit<=0 ama queue_time >= MIN_QUEUE_TO_INTERVENE(2.0) -> reason='overflow'."""
        queue_time = 3.0
        monkeypatch.setattr(smart_stop_module, "project_dock", self._fake_dock(queue_time, False))

        rec = sso._compute_recommendation(
            bus, slot_timeline=[(0, 9.0, 1)], following_buses=[],
            downstream_pressure=0.0, is_rush_hour=False,
        )

        net_benefit = 0.0 + 0.0 - queue_time
        assert net_benefit <= 0
        assert queue_time >= MIN_QUEUE_TO_INTERVENE
        assert rec.reason == "overflow"
        assert rec.source == "smart_stop"
        assert rec.net_benefit == pytest.approx(queue_time - MIN_QUEUE_TO_INTERVENE)

    def test_net_benefit_non_positive_and_queue_small_skips_intervention(self, sso, bus, monkeypatch):
        """net_benefit<=0 ve queue_time < MIN_QUEUE_TO_INTERVENE -> reason='queue_cheaper', mudahale yok."""
        queue_time = 1.0
        monkeypatch.setattr(smart_stop_module, "project_dock", self._fake_dock(queue_time, False))

        rec = sso._compute_recommendation(
            bus, slot_timeline=[(0, 9.0, 1)], following_buses=[],
            downstream_pressure=0.0, is_rush_hour=False,
        )

        assert queue_time < MIN_QUEUE_TO_INTERVENE
        assert rec.reason == "queue_cheaper"
        assert rec.source == "none"
        assert rec.speed_factor == 1.0


# ======================================================================
# 5. Hiz Carpani: speed_factor in [MIN_SPEED_FACTOR(0.3), 1.0],
#    max_speed = 25 m/s (90 km/h)
# ======================================================================

class TestSpeedMultiplier:
    @pytest.fixture
    def sso(self, make_stop):
        stop = make_stop(meter_position=1000.0, slot_count=1, platform_length_meters=21.0)
        return SmartStop(stop=stop, zone_start=0.0, interface=StopInterface(), max_speed=MAX_SPEED)

    def test_max_speed_constant_is_90_kmh(self, sso):
        """Rapor: max_speed = 25 m/s (90 km/h)."""
        assert sso.max_speed == pytest.approx(25.0)
        assert sso.max_speed * 3.6 == pytest.approx(90.0)

    def test_speed_factor_clamped_to_minimum(self, sso):
        """Cok yavas gereken hiz -> speed_factor MIN_SPEED_FACTOR(0.3)'e sinirlanir."""
        factor = sso._compute_speed_factor(effective_distance=100.0, eta=0.0, ideal_arrival=200.0)
        assert factor == MIN_SPEED_FACTOR

    def test_speed_factor_clamped_to_maximum(self, sso):
        """Gereken hiz max_speed'i asarsa -> speed_factor 1.0'e sinirlanir (asla 1'i gecmez)."""
        factor = sso._compute_speed_factor(effective_distance=300.0, eta=0.0, ideal_arrival=8.5)
        assert factor == 1.0

    def test_speed_factor_within_bounds_matches_formula(self, sso):
        """Sinir disindaki durumlarda speed_factor = needed_speed / max_speed (iki fazli model)."""
        effective_distance, ideal_arrival = 200.0, 20.0

        needed_time = max(ideal_arrival - TOTAL_DELAY_BUDGET, 1.0)
        brake_dist = min(sso.approach_distance, effective_distance * 0.3)
        v_brake = math.sqrt(2.0 * sso.comfort_braking * brake_dist)
        brake_time = brake_dist / max(v_brake / 2.0, 0.5)
        cruise_time = needed_time - brake_time
        cruise_dist = effective_distance - brake_dist
        needed_speed = cruise_dist / cruise_time
        expected = max(MIN_SPEED_FACTOR, min(1.0, needed_speed / sso.max_speed))

        factor = sso._compute_speed_factor(effective_distance, eta=0.0, ideal_arrival=ideal_arrival)

        assert MIN_SPEED_FACTOR < factor < 1.0
        assert factor == pytest.approx(expected)

    def test_all_speed_factors_within_report_bounds(self, sso):
        """Genel ozellik: hesaplanan tum speed_factor degerleri [0.3, 1.0] araliginda olmalidir."""
        cases = [(50.0, 0.0, 5.0), (100.0, 0.0, 200.0), (300.0, 0.0, 8.5), (200.0, 0.0, 20.0)]
        for effective_distance, eta, ideal_arrival in cases:
            factor = sso._compute_speed_factor(effective_distance, eta, ideal_arrival)
            assert MIN_SPEED_FACTOR <= factor <= 1.0
