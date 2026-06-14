"""
Fizik & Durak FSM Motoru - Birim Testleri
============================================

Simulasyon (fizik) motorundaki kapali-form formullerin raporda tanimlanan
kurallarla birebir eslestigini dogrular:

  1. IDM Dinamikleri        (physics.compute_idm) - min_gap=2.0m, time_headway=1.5s
  2. Durak FSM Gecisleri     (station_fsm.update_station_fsm)
  3. Dwell Suresi Dagilimi   (station_arrival_scheduler.sample_dwell / estimate_dwell)
"""

import math

import numpy as np
import pytest

from rl_env.physics import compute_idm
from rl_env.route_data import LinearStop
from rl_env.station_fsm import (
    compute_rear_free_slots,
    is_inside_platform_zone,
    update_station_fsm,
)
from rl_env.controller.station_arrival_scheduler import estimate_dwell, sample_dwell


# ======================================================================
# 1. IDM Dinamikleri
#    a_IDM = a_max * [1 - (v/v0)^delta - (s*/s)^2]
#    s* = s0 + v*T + (v*dv)/(2*sqrt(a*b)),  s0=idm_min_gap=2.0, T=idm_time_headway=1.5
# ======================================================================

class TestIDMDynamics:
    def test_idm_min_gap_constant_is_2_meters(self, config):
        """Rapor: minimum gap (s0) = idm_min_gap = 2.0 m."""
        assert config.idm_min_gap == 2.0

    def test_idm_time_headway_constant_is_1_5_seconds(self, config):
        """Rapor: zaman bosluğu (T) = idm_time_headway = 1.5 s."""
        assert config.idm_time_headway == 1.5

    def test_idm_equilibrium_at_minimum_gap_and_zero_speed(self, config):
        """v=0, s=s0 (denge mesafesi) -> s*=s0 -> ivme=0 (denge durumu)."""
        accel = compute_idm(v=0.0, v0=10.0, s=config.idm_min_gap, delta_v=0.0, config=config)
        assert accel == pytest.approx(0.0, abs=1e-9)

    def test_idm_matches_closed_form_formula(self, config):
        """a_IDM = a_max*[1-(v/v0)^delta-(s*/s)^2], s*=s0+v*T+v*dv/(2*sqrt(a*b))."""
        v, v0, s, delta_v = 10.0, 15.0, 30.0, 2.0
        a, b = config.max_acceleration, config.comfort_braking
        s0, T, delta = config.idm_min_gap, config.idm_time_headway, config.idm_delta

        s_star = s0 + max(0.0, v * T + (v * delta_v) / (2.0 * math.sqrt(a * b)))
        expected = a * (1.0 - (v / v0) ** delta - (s_star / s) ** 2)

        assert compute_idm(v, v0, s, delta_v, config) == pytest.approx(expected)

    def test_idm_clamped_to_emergency_braking_when_gap_critical(self, config):
        """Cok kucuk gap (carpisma riski) -> ivme emergency_braking (-6.0 m/s^2) ile sinirlanir."""
        accel = compute_idm(v=20.0, v0=25.0, s=0.5, delta_v=10.0, config=config)
        assert accel == pytest.approx(-config.emergency_braking)
        assert accel == -6.0

    def test_idm_clamped_to_max_acceleration_on_open_road(self, config):
        """Acik yolda (cok genis gap, v << v0) ivme max_acceleration (2.5 m/s^2) tavanini gecmez."""
        accel = compute_idm(v=0.0, v0=25.0, s=1000.0, delta_v=0.0, config=config)
        assert accel <= config.max_acceleration
        assert accel == pytest.approx(config.max_acceleration, abs=1e-3)


# ======================================================================
# 2. Durak FSM Gecisleri
#    cruising -> approaching -> queued/docking -> stopped -> doorsClosed
#               -> blocked/departing -> cruising
# ======================================================================

class TestStationFSMTransitions:
    @pytest.fixture
    def stop(self, make_stop):
        return make_stop(meter_position=1000.0, slot_count=1, platform_length_meters=21.0)

    def test_cruising_to_approaching_within_approach_distance(self, config, rng, stop, make_vehicle):
        """cruising -> approaching: 0 < dist_to_stop < approach_distance (150m)."""
        veh = make_vehicle(id=1, position_meters=900.0, speed=10.0, phase="cruising")

        update_station_fsm(veh, 0.1, [stop], config, is_rush_hour=False, all_vehicles=[veh], rng=rng)

        assert veh.phase == "approaching"

    def test_approaching_to_queued_when_platform_full(self, config, rng, stop, make_vehicle):
        """approaching -> queued: peron alani icinde, hiz~0 ama compute_rear_free_slots<=0 (slot dolu)."""
        occupant = make_vehicle(id=1, position_meters=1000.0, speed=0.0, phase="stopped",
                                 dwell_remaining=10.0, last_dwell_time=10.0)
        appr = make_vehicle(id=2, position_meters=998.0, speed=0.3, phase="approaching")

        assert is_inside_platform_zone(appr.position_meters, 20.0, stop) is True
        assert compute_rear_free_slots(stop, [occupant, appr]) == 0

        update_station_fsm(appr, 0.1, [stop], config, is_rush_hour=False,
                            all_vehicles=[occupant, appr], rng=rng)

        assert appr.phase == "queued"
        assert appr.is_queuing is True
        assert appr.speed == 0.0

    def test_queued_to_docking_when_leader_departs_and_slot_frees(self, config, rng, stop, make_vehicle):
        """queued -> docking: en ondeki arac 'departing' olunca peron tekrar erisilebilir hale gelir."""
        leader = make_vehicle(id=1, position_meters=1000.0, speed=0.0, phase="departing")
        q = make_vehicle(id=2, position_meters=990.0, speed=0.0, phase="queued")

        update_station_fsm(q, 0.1, [stop], config, is_rush_hour=False,
                            all_vehicles=[leader, q], rng=rng)

        assert q.phase == "docking"
        assert q.is_queuing is False
        assert q.queue_wait_time == 0.0

    def test_docking_to_stopped_reaches_slot_and_starts_dwell(self, config, rng, stop, make_vehicle):
        """docking -> stopped: hedef slota ulasinca (dist<=0.05) durur ve dwell baslar."""
        d = make_vehicle(id=3, position_meters=990.0, speed=0.0, phase="docking",
                          slot_meter_position=1000.0)

        for tick in range(1, 100):
            update_station_fsm(d, 0.1, [stop], config, is_rush_hour=False,
                                all_vehicles=[d], use_fixed_dwell=True,
                                fixed_dwell_seconds=15.0, rng=rng)
            if d.phase != "docking":
                break

        assert d.phase == "stopped"
        assert d.position_meters == pytest.approx(d.slot_meter_position)
        assert d.dwell_remaining == pytest.approx(15.0)
        assert d.last_dwell_time == pytest.approx(15.0)

    def test_stopped_to_doors_closed_on_dwell_expiry(self, config, rng, stop, make_vehicle):
        """stopped -> doorsClosed: dwell_remaining<=0 olunca kapilar kapanir (dwell_remaining=1.0)."""
        s = make_vehicle(id=4, position_meters=1000.0, speed=0.0, phase="stopped",
                          slot_meter_position=1000.0, dwell_remaining=0.05, last_dwell_time=15.0)

        update_station_fsm(s, 0.1, [stop], config, is_rush_hour=False, all_vehicles=[s], rng=rng)

        assert s.phase == "doorsClosed"
        assert s.dwell_remaining == pytest.approx(1.0)
        assert s.speed == 0.0

    def test_doors_closed_to_blocked_when_gap_below_safe_gap(self, config, rng, stop, make_vehicle):
        """doorsClosed -> blocked: ayni durakta onde duragan (stopped) bir arac varsa (gap<SAFE_GAP)."""
        a = make_vehicle(id=5, position_meters=979.0, speed=0.0, phase="doorsClosed",
                          slot_meter_position=979.0, dwell_remaining=0.05)
        b = make_vehicle(id=6, position_meters=1000.0, speed=0.0, phase="stopped",
                          slot_meter_position=1000.0, dwell_remaining=10.0)

        update_station_fsm(a, 0.1, [stop], config, is_rush_hour=False, all_vehicles=[a, b], rng=rng)

        assert a.phase == "blocked"

    def test_doors_closed_to_departing_when_no_obstruction(self, config, rng, stop, make_vehicle):
        """doorsClosed -> departing: onde engel yoksa kapilar kapanir kapanmaz kalkis baslar."""
        c = make_vehicle(id=7, position_meters=1000.0, speed=0.0, phase="doorsClosed",
                          slot_meter_position=1000.0, dwell_remaining=0.05)

        update_station_fsm(c, 0.1, [stop], config, is_rush_hour=False, all_vehicles=[c], rng=rng)

        assert c.phase == "departing"
        assert c.next_stop_index == 1

    def test_blocked_to_departing_once_gap_clears(self, config, rng, stop, make_vehicle):
        """blocked -> departing: onu engelleyen arac ortadan kalkinca (gap>=SAFE_GAP) kalkis baslar."""
        e = make_vehicle(id=8, position_meters=1000.0, speed=0.0, phase="blocked",
                          slot_meter_position=1000.0, queue_wait_time=0.0)

        update_station_fsm(e, 0.1, [stop], config, is_rush_hour=False, all_vehicles=[e], rng=rng)

        assert e.phase == "departing"
        assert e.next_stop_index == 1
        assert e.queue_wait_time == 0.0

    def test_departing_to_cruising_above_speed_threshold(self, config, rng, stop, make_vehicle):
        """departing -> cruising: hiz > 3.0 m/s'ye ulasinca kalkis ivmesi (max_acceleration) ile seyire gecer."""
        f = make_vehicle(id=9, position_meters=1000.0, speed=3.5, phase="departing")

        update_station_fsm(f, 0.1, [stop], config, is_rush_hour=False, all_vehicles=[f], rng=rng)

        assert f.phase == "cruising"
        assert f.acceleration == pytest.approx(config.max_acceleration)


# ======================================================================
# 3. Dwell Suresi Dagilimi
#    sample_dwell = min(MAX, MIN - theta*ln(1-u)),  [15,30]s, saga carpik, ort ~18-19s
# ======================================================================

class TestDwellTimeDistribution:
    def test_sample_dwell_bounded_in_15_30_and_right_skewed(self):
        """sample_dwell, [min_dwell_time, max_dwell_time]=[15,30] araliginda ve saga carpik (yogunluk 15-20'de)."""
        rng = np.random.default_rng(123)
        n = 20000
        samples = np.array([sample_dwell(rng, is_rush_hour=False) for _ in range(n)])

        assert samples.min() >= 15.0
        assert samples.max() <= 30.0

        mean = samples.mean()
        assert 17.5 <= mean <= 20.0  # ort ~18-19s

        frac_low = np.mean((samples >= 15.0) & (samples <= 20.0))
        assert frac_low > 0.6  # kutlenin cogu 15-20s bandinda (saga carpiklik)

    def test_estimate_dwell_matches_sample_dwell_analytic_mean(self):
        """estimate_dwell = MIN + theta*(1-exp(-(MAX-MIN)/theta)) -> sample_dwell dagiliminin beklenen degeri."""
        stop = LinearStop(index=0, name="S", meter_position=0.0)
        rng = np.random.default_rng(7)
        n = 30000
        samples = np.array([sample_dwell(rng, is_rush_hour=False) for _ in range(n)])

        assert estimate_dwell(stop, is_rush_hour=False) == pytest.approx(samples.mean(), rel=0.02)

    def test_rush_hour_increases_expected_dwell(self):
        """Yogun saatte theta buyur -> beklenen dwell (estimate_dwell) artar."""
        stop = LinearStop(index=0, name="S", meter_position=0.0)

        normal = estimate_dwell(stop, is_rush_hour=False)
        rush = estimate_dwell(stop, is_rush_hour=True)

        assert rush > normal
