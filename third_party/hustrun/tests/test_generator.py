"""生成器与 payload 构造的离线测试。"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from hustrun.builder import build_json_string
from hustrun.consistency import haversine_distance_m, validate_record_consistency
from hustrun.generator import (
    DEFAULT_PERTURBATION_M,
    generate_route_record,
    load_route,
    make_sensor_trace,
    preview_route_points,
)
from hustrun.models import AuthConfig


AUTH = AuthConfig(
    token="x" * 32,
    secret="0123456789abcdef" * 4,
    sign="",
    timestamp="",
    web_view_time="",
    xh="U000000000",
    name="测试",
    imei="00000000-0000-0000-0000-000000000000",
    user_agent="hzkjapp/1.0.9",
    phone_version="PJE110,35,15|1.0.9",
)

ROUTES = ROOT / "config" / "routes"


class GeneratorTest(unittest.TestCase):
    def test_all_routes_are_consistent(self):
        for path in sorted(ROUTES.glob("*.json")):
            with self.subTest(route=path.name):
                record = generate_route_record(
                    load_route(path),
                    start_ms=1_784_961_322_000,
                    sport_id="00000000-0000-4000-8000-000000000001",
                    xh=AUTH.xh,
                    target_distance_m=2_150,
                    seed=11,
                )
                self.assertEqual(validate_record_consistency(record), [])
                self.assertGreaterEqual(record.points[-1].da, 2_000)
                self.assertEqual(record.activity_status, 1)
                self.assertEqual(record.result, 1)

    def test_speed_statistics_match_geometry(self):
        record = generate_route_record(
            load_route(ROUTES / "route_track.json"),
            start_ms=1_784_961_322_000,
            sport_id="00000000-0000-4000-8000-000000000002",
            xh=AUTH.xh,
            target_distance_m=2_150,
            seed=3,
        )
        weighted = sum(
            point.s * (point.t - previous.t)
            for previous, point in zip(record.points[1:], record.points[2:])
        ) / (record.points[-1].t - record.points[1].t)
        self.assertAlmostEqual(weighted, float(record.avg_speed), delta=0.6)

    def test_speed_fields_match_patched_app(self):
        """v51 的 build() 会把 max 覆盖成 avg、把 min 统一成 "6.0"。"""
        record = generate_route_record(
            load_route(ROUTES / "route_track.json"),
            start_ms=1_784_961_322_000,
            sport_id="00000000-0000-4000-8000-000000000004",
            xh=AUTH.xh,
            target_distance_m=2_150,
            seed=13,
        )
        self.assertEqual(record.max_speed_per_hour, record.avg_speed)
        self.assertEqual(record.min_speed_per_hour, "6.0")

    def test_payload_shape(self):
        record = generate_route_record(
            load_route(ROUTES / "route_track.json"),
            start_ms=1_784_961_322_000,
            sport_id="00000000-0000-4000-8000-000000000003",
            xh=AUTH.xh,
            target_distance_m=2_150,
            seed=5,
        )
        payload = json.loads(build_json_string(record, AUTH))
        self.assertEqual(payload["sportId"], record.sport_id)
        self.assertEqual(payload["isValid"], 1)
        self.assertEqual(len(payload["coordinate"]), len(record.points))
        self.assertEqual(payload["coordinate"][0]["t"], 0)
        self.assertNotIn("baseObjId", payload["coordinate"][0])

    def test_sensor_trace_length(self):
        trace = json.loads(make_sensor_trace(500, seed=1))
        self.assertEqual(len(trace), 10_000)
        self.assertTrue(all(0 < value < 40 for value in trace))

    def test_fractal_perturbation_determinism_and_seed_variation(self):
        geometry = load_route(ROUTES / "route_hand.json")
        r1 = generate_route_record(
            geometry,
            start_ms=1_784_961_322_000,
            sport_id="00000000-0000-4000-8000-000000000010",
            xh=AUTH.xh,
            target_distance_m=2_452,
            seed=42,
        )
        r2 = generate_route_record(
            geometry,
            start_ms=1_784_961_322_000,
            sport_id="00000000-0000-4000-8000-000000000010",
            xh=AUTH.xh,
            target_distance_m=2_452,
            seed=42,
        )
        r3 = generate_route_record(
            geometry,
            start_ms=1_784_961_322_000,
            sport_id="00000000-0000-4000-8000-000000000010",
            xh=AUTH.xh,
            target_distance_m=2_452,
            seed=43,
        )
        self.assertEqual(
            [(p.a, p.o) for p in r1.points],
            [(p.a, p.o) for p in r2.points],
        )
        self.assertNotEqual(
            [(p.a, p.o) for p in r1.points],
            [(p.a, p.o) for p in r3.points],
        )

    def test_perturbation_zero_vs_default_and_lap_separation(self):
        geometry = load_route(ROUTES / "route_hand.json")
        def min_dist_to_route(lat: float, lon: float) -> float:
            return min(
                haversine_distance_m(lat, lon, rl, ro)
                for rl, ro in geometry.points
            )

        clean = generate_route_record(
            geometry,
            start_ms=1_784_961_322_000,
            sport_id="00000000-0000-4000-8000-000000000011",
            xh=AUTH.xh,
            target_distance_m=2_452,
            seed=7,
            perturbation_m=0.0,
        )
        perturbed = generate_route_record(
            geometry,
            start_ms=1_784_961_322_000,
            sport_id="00000000-0000-4000-8000-000000000012",
            xh=AUTH.xh,
            target_distance_m=2_452,
            seed=7,
        )
        self.assertEqual(validate_record_consistency(clean), [])
        self.assertEqual(validate_record_consistency(perturbed), [])

        clean_dists = [min_dist_to_route(p.a, p.o) for p in clean.points]
        perturbed_dists = [min_dist_to_route(p.a, p.o) for p in perturbed.points]
        self.assertLess(max(clean_dists), 0.35)
        self.assertGreater(max(perturbed_dists), 0.8)
        self.assertLessEqual(max(perturbed_dists), DEFAULT_PERTURBATION_M + 0.15)

        # Consecutive laps on the ~413 m track should not collapse onto one line.
        lap1 = [p for p in perturbed.points if 100.0 <= p.da <= 350.0]
        lap2 = [p for p in perturbed.points if 513.0 <= p.da <= 763.0]
        self.assertTrue(lap1 and lap2)
        lap_sep = [
            min(haversine_distance_m(p.a, p.o, q.a, q.o) for q in lap2)
            for p in lap1
        ]
        self.assertGreater(sum(lap_sep) / len(lap_sep), 0.25)

    def test_invalid_perturbation_rejected(self):
        geometry = load_route(ROUTES / "route_hand.json")
        for bad in (-0.1, 6.0, float("nan"), True):
            with self.subTest(perturbation_m=bad):
                with self.assertRaises(ValueError):
                    generate_route_record(
                        geometry,
                        start_ms=1_784_961_322_000,
                        sport_id="00000000-0000-4000-8000-000000000013",
                        xh=AUTH.xh,
                        target_distance_m=2_150,
                        perturbation_m=bad,
                    )

    def test_preview_points_match_generated_record_exactly(self):
        for name in ("route_hand.json", "route_track.json"):
            with self.subTest(route=name):
                geometry = load_route(ROUTES / name)
                preview = preview_route_points(
                    geometry,
                    target_distance_m=2_452,
                    seed=99,
                )
                record = generate_route_record(
                    geometry,
                    start_ms=1_784_961_322_000,
                    sport_id="00000000-0000-4000-8000-000000000014",
                    xh=AUTH.xh,
                    target_distance_m=2_452,
                    seed=99,
                )
                self.assertEqual(preview, tuple((p.a, p.o) for p in record.points))


if __name__ == "__main__":
    unittest.main()
