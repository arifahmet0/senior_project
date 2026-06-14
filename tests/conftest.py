"""Test suite icin paylasilan fixture'lar (config, vehicle/stop factory'leri, sys.path)."""

import os
import sys

import numpy as np
import pytest

# `rl_env` ve `sim_server` paketlerinin proje kokunden import edilebilmesi icin.
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from rl_env.config import SimConfig, SimVehicle  # noqa: E402
from rl_env.route_data import LinearStop  # noqa: E402


@pytest.fixture
def config() -> SimConfig:
    """Varsayilan SimConfig - rapordaki fiziksel sabitlerin tek kaynagi."""
    return SimConfig()


@pytest.fixture
def make_vehicle():
    """SimVehicle ornekleri icin factory; varsayilan olarak 'cruising' bir arac uretir."""
    def _make(**overrides) -> SimVehicle:
        defaults = dict(
            id=1,
            position_meters=0.0,
            speed=10.0,
            phase="cruising",
            next_stop_index=0,
        )
        defaults.update(overrides)
        return SimVehicle(**defaults)
    return _make


@pytest.fixture
def make_stop():
    """LinearStop ornekleri icin factory; varsayilan olarak 1 slotlu, 21m peronlu bir durak."""
    def _make(**overrides) -> LinearStop:
        defaults = dict(
            index=0,
            name="Test Duragi",
            meter_position=1000.0,
            slot_count=1,
            platform_length_meters=21.0,
        )
        defaults.update(overrides)
        return LinearStop(**defaults)
    return _make


@pytest.fixture
def rng():
    """Dwell/FSM ornekleme testleri icin deterministik RNG."""
    return np.random.default_rng(42)
