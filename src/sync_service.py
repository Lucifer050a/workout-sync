"""核心同步服务

协调 Garmin Connect CN → Strava 的数据同步流程：
1. 从 Garmin CN 获取活动列表
2. 下载活动文件（GPX/TCX/FIT）
3. 上传到 Strava（带去重检查）
"""

import logging
import os
import time
from datetime import datetime
from typing import Optional

from .garmin_cn_client import GarminCNClient
from .strava_client import StravaClient
from .models import (
    ActivitySummary,
    ActivityType,
    SyncResult,
    SyncReport,
)

logger = logging.getLogger(__name__)


class SyncService:
    """Garmin CN → Strava 同步服务"""

    def __init__(
        self,
        garmin_client: GarminCNClient,
        strava_client: StravaClient,
        config: dict,
    ):
        self.garmin = garmin_client
        self.strava = strava_client
        self.config = config

        self.sync_config = config.get("sync", {})
        self.strava_config = config.get("strava", {})

    def sync(self) -> SyncReport:
        """执行完整同步流程"""
        report = SyncReport()
        days_back = self.sync_config.get("days_back", 30)
        activity_types = self.sync_config.get("activity_types", [])
        skip_duplicates = self.sync_config.get("skip_duplicates", True)

        logger.info(f"========== 开始同步 (最近 {days_back} 天) ==========")

        # Step 1: 登录 Garmin CN
        if not self.garmin.authenticate():
            logger.error("Garmin CN 登录失败，同步终止")
            report.end_time = datetime.now()
            return report

        # Step 2: 获取 Garmin 活动列表
        logger.info("正在获取 Garmin Connect CN 活动列表...")
        activities = self.garmin.get_activities(
            days_back=days_back,
            activity_types=activity_types if activity_types else None,
        )
        logger.info(f"获取到 {len(activities)} 条活动记录")

        if not activities:
            logger.info("没有需要同步的活动")
            report.end_time = datetime.now()
            return report

        # 活动按时间正序排列（先同步旧的）
        activities.sort(key=lambda a: a.start_time)

        # Step 3: 获取 Strava 已有活动（用于去重）
        recent_strava: list[dict] = []
        if skip_duplicates:
            try:
                recent_strava = self.strava.get_recent_activities(days_back=days_back)
                logger.info(f"Strava 最近有 {len(recent_strava)} 条活动")
            except Exception as e:
                logger.warning(f"获取 Strava 活动列表失败，跳过去重: {e}")

        # Step 4: 逐条同步
        report.total = len(activities)
        for i, activity in enumerate(activities):
            logger.info(
                f"[{i + 1}/{len(activities)}] 处理: {activity.name} "
                f"({activity.start_time.strftime('%Y-%m-%d %H:%M')}) "
                f"[{activity.activity_type.value}]"
            )

            result = self._sync_one(activity, recent_strava, skip_duplicates)
            report.add_result(result)

            # 请求间隔，避免触发 API 限频
            interval = self.sync_config.get("interval_seconds", 0)
            if interval > 0 and i < len(activities) - 1:
                time.sleep(interval)

        report.end_time = datetime.now()
        self._print_report(report)
        return report

    def _sync_one(
        self,
        activity: ActivitySummary,
        recent_strava: list[dict],
        skip_duplicates: bool,
    ) -> SyncResult:
        """同步单条活动"""
        # 去重检查
        if skip_duplicates:
            dup_id = self.strava.find_duplicate(activity, recent_strava)
            if dup_id:
                logger.info(f"  ⏭ 跳过（Strava 已有: {dup_id}）")
                return SyncResult(
                    activity_id=activity.activity_id,
                    activity_name=activity.name,
                    success=True,
                    skipped=True,
                    skip_reason=f"Strava 已存在: {dup_id}",
                )

        # 下载活动文件
        logger.info(f"  📥 下载活动文件...")
        file_path = self.garmin.download_with_fallback(activity.activity_id)
        if not file_path:
            logger.error(f"  ❌ 下载失败，无可用文件格式")
            return SyncResult(
                activity_id=activity.activity_id,
                activity_name=activity.name,
                success=False,
                error_message="无法下载活动文件",
            )

        # 构建描述
        description = self._build_description(activity)

        # 上传到 Strava
        logger.info(f"  📤 上传到 Strava...")
        try:
            strava_id = self.strava.upload_activity(
                activity=activity,
                file_path=file_path,
                description=description,
                private=self.strava_config.get("private", False),
            )

            if strava_id:
                logger.info(f"  ✅ 同步成功 → Strava ID: {strava_id}")
                return SyncResult(
                    activity_id=activity.activity_id,
                    activity_name=activity.name,
                    success=True,
                    strava_activity_id=strava_id,
                )
            else:
                return SyncResult(
                    activity_id=activity.activity_id,
                    activity_name=activity.name,
                    success=False,
                    error_message="上传失败（未返回 activity ID）",
                )

        except Exception as e:
            logger.error(f"  ❌ 上传异常: {e}")
            return SyncResult(
                activity_id=activity.activity_id,
                activity_name=activity.name,
                success=False,
                error_message=str(e),
            )

    def _build_description(self, activity: ActivitySummary) -> str:
        """根据模板构建活动描述"""
        template = self.strava_config.get(
            "description_template",
            "通过 Garmin Connect CN 同步",
        )

        try:
            return template.format(
                name=activity.name,
                type=activity.activity_type.value,
                distance=activity.distance_km,
                duration=activity.duration_str,
                elevation=round(activity.elevation_gain_meters, 1),
                avg_hr=round(activity.avg_heart_rate) if activity.avg_heart_rate else "N/A",
                max_hr=round(activity.max_heart_rate) if activity.max_heart_rate else "N/A",
                calories=round(activity.calories),
            )
        except KeyError:
            # 模板包含不支持的变量时，返回基础描述
            return f"通过 Garmin Connect CN 同步\n{activity.name}"

    def _print_report(self, report: SyncReport):
        """打印同步报告"""
        logger.info("=" * 50)
        logger.info("  同  步  报  告")
        logger.info("=" * 50)
        logger.info(f"  总计: {report.total}")
        logger.info(f"  ✅ 新增: {report.synced}")
        logger.info(f"  ⏭ 跳过: {report.skipped}")
        logger.info(f"  ❌ 失败: {report.failed}")
        logger.info(f"  耗时: {report.duration_seconds:.1f} 秒")
        logger.info("=" * 50)

        if report.failed > 0:
            logger.info("失败详情:")
            for r in report.results:
                if not r.success and not r.skipped:
                    logger.info(f"  - {r.activity_name}: {r.error_message}")
