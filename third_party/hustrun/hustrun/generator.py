"""由路径生成一条可直接提交的运动记录。

成功样本说明服务端判的是**轨迹是否像真人跑的**：
速度要在 4.0–5.0 m/s 之间缓慢起伏、定位精度要随机、配速/分钟速度必须能由
轨迹和时长推导出来。本模块按同一统计特征生成 1 Hz 轨迹：

- 沿给定折线前进，速度 = 基准 + 慢正弦 + 小噪声，钳在 4.0–5.0 m/s；
- 每点 ``s`` 是定位瞬时 km/h（与 ``d / Δt`` 不必相等，官方样本也是如此）；
- ``d`` 由相邻坐标直接算 haversine，``da`` 为 ``d`` 的累计；
- 时间戳从服务端下发的运动开始时刻起算，采样间隔 1 s 附近轻微抖动；
- 配速、分钟速度、平均速度、步数、步频全部由同一条轨迹派生，
  并通过 ``consistency`` 的内部一致性检查。
"""

from __future__ import annotations

import json
import math
import random
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Optional, Sequence

from .consistency import (
    assert_record_consistent,
    format_pace,
    haversine_distance_m,
)
from .models import MinuteSpeedEntry, PaceEntry, SportRecord, TrackPoint

_EARTH_RADIUS_M = 6_371_000.0
_M_PER_DEG_LAT = 111_320.0
# beginTime/endTime 是手机本地时间；服务在境内，按 UTC+8 写死可避免本机时区
# 不是中国时区时字符串和 startdatelong 对不上。
_CHINA_TZ = timezone(timedelta(hours=8))

DEFAULT_SPORT_TYPE = "3"
DEFAULT_ROUTE_ID = "7"
DEFAULT_ROUTE_NAME = "跑步-男生"
# 与西操离线扰动预览默认强度（scale=9 px ≈ 2.65 px/m → ±1.7 m）对齐，
# 同时远小于内圈 2.99 m、外圈 6.20 m 的最小安全余量。
DEFAULT_PERTURBATION_M = 1.7
PERTURBATION_MODE = "fractal-lateral-v1"


class _FractalLateralPerturber:
    """基于连续里程的多八度 1D 平滑分形噪声横向扰动器。"""

    def __init__(
        self,
        rng: random.Random,
        max_lateral_m: float = DEFAULT_PERTURBATION_M,
        max_slope: float = 0.18,
    ) -> None:
        self.max_lateral_m = max_lateral_m
        self.max_slope = max_slope
        self.octaves = [
            (rng.uniform(95.0, 145.0), 0.45, rng.uniform(0.0, 1000.0), rng.getrandbits(64)),
            (rng.uniform(24.0, 36.0), 0.33, rng.uniform(0.0, 1000.0), rng.getrandbits(64)),
            (rng.uniform(8.5, 13.5), 0.22, rng.uniform(0.0, 1000.0), rng.getrandbits(64)),
        ]
        self.bias = rng.uniform(-0.25, 0.25) * max_lateral_m
        self.prev_s: Optional[float] = None
        self.prev_val: Optional[float] = None

    @staticmethod
    def _hash(i: int, seed_val: int) -> float:
        x = (i * 0x9E3779B97F4A7C15 ^ seed_val) & 0xFFFFFFFFFFFFFFFF
        x = ((x ^ (x >> 30)) * 0xBF58476D1CE4E5B9) & 0xFFFFFFFFFFFFFFFF
        x = ((x ^ (x >> 27)) * 0x94D049BB133111EB) & 0xFFFFFFFFFFFFFFFF
        x ^= x >> 31
        return (x / 0xFFFFFFFFFFFFFFFF) * 2.0 - 1.0

    def _raw(self, pos: float) -> float:
        if self.max_lateral_m <= 0.0:
            return 0.0
        total = 0.0
        for wl, w, phase, seed_val in self.octaves:
            u = pos / wl + phase
            i0 = math.floor(u)
            f = u - i0
            t = f * f * (3.0 - 2.0 * f)
            v0 = self._hash(i0, seed_val)
            v1 = self._hash(i0 + 1, seed_val)
            total += w * (v0 + (v1 - v0) * t)
        val = self.bias + total * (1.85 * self.max_lateral_m)
        return self.max_lateral_m * math.tanh(val / self.max_lateral_m)

    def sample(self, pos: float) -> float:
        target = self._raw(pos)
        if self.prev_val is None or self.prev_s is None:
            self.prev_s = pos
            self.prev_val = target
            return target
        ds = max(0.5, abs(pos - self.prev_s))
        limit = self.max_slope * ds
        delta = max(-limit, min(limit, target - self.prev_val))
        val = max(-self.max_lateral_m, min(self.max_lateral_m, self.prev_val + delta))
        self.prev_s = pos
        self.prev_val = val
        return val


@dataclass(frozen=True)
class RouteGeometry:
    """闭合/开放折线及其累计长度。"""

    points: tuple[tuple[float, float], ...]
    cumulative: tuple[float, ...]
    length_m: float

    def point_at(self, distance_m: float) -> tuple[float, float, float]:
        """返回沿折线 ``distance_m`` 处的 ``(lat, lon, bearing_deg)``。"""
        if self.length_m <= 0 or len(self.points) < 2:
            lat, lon = self.points[0] if self.points else (0.0, 0.0)
            return lat, lon, 0.0
        distance_m %= self.length_m
        lo, hi = 0, len(self.cumulative) - 1
        while lo + 1 < hi:
            mid = (lo + hi) // 2
            if self.cumulative[mid] <= distance_m:
                lo = mid
            else:
                hi = mid
        start = self.points[lo]
        end = self.points[hi]
        segment = self.cumulative[hi] - self.cumulative[lo]
        fraction = 0.0 if segment <= 0 else (distance_m - self.cumulative[lo]) / segment
        lat = start[0] + (end[0] - start[0]) * fraction
        lon = start[1] + (end[1] - start[1]) * fraction
        return lat, lon, _bearing(start[0], start[1], end[0], end[1])


def load_route(path: str | Path) -> RouteGeometry:
    """读取 ``[[lat, lon], ...]`` 形式的路径文件。"""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, list) or len(raw) < 2:
        raise ValueError(f"路径文件格式无效: {path}")
    points = [(float(item[0]), float(item[1])) for item in raw]
    return build_geometry(points)


def _chaikin(points: Sequence[tuple[float, float]], iterations: int) -> list[tuple[float, float]]:
    """Chaikin 圆角：去掉描点留下的 1 m 级锯齿，让 1 Hz 采样不再切掉拐角。"""
    pts = list(points)
    closed = pts[0] == pts[-1]
    for _ in range(max(0, iterations)):
        smoothed: list[tuple[float, float]] = []
        if not closed:
            smoothed.append(pts[0])
        for start, end in zip(pts, pts[1:]):
            smoothed.append(
                (0.75 * start[0] + 0.25 * end[0], 0.75 * start[1] + 0.25 * end[1])
            )
            smoothed.append(
                (0.25 * start[0] + 0.75 * end[0], 0.25 * start[1] + 0.75 * end[1])
            )
        if closed:
            smoothed.append(smoothed[0])
        else:
            smoothed.append(pts[-1])
        pts = smoothed
    return pts


def build_geometry(
    points: Sequence[tuple[float, float]],
    smooth_iterations: int = 3,
) -> RouteGeometry:
    """构造几何；首尾距离小于 20 m 时自动按闭合路径处理。"""
    pts = list(points)
    if haversine_distance_m(pts[0][0], pts[0][1], pts[-1][0], pts[-1][1]) < 20.0:
        if pts[0] != pts[-1]:
            pts.append(pts[0])
    if smooth_iterations:
        pts = _chaikin(pts, smooth_iterations)
    cumulative = [0.0]
    total = 0.0
    for start, end in zip(pts, pts[1:]):
        total += haversine_distance_m(start[0], start[1], end[0], end[1])
        cumulative.append(total)
    if total <= 0:
        raise ValueError("路径总长度为 0")
    return RouteGeometry(tuple(pts), tuple(cumulative), total)


def _bearing(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


def _offset_meters(lat: float, lon: float, north_m: float, east_m: float) -> tuple[float, float]:
    lat2 = lat + north_m / _M_PER_DEG_LAT
    lon2 = lon + east_m / (_M_PER_DEG_LAT * math.cos(math.radians(lat)))
    return lat2, lon2


def _round_coord(value: float) -> float:
    return round(value, 6)


def _format_number(value: float, digits: int = 2) -> str:
    return f"{value:.{digits}f}".rstrip("0").rstrip(".")


def _format_duration(seconds: int) -> str:
    hours, remainder = divmod(max(0, int(seconds)), 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def _format_datetime(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000.0, tz=_CHINA_TZ).strftime(
        "%Y-%m-%d %H:%M:%S"
    )


def _build_pace(points: Sequence[TrackPoint], start_ms: int) -> list[PaceEntry]:
    """按每公里切分，生成 ``cpacestr`` 等价条目。"""
    entries: list[PaceEntry] = []
    if not points:
        return entries
    previous_seconds = 0
    next_km = 1
    for point in points:
        if point.t <= 0 or point.da < next_km * 1000.0:
            continue
        elapsed = int(round((point.t - start_ms) / 1000.0))
        segment = max(1, elapsed - previous_seconds)
        entries.append(
            PaceEntry(
                km=str(next_km),
                t=format_pace(segment),
                km_total_length=float(next_km),
                km_dlsj=elapsed,
            )
        )
        previous_seconds = elapsed
        next_km += 1
    return entries


def _build_minute_speed(points: Sequence[TrackPoint], start_ms: int) -> list[MinuteSpeedEntry]:
    """按自然分钟聚合轨迹点的瞬时速度。"""
    buckets: dict[int, list[float]] = {}
    for point in points:
        if point.t <= 0 or point.s <= 0:
            continue
        minute = int((point.t - start_ms) // 60_000) + 1
        buckets.setdefault(minute, []).append(point.s)
    entries: list[MinuteSpeedEntry] = []
    for minute in sorted(buckets):
        values = buckets[minute]
        average = sum(values) / len(values)
        entries.append(MinuteSpeedEntry(min=str(minute), v=_format_number(average, 2)))
    return entries


def validate_generation_options(
    *,
    target_distance_m: float,
    perturbation_m: float = DEFAULT_PERTURBATION_M,
    min_speed_mps: float = 4.0,
    max_speed_mps: float = 5.0,
    min_accuracy_m: float = 4.0,
    max_accuracy_m: float = 12.0,
) -> None:
    """在发起外部请求或生成轨迹前统一校验生成参数。"""
    def _finite_number(value: object, label: str) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{label}无效")
        num = float(value)
        if not math.isfinite(num):
            raise ValueError(f"{label}无效")
        return num

    distance = _finite_number(target_distance_m, "目标距离")
    perturbation = _finite_number(perturbation_m, "扰动幅度")
    min_speed = _finite_number(min_speed_mps, "最小速度")
    max_speed = _finite_number(max_speed_mps, "最大速度")
    min_acc = _finite_number(min_accuracy_m, "最小精度")
    max_acc = _finite_number(max_accuracy_m, "最大精度")

    if distance < 100.0:
        raise ValueError("目标距离过短")
    if not (1.0 <= min_speed < max_speed <= 12.0):
        raise ValueError("速度范围无效")
    if not (0.0 <= min_acc < max_acc <= 50.0):
        raise ValueError("精度范围无效")
    if not (0.0 <= perturbation <= 5.0):
        raise ValueError("扰动幅度无效")


def _sample_track_steps(
    route: RouteGeometry,
    *,
    target_distance_m: float,
    rng: random.Random,
    min_speed_mps: float = 4.0,
    max_speed_mps: float = 5.0,
    first_fix_delay_s: float = 2.0,
    perturbation_m: float = DEFAULT_PERTURBATION_M,
) -> list[tuple[float, float, int, float, float, float]]:
    """采样轨迹点序列：``(lat, lon, elapsed_ms, measured_mps, cumulative_m, segment_m)``。"""
    base_speed = rng.uniform(min_speed_mps + 0.15, max_speed_mps - 0.15)
    speed_amplitude = rng.uniform(0.18, 0.35)
    speed_period = rng.uniform(55.0, 95.0)
    speed_phase = rng.uniform(0.0, 2.0 * math.pi)
    perturber = _FractalLateralPerturber(rng, max_lateral_m=perturbation_m)

    # 官方样本的第一个点是一个占位点：t=0、速度/精度/里程全为 0。
    start_lat, start_lon, start_bearing = route.point_at(0.0)
    start_lateral = perturber.sample(0.0)
    start_radial = math.radians(start_bearing)
    start_lat, start_lon = _offset_meters(
        start_lat,
        start_lon,
        -math.sin(start_radial) * start_lateral,
        math.cos(start_radial) * start_lateral,
    )
    steps: list[tuple[float, float, int, float, float, float]] = [
        (_round_coord(start_lat), _round_coord(start_lon), 0, 0.0, 0.0, 0.0)
    ]

    elapsed_s = first_fix_delay_s
    travelled = 0.0
    cumulative = 0.0
    previous_lat: Optional[float] = None
    previous_lon: Optional[float] = None
    previous_elapsed_ms = 0

    while cumulative < target_distance_m:
        speed = (
            base_speed
            + speed_amplitude * math.sin(2.0 * math.pi * elapsed_s / speed_period + speed_phase)
            + rng.gauss(0.0, 0.05)
        )
        speed = min(max(speed, min_speed_mps), max_speed_mps)
        interval = 1.0 + rng.uniform(-0.05, 0.05)
        travelled += speed * interval

        lat, lon, bearing = route.point_at(travelled)
        # 多八度分形横向扰动：与西操离线预览一致，自然分离各圈并避免规整贴线。
        lateral = perturber.sample(travelled)
        radial = math.radians(bearing)
        north = -math.sin(radial) * lateral
        east = math.cos(radial) * lateral
        lat, lon = _offset_meters(lat, lon, north, east)
        lat, lon = _round_coord(lat), _round_coord(lon)

        elapsed_ms = int(round(elapsed_s * 1000.0))
        if previous_lat is None:
            segment = 0.0
            measured = speed
        else:
            segment = haversine_distance_m(previous_lat, previous_lon, lat, lon)
            measured = segment / max(0.2, (elapsed_ms - previous_elapsed_ms) / 1000.0)
        cumulative += segment
        steps.append((lat, lon, elapsed_ms, measured, cumulative, segment))
        previous_lat, previous_lon = lat, lon
        previous_elapsed_ms = elapsed_ms
        elapsed_s += interval

    return steps


def preview_route_points(
    route: RouteGeometry | Sequence[tuple[float, float]],
    *,
    target_distance_m: float = 2_100.0,
    seed: Optional[int] = None,
    perturbation_m: float = DEFAULT_PERTURBATION_M,
) -> tuple[tuple[float, float], ...]:
    """仅生成与上传同源的预览轨迹坐标，不构造 SportRecord 或访问网络。"""
    validate_generation_options(
        target_distance_m=target_distance_m,
        perturbation_m=perturbation_m,
    )
    if not isinstance(route, RouteGeometry):
        route = build_geometry(route)
    rng = random.Random(seed)
    track_rng = random.Random(rng.getrandbits(64))
    steps = _sample_track_steps(
        route,
        target_distance_m=target_distance_m,
        rng=track_rng,
        perturbation_m=perturbation_m,
    )
    return tuple((lat, lon) for lat, lon, *_ in steps)


def generate_route_record(
    route: RouteGeometry | Sequence[tuple[float, float]],
    *,
    start_ms: int,
    sport_id: str,
    xh: str,
    name: str = "",
    target_distance_m: float = 2_100.0,
    seed: Optional[int] = None,
    sport_type: str = DEFAULT_SPORT_TYPE,
    route_id: str = DEFAULT_ROUTE_ID,
    route_name: str = DEFAULT_ROUTE_NAME,
    min_speed_mps: float = 4.0,
    max_speed_mps: float = 5.0,
    min_accuracy_m: float = 4.0,
    max_accuracy_m: float = 12.0,
    first_fix_delay_s: float = 2.0,
    perturbation_m: float = DEFAULT_PERTURBATION_M,
) -> SportRecord:
    """沿路径生成一条内部一致的跑步记录。

    ``start_ms`` 必须是服务端时间；记录会从该时刻起按真实时间前进，调用方
    应等到 ``end_date_long`` 之后再做实际上传。
    """
    validate_generation_options(
        target_distance_m=target_distance_m,
        perturbation_m=perturbation_m,
        min_speed_mps=min_speed_mps,
        max_speed_mps=max_speed_mps,
        min_accuracy_m=min_accuracy_m,
        max_accuracy_m=max_accuracy_m,
    )
    if not isinstance(route, RouteGeometry):
        route = build_geometry(route)

    rng = random.Random(seed)
    track_rng = random.Random(rng.getrandbits(64))
    telemetry_rng = random.Random(rng.getrandbits(64))

    steps = _sample_track_steps(
        route,
        target_distance_m=target_distance_m,
        rng=track_rng,
        min_speed_mps=min_speed_mps,
        max_speed_mps=max_speed_mps,
        first_fix_delay_s=first_fix_delay_s,
        perturbation_m=perturbation_m,
    )

    points: list[TrackPoint] = []
    lat0, lon0, *_ = steps[0]
    points.append(
        TrackPoint(
            a=lat0,
            o=lon0,
            v=1,
            s=0.0,
            t=0,
            ac=0.0,
            da=0.0,
            d=0.0,
        )
    )

    previous_ms = start_ms
    cumulative = 0.0
    for lat, lon, elapsed_ms, measured, cum_m, seg_m in steps[1:]:
        point_ms = start_ms + elapsed_ms
        # 定位速度以真实坐标位移为准，只叠加 1–2 % 定位噪声。这样
        # ``avgSpeed == Σd / activeTime`` 与逐点 ``s`` 天然一致。
        reported = measured * telemetry_rng.uniform(0.985, 1.015)
        accuracy = round(telemetry_rng.uniform(min_accuracy_m, max_accuracy_m), 1)
        points.append(
            TrackPoint(
                a=lat,
                o=lon,
                v=1,
                s=round(reported * 3.6, 2),
                t=point_ms,
                ac=accuracy,
                da=round(cum_m, 6),
                d=round(seg_m, 6),
            )
        )
        previous_ms = point_ms
        cumulative = cum_m

    # 结束时间向上取整到秒，和官方样本一致（enddatelong 是整秒）。
    end_ms = int(math.ceil(previous_ms / 1000.0) * 1000)
    active_seconds = max(1, int(round((end_ms - start_ms) / 1000.0)))
    distance_km = cumulative / 1000.0

    average_speed = distance_km / (active_seconds / 3600.0)
    average_pace_seconds = active_seconds / distance_km
    cadence = telemetry_rng.uniform(155.0, 172.0)
    total_step = max(1, int(round(cadence * active_seconds / 60.0)))
    step_minute = total_step / (active_seconds / 60.0)

    # 与改包 App（v51）的 UploadJsonSports.build() 保持一致：
    #   maxSpeedPerHour 最终被覆盖为 avgSpeed；
    #   minSpeedPerHour 经 clampMin：原值 >= 6.0 时统一写成 "6.0"。
    # 这是 2026-10-24 唯一被判 isValid=1 的 v50 payload 的实际形状。
    point_speeds = [point.s for point in points if point.s > 0]
    maximum_speed = average_speed
    minimum_speed = min(point_speeds, default=average_speed)
    if minimum_speed >= 6.0:
        # clampMin() 的产物是字符串 "6.0"，保留一位小数以免和官方 payload 不同。
        minimum_speed_text = "6.0"
    else:
        minimum_speed_text = _format_number(minimum_speed, 2)

    first_movement = next(
        ((point.t - start_ms) // 1000 for point in points if point.t > 0 and point.d > 0),
        active_seconds,
    )

    record = SportRecord(
        sport_id=sport_id,
        xh=xh,
        name=name,
        route_id=route_id,
        route_name=route_name,
        sport_type=sport_type,
        start_date=_format_datetime(start_ms),
        end_date=_format_datetime(end_ms),
        start_date_long=start_ms,
        end_date_long=end_ms,
        dl_time=_format_duration(active_seconds),
        last_odometer_time=_format_duration(int(first_movement)),
        dllc=_format_number(distance_km, 2),
        total_step=total_step,
        avg_speed=_format_number(average_speed, 2),
        avg_pace=format_pace(average_pace_seconds),
        cal=round(distance_km * telemetry_rng.uniform(53.0, 60.0), 1),
        step_minute=_format_number(step_minute, 1),
        max_speed_per_hour=_format_number(maximum_speed, 2),
        min_speed_per_hour=minimum_speed_text,
        indoor=0,
        activity_status=1,
        status=0,
        result=1,
        gyro_upload_status=0,
        has_photo=0,
        points=points,
        pace=_build_pace(points, start_ms),
        minute_speed=_build_minute_speed(points, start_ms),
    )
    assert_record_consistent(record)
    return record


SENSOR_SAMPLE_HZ = 20


def make_sensor_trace(duration_seconds: int, seed: Optional[int] = None) -> str:
    """生成与记录时长匹配的加速度幅值序列（20 Hz）。

    真机样本约每个 1 Hz 轨迹点对应 18.4 个采样值（≈20 Hz），1.2.1 客户端
    也固定按 ``20 * activeTime`` 生成，这里保持一致。
    """
    rng = random.Random(seed)
    samples: list[float] = []
    total = max(1, int(duration_seconds * SENSOR_SAMPLE_HZ))
    phase = rng.uniform(0.0, 2.0 * math.pi)
    for index in range(total):
        t = index / SENSOR_SAMPLE_HZ
        cadence_hz = rng.uniform(2.6, 2.9)
        stride = 5.2 * math.sin(2.0 * math.pi * cadence_hz * t + phase)
        sway = 0.8 * math.sin(2.0 * math.pi * 0.35 * t)
        noise = rng.gauss(0.0, 0.45)
        samples.append(round(9.8 + stride + sway + noise, 6))
    return json.dumps(samples, separators=(",", ":"))


def route_summary(record: SportRecord) -> str:
    return (
        f"{record.start_date} → {record.end_date} | "
        f"{record.dllc} km | {record.dl_time} | "
        f"{record.avg_speed} km/h | {len(record.points)} 点"
    )


def iter_route_points(points: Iterable[TrackPoint]) -> Iterable[tuple[float, float, float]]:
    for point in points:
        yield point.a, point.o, point.s
