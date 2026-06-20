"""Strava API 客户端

负责与 Strava API 通信：上传活动、查询已有活动（去重）、处理 OAuth 认证。
"""

import os
import logging
from datetime import datetime, timedelta
from typing import Optional

import requests
from tenacity import retry, stop_after_attempt, wait_exponential

from .models import ActivitySummary, ActivityType

logger = logging.getLogger(__name__)


class StravaClient:
    """Strava API v3 客户端"""

    BASE_URL = "https://www.strava.com/api/v3"
    AUTH_URL = "https://www.strava.com/oauth/token"

    def __init__(
        self,
        client_id: str,
        client_secret: str,
        refresh_token: str,
    ):
        self.client_id = client_id
        self.client_secret = client_secret
        self.refresh_token = refresh_token
        self._access_token: Optional[str] = None
        self._token_expires_at: float = 0.0

    def _refresh_access_token(self) -> str:
        """使用 refresh_token 获取新的 access_token"""
        logger.info("刷新 Strava access token...")

        resp = requests.post(
            self.AUTH_URL,
            data={
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "grant_type": "refresh_token",
                "refresh_token": self.refresh_token,
            },
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()

        self._access_token = data["access_token"]
        self._token_expires_at = data["expires_at"]
        self.refresh_token = data.get("refresh_token", self.refresh_token)

        logger.info("Strava access token 刷新成功")
        return self._access_token

    @property
    def access_token(self) -> str:
        """获取当前有效的 access_token，必要时自动刷新"""
        if self._access_token is None or datetime.now().timestamp() > self._token_expires_at - 300:
            self._refresh_access_token()
        return self._access_token

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.access_token}"}

    def get_recent_activities(self, days_back: int = 30) -> list[dict]:
        """获取 Strava 上最近的活动列表，用于去重"""
        after = datetime.now() - timedelta(days=days_back)
        after_epoch = int(after.timestamp())

        activities = []
        page = 1
        while True:
            resp = requests.get(
                f"{self.BASE_URL}/athlete/activities",
                headers=self._headers(),
                params={"after": after_epoch, "per_page": 100, "page": page},
                timeout=30,
            )
            resp.raise_for_status()
            page_data = resp.json()
            if not page_data:
                break
            activities.extend(page_data)
            page += 1

        return activities

    def find_duplicate(
        self,
        activity: ActivitySummary,
        recent_activities: list[dict],
    ) -> Optional[str]:
        """检查是否已有重复活动（同日期 + 同类型 + 相近时长）"""
        activity_date = activity.start_time.strftime("%Y-%m-%d")
        strava_type = ActivityType.to_strava(activity.activity_type)

        for sa in recent_activities:
            sa_date = sa.get("start_date_local", "")[:10]
            sa_type = sa.get("type", "")
            sa_duration = sa.get("elapsed_time", 0)

            if sa_date != activity_date:
                continue
            if sa_type != strava_type:
                continue

            # 时长误差在 30 秒以内视为重复
            duration_diff = abs(sa_duration - activity.duration_seconds)
            if duration_diff <= 30:
                return str(sa["id"])

        return None

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(multiplier=1, min=2, max=10))
    def upload_activity(
        self,
        activity: ActivitySummary,
        file_path: str,
        description: str = "",
        private: bool = False,
    ) -> Optional[str]:
        """上传活动文件到 Strava

        Args:
            activity: 活动摘要
            file_path: FIT/GPX/TCX 文件路径
            description: 活动描述
            private: 是否设为私有

        Returns:
            Strava activity ID，失败返回 None
        """
        # 判断文件类型
        ext = os.path.splitext(file_path)[1].lower()
        data_type_map = {
            ".fit": "fit",
            ".gpx": "gpx",
            ".tcx": "tcx",
        }
        data_type = data_type_map.get(ext, "fit")

        with open(file_path, "rb") as f:
            resp = requests.post(
                f"{self.BASE_URL}/uploads",
                headers=self._headers(),
                files={
                    "file": (os.path.basename(file_path), f),
                },
                data={
                    "name": activity.name,
                    "description": description,
                    "trainer": "false",
                    "commute": "false",
                    "data_type": data_type,
                    "external_id": f"garmin-cn-{activity.activity_id}",
                },
                timeout=120,
            )
            resp.raise_for_status()

        upload_result = resp.json()

        # Strava 上传是异步的，需要轮询状态
        upload_id = upload_result.get("id")
        if not upload_id:
            logger.error(f"上传失败，无 upload_id: {upload_result}")
            return None

        activity_id = self._wait_for_upload(upload_id)
        if activity_id and private:
            self._set_activity_private(activity_id)

        return activity_id

    def _wait_for_upload(self, upload_id: int, timeout: int = 120) -> Optional[str]:
        """轮询等待上传完成"""
        import time

        start = time.time()
        while time.time() - start < timeout:
            resp = requests.get(
                f"{self.BASE_URL}/uploads/{upload_id}",
                headers=self._headers(),
                timeout=30,
            )
            resp.raise_for_status()
            status = resp.json()

            if status.get("status") == "Your activity is ready.":
                activity_id = str(status.get("activity_id"))
                logger.info(f"上传完成，Strava activity ID: {activity_id}")
                return activity_id

            if status.get("error"):
                logger.error(f"上传错误: {status['error']}")
                return None

            time.sleep(3)

        logger.error("上传超时")
        return None

    def _set_activity_private(self, activity_id: str):
        """将活动设为私有"""
        try:
            resp = requests.put(
                f"{self.BASE_URL}/activities/{activity_id}",
                headers=self._headers(),
                json={"trainer": False},
                timeout=30,
            )
            resp.raise_for_status()
            logger.info(f"活动 {activity_id} 已设为私有")
        except Exception as e:
            logger.warning(f"设置活动私密失败: {e}")

    @classmethod
    def get_initial_refresh_token(
        cls,
        client_id: str,
        client_secret: str,
        authorization_code: str,
    ) -> str:
        """首次授权时使用 authorization_code 换取 refresh_token"""
        resp = requests.post(
            cls.AUTH_URL,
            data={
                "client_id": client_id,
                "client_secret": client_secret,
                "grant_type": "authorization_code",
                "code": authorization_code,
            },
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
        return data["refresh_token"]
