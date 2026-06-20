"""数据模型定义"""

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Optional


class ActivityType(str, Enum):
    """活动类型枚举"""
    CYCLING = "cycling"
    RUNNING = "running"
    SWIMMING = "swimming"
    HIKING = "hiking"
    WALKING = "walking"
    OTHER = "other"

    @classmethod
    def from_garmin(cls, garmin_type: str) -> "ActivityType":
        """将 Garmin 活动类型映射到统一类型"""
        type_map = {
            "running": cls.RUNNING,
            "trail_running": cls.RUNNING,
            "treadmill_running": cls.RUNNING,
            "street_running": cls.RUNNING,
            "virtual_running": cls.RUNNING,
            "cycling": cls.CYCLING,
            "road_biking": cls.CYCLING,
            "mountain_biking": cls.CYCLING,
            "gravel_cycling": cls.CYCLING,
            "virtual_cycling": cls.CYCLING,
            "indoor_cycling": cls.CYCLING,
            "swimming": cls.SWIMMING,
            "pool_swimming": cls.SWIMMING,
            "open_water_swimming": cls.SWIMMING,
            "lap_swimming": cls.SWIMMING,
            "hiking": cls.HIKING,
            "walking": cls.WALKING,
            "casual_walking": cls.WALKING,
        }
        return type_map.get(garmin_type.lower(), cls.OTHER)

    @classmethod
    def to_strava(cls, activity_type: "ActivityType") -> str:
        """映射到 Strava 支持的活动类型"""
        strava_map = {
            cls.RUNNING: "Run",
            cls.CYCLING: "Ride",
            cls.SWIMMING: "Swim",
            cls.HIKING: "Hike",
            cls.WALKING: "Walk",
            cls.OTHER: "Workout",
        }
        return strava_map.get(activity_type, "Workout")


@dataclass
class ActivitySummary:
    """活动摘要信息（从列表接口获取）"""
    activity_id: str
    name: str
    activity_type: ActivityType
    start_time: datetime
    duration_seconds: float
    distance_meters: float
    elevation_gain_meters: float = 0.0
    avg_heart_rate: Optional[float] = None
    max_heart_rate: Optional[float] = None
    calories: float = 0.0
    description: str = ""

    @property
    def distance_km(self) -> float:
        return round(self.distance_meters / 1000, 2)

    @property
    def duration_str(self) -> str:
        h = int(self.duration_seconds // 3600)
        m = int((self.duration_seconds % 3600) // 60)
        s = int(self.duration_seconds % 60)
        if h > 0:
            return f"{h}:{m:02d}:{s:02d}"
        return f"{m}:{s:02d}"


@dataclass
class SyncResult:
    """单条同步结果"""
    activity_id: str
    activity_name: str
    success: bool
    strava_activity_id: Optional[str] = None
    error_message: Optional[str] = None
    skipped: bool = False
    skip_reason: str = ""


@dataclass
class SyncReport:
    """同步报告"""
    total: int = 0
    synced: int = 0
    skipped: int = 0
    failed: int = 0
    results: list[SyncResult] = field(default_factory=list)
    start_time: datetime = field(default_factory=datetime.now)
    end_time: Optional[datetime] = None

    @property
    def duration_seconds(self) -> float:
        if self.end_time:
            return (self.end_time - self.start_time).total_seconds()
        return 0

    def add_result(self, result: SyncResult):
        self.results.append(result)
        if result.skipped:
            self.skipped += 1
        elif result.success:
            self.synced += 1
        else:
            self.failed += 1
