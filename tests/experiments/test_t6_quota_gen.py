"""
T6: Kiem thu ham sinh dinh muc HC9 (bang ky vong muc 4.5, ca Lambda=4 va Lambda=1, co yeu).
"""
from __future__ import annotations

import sys
from pathlib import Path

EXP_DIR = Path(__file__).resolve().parents[3] / "experiments"
if str(EXP_DIR) not in sys.path:
    sys.path.insert(0, str(EXP_DIR))


def test_t6_quota_generation_table():
    from data_gen.generate import compute_hc9_quota

    # Lambda = 4
    q_kids_4, weak_k4 = compute_hc9_quota(n_sessions=8, rho_min_permille=200, rho_max_permille=400)
    assert q_kids_4 == {"native": {"min": 2, "max": 3}, "local": {"min": 5, "max": 6}}
    assert weak_k4 is False

    q_comm_4, weak_c4 = compute_hc9_quota(n_sessions=12, rho_min_permille=300, rho_max_permille=500)
    assert q_comm_4 == {"native": {"min": 4, "max": 6}, "local": {"min": 6, "max": 8}}
    assert weak_c4 is False

    q_ielts_4, weak_i4 = compute_hc9_quota(n_sessions=12, rho_min_permille=100, rho_max_permille=300)
    assert q_ielts_4 == {"native": {"min": 2, "max": 3}, "local": {"min": 9, "max": 10}}
    assert weak_i4 is False

    # Lambda = 1
    q_kids_1, weak_k1 = compute_hc9_quota(n_sessions=2, rho_min_permille=200, rho_max_permille=400)
    assert q_kids_1 == {"native": {"min": 0, "max": 1}, "local": {"min": 1, "max": 2}}
    assert weak_k1 is True

    q_comm_1, weak_c1 = compute_hc9_quota(n_sessions=3, rho_min_permille=300, rho_max_permille=500)
    assert q_comm_1 == {"native": {"min": 1, "max": 1}, "local": {"min": 2, "max": 2}}
    assert weak_c1 is False

    q_ielts_1, weak_i1 = compute_hc9_quota(n_sessions=3, rho_min_permille=100, rho_max_permille=300)
    assert q_ielts_1 == {"native": {"min": 0, "max": 1}, "local": {"min": 2, "max": 3}}
    assert weak_i1 is True

    # Co yeu khi rho_min = 0 -> N_min(Native) = 0
    q_zero, weak_z = compute_hc9_quota(n_sessions=8, rho_min_permille=0, rho_max_permille=300)
    assert q_zero["native"]["min"] == 0
    assert weak_z is True
