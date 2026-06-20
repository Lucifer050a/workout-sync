"""Garmin Connect 国内版客户端

通过模拟登录 Garmin Connect CN (connect.garmin.cn) 获取活动数据。
采用 Garmin SSO 认证流程，与 garth 库类似但适配国内版域名。

参考：
- Garmin Connect CN 域名：connect.garmin.cn, sso.garmin.cn
- API 端点与全球版基本一致，仅域名不同
"""

import json
import logging
import os
import re
import time
from datetime import datetime, timedelta
from typing import Optional

import cloudscraper
import requests
from tenacity import retry, stop_after_attempt, wait_exponential

from .models import ActivitySummary, ActivityType

logger = logging.getLogger(__name__)


class GarminCNClient:
    """Garmin Connect 国内版客户端"""

    SSO_BASE = "https://sso.garmin.cn/sso"
    CONNECT_BASE = "https://connect.garmin.cn"
    API_BASE = "https://connectapi.garmin.cn"

    # Garmin Connect Mobile API 使用的 consumer key
    CONSUMER_KEY = "garmin-console-cn"
    CONSUMER_SECRET = ""

    def __init__(
        self,
        username: str,
        password: str,
        download_dir: str = "./downloads",
        timeout: int = 30,
    ):
        self.username = username
        self.password = password
        self.download_dir = download_dir
        self.timeout = timeout

        # 使用 cloudscraper 应对可能的 Cloudflare 防护
        self.session = cloudscraper.create_scraper(
            browser={
                "browser": "chrome",
                "platform": "windows",
                "mobile": False,
            }
        )
        self.session.headers.update(
            {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36",
                "Accept": "application/json, text/plain, */*",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                "Origin": self.CONNECT_BASE,
            }
        )

        self._authenticated = False
        os.makedirs(self.download_dir, exist_ok=True)

    # ── 认证流程 ─────────────────────────────────────────────

    def authenticate(self) -> bool:
        """执行 SSO 登录认证流程

        流程：
        1. 获取 SSO ticket（通过用户名密码）
        2. 用 ticket 交换 service ticket (ST)
        3. 用 ST 登录 connect.garmin.cn
        4. 获取 OAuth2 token
        """
        logger.info("正在登录 Garmin Connect CN...")

        try:
            # Step 1: 尝试直接使用 API 登录获取 OAuth token
            token_data = self._get_oauth_token()
            if token_data:
                self.session.headers.update(
                    {"Authorization": f"Bearer {token_data['access_token']}"}
                )
                # 同时需要 DI-Backend cookie
                self._set_connect_cookie(token_data)
                self._authenticated = True
                logger.info("Garmin Connect CN 登录成功")
                return True
        except Exception as e:
            logger.warning(f"OAuth 直接登录失败: {e}，尝试 SSO 流程...")

        try:
            # Step 2: SSO 登录流程
            self._sso_login()
            self._authenticated = True
            logger.info("Garmin Connect CN SSO 登录成功")
            return True
        except Exception as e:
            logger.error(f"Garmin Connect CN 登录失败: {e}")
            return False

    def _get_oauth_token(self) -> Optional[dict]:
        """通过 Garmin 的 OAuth 端点获取 token"""
        resp = self.session.post(
            f"{self.SSO_BASE}/signin",
            json={
                "username": self.username,
                "password": self.password,
                "embed": "true",
                "rememberMe": "true",
            },
            params={
                "service": self.CONNECT_BASE,
                "clientId": "GarminConnect",
                "redirectAfterAccountLoginUrl": f"{self.CONNECT_BASE}/modern",
                "redirectAfterAccountCreationUrl": f"{self.CONNECT_BASE}/modern",
                "consumeServiceTicket": "false",
                "id": "gauth-widget",
                "embedWidget": "true",
                "cssUrl": "https://static.garmincdn.com/com.garmin.connect/ui/css/gauth-custom-v1.2-min.css",
                "source": f"{self.CONNECT_BASE}/modern",
                "gauthHost": self.SSO_BASE,
            },
            timeout=self.timeout,
        )

        if resp.status_code != 200:
            logger.error(f"SSO 登录返回 {resp.status_code}: {resp.text[:500]}")
            return None

        data = resp.json()
        if "ticket" in data:
            # 用 ticket 换取 service ticket
            return self._exchange_ticket(data["ticket"])

        return None

    def _exchange_ticket(self, ticket: str) -> Optional[dict]:
        """用登录 ticket 换取 service ticket，再获取 OAuth2 token"""
        # Step 1: 获取 service ticket
        st_resp = self.session.get(
            f"{self.SSO_BASE}/embed/ticket",
            params={"ticket": ticket},
            timeout=self.timeout,
        )
        if st_resp.status_code != 200:
            return None

        match = re.search(r'response_url\s*=\s*"(https?://[^"]+)"', st_resp.text)
        if not match:
            return None

        response_url = match.group(1)
        logger.info(f"获取到 service ticket URL")

        # 访问 service ticket URL 设置 cookie
        self.session.get(response_url, timeout=self.timeout)

        # Step 2: 用 Garmin Connect 的 consumer key 交换 OAuth token
        oauth_resp = self.session.post(
            f"{self.API_BASE}/oauth-service/oauth/exchange",
            json={"key": self.CONSUMER_KEY},
            timeout=self.timeout,
        )

        if oauth_resp.status_code == 200:
            return oauth_resp.json()

        return None

    def _sso_login(self):
        """备用的 SSO 登录流程"""
        # 获取 CSRF token
        signin_page = self.session.get(
            f"{self.SSO_BASE}/signin",
            params={
                "service": self.CONNECT_BASE,
                "clientId": "GarminConnect",
                "consumeServiceTicket": "false",
                "gauthHost": self.SSO_BASE,
            },
            timeout=self.timeout,
        )

        csrf_match = re.search(
            r'name="_csrf"\s+value="([^"]+)"', signin_page.text
        )
        csrf_token = csrf_match.group(1) if csrf_match else ""

        # 提交登录表单
        login_resp = self.session.post(
            f"{self.SSO_BASE}/signin",
            data={
                "username": self.username,
                "password": self.password,
                "_csrf": csrf_token,
                "embed": "true",
            },
            params={
                "service": self.CONNECT_BASE,
                "clientId": "GarminConnect",
                "consumeServiceTicket": "false",
                "gauthHost": self.SSO_BASE,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=self.timeout,
        )

        if login_resp.status_code != 200:
            raise Exception(f"SSO 登录失败: HTTP {login_resp.status_code}")

        self._set_connect_cookie({})

    def _set_connect_cookie(self, token_data: dict):
        """确保 connect.garmin.cn 域名的登录态"""
        try:
            self.session.get(
                f"{self.CONNECT_BASE}/modern",
                timeout=self.timeout,
            )
        except Exception:
            pass

    # ── 活动数据获取 ──────────────────────────────────────────

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(min=2, max=10))
    def get_activities(
        self,
        days_back: int = 30,
        activity_types: Optional[list[str]] = None,
    ) -> list[ActivitySummary]:
        """获取活动列表

        Args:
            days_back: 同步最近多少天，0 表示不限
            activity_types: 过滤活动类型
        """
        if not self._authenticated:
            self.authenticate()

        limit = 100
        start = 0
        all_activities = []

        while True:
            params = {
                "start": start,
                "limit": limit,
            }

            resp = self.session.get(
                f"{self.API_BASE}/activitylist-service/activities/search/activities",
                params=params,
                timeout=self.timeout,
            )
            resp.raise_for_status()

            activities = resp.json()
            if not activities:
                break

            for item in activities:
                summary = self._parse_activity(item)
                if summary is None:
                    continue

                # 日期过滤
                if days_back > 0:
                    cutoff = datetime.now() - timedelta(days=days_back)
                    if summary.start_time < cutoff:
                        # 列表是按时间倒序的，遇到超出范围的直接结束
                        return all_activities

                # 类型过滤
                if activity_types:
                    target_types = [ActivityType(t) for t in activity_types]
                    if summary.activity_type not in target_types:
                        continue

                all_activities.append(summary)

            start += limit

        return all_activities

    def _parse_activity(self, raw: dict) -> Optional[ActivitySummary]:
        """解析 API 返回的活动数据"""
        try:
            activity_id = str(raw.get("activityId", raw.get("id", "")))
            if not activity_id:
                return None

            name = raw.get("activityName", raw.get("name", "未命名活动"))
            garmin_type = raw.get("activityType", {}).get("typeKey", "other")
            activity_type = ActivityType.from_garmin(garmin_type)

            # 解析开始时间
            start_gmt = raw.get("startTimeGMT", raw.get("startTimeLocal"))
            if isinstance(start_gmt, str):
                start_time = datetime.fromisoformat(start_gmt.replace("Z", "+00:00"))
            else:
                start_time = datetime.fromtimestamp(start_gmt / 1000)

            duration = float(raw.get("duration", 0))
            distance = float(raw.get("distance", 0)) * 1000  # Garmin 返回 km

            return ActivitySummary(
                activity_id=activity_id,
                name=name,
                activity_type=activity_type,
                start_time=start_time,
                duration_seconds=duration,
                distance_meters=distance,
                elevation_gain_meters=float(raw.get("elevationGain", 0)),
                avg_heart_rate=raw.get("averageHR"),
                max_heart_rate=raw.get("maxHR"),
                calories=float(raw.get("calories", 0)),
                description=raw.get("description", ""),
            )
        except Exception as e:
            logger.warning(f"解析活动数据失败: {e}, raw keys: {list(raw.keys())[:10]}")
            return None

    # ── 活动详情与文件下载 ────────────────────────────────────

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(min=2, max=10))
    def get_activity_details(self, activity_id: str) -> Optional[dict]:
        """获取活动详细信息（含心率、配速等）"""
        if not self._authenticated:
            self.authenticate()

        resp = self.session.get(
            f"{self.API_BASE}/activity-service/activity/{activity_id}",
            timeout=self.timeout,
        )
        resp.raise_for_status()
        return resp.json()

    def download_activity_file(
        self,
        activity_id: str,
        file_format: str = "gpx",
    ) -> Optional[str]:
        """下载活动原始文件（FIT/GPX/TCX）

        Args:
            activity_id: Garmin 活动 ID
            file_format: 文件格式 - fit, gpx, tcx

        Returns:
            下载文件的本地路径，失败返回 None
        """
        if not self._authenticated:
            self.authenticate()

        export_map = {
            "fit": "fit",
            "gpx": "gpx",
            "tcx": "tcx",
        }
        export_format = export_map.get(file_format, "gpx")

        try:
            resp = self.session.get(
                f"{self.CONNECT_BASE}/modern/proxy/download-service/files/{export_format}/activity/{activity_id}",
                timeout=60,
                stream=True,
            )
            resp.raise_for_status()

            file_path = os.path.join(
                self.download_dir,
                f"activity_{activity_id}.{export_format}",
            )

            with open(file_path, "wb") as f:
                for chunk in resp.iter_content(chunk_size=8192):
                    f.write(chunk)

            file_size = os.path.getsize(file_path)
            if file_size < 500:
                logger.warning(f"下载文件过小 ({file_size} bytes)，可能无效")
                os.remove(file_path)
                return None

            logger.info(
                f"下载完成: {file_path} ({file_size / 1024:.1f} KB)"
            )
            return file_path

        except requests.exceptions.HTTPError as e:
            if e.response is not None and e.response.status_code == 404:
                logger.warning(f"活动 {activity_id} 无 {export_format} 文件，尝试其他格式")
                return None
            raise
        except Exception as e:
            logger.error(f"下载活动文件失败 [{activity_id}]: {e}")
            return None

    def download_with_fallback(self, activity_id: str) -> Optional[str]:
        """尝试按优先级下载：GPX → TCX → FIT"""
        for fmt in ("gpx", "tcx", "fit"):
            path = self.download_activity_file(activity_id, fmt)
            if path:
                return path
        return None
