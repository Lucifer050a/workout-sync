"""主入口

用法:
    python main.py                    # 单次同步
    python main.py --days 7           # 同步最近 7 天
    python main.py --daemon           # 守护模式，每 2 小时同步一次
    python main.py --config my.yaml   # 使用自定义配置

首次使用需要设置 Strava API 凭证，参见 README.md
"""

import logging
import os
import sys
import time
from pathlib import Path

import click
import yaml
from dotenv import load_dotenv
from rich.console import Console
from rich.logging import RichHandler
from rich.panel import Panel
from rich.table import Table

# 加载环境变量
load_dotenv()

# 将 src 加入路径
sys.path.insert(0, str(Path(__file__).parent))

from src.garmin_cn_client import GarminCNClient
from src.strava_client import StravaClient
from src.sync_service import SyncService

console = Console()


def setup_logging(verbose: bool = False):
    """配置日志"""
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(message)s",
        datefmt="[%X]",
        handlers=[RichHandler(console=console, rich_tracebacks=True)],
    )
    # 降低第三方库日志级别
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("cloudscraper").setLevel(logging.WARNING)


def load_config(config_path: str = "config.yaml") -> dict:
    """加载配置文件"""
    if os.path.exists(config_path):
        with open(config_path, "r", encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    return {}


def merge_env_config(config: dict) -> dict:
    """用环境变量覆盖配置"""
    env = os.environ

    # Garmin CN
    if env.get("GARMIN_CN_USERNAME"):
        config.setdefault("garmin_cn", {})
    if env.get("SYNC_DAYS_BACK"):
        config.setdefault("sync", {})["days_back"] = int(env["SYNC_DAYS_BACK"])
    if env.get("SYNC_ACTIVITY_TYPES"):
        config.setdefault("sync", {})["activity_types"] = env["SYNC_ACTIVITY_TYPES"].split(",")

    return config


def check_config(config: dict) -> list[str]:
    """检查必要配置是否齐全，返回缺失项列表"""
    missing = []

    if not os.environ.get("GARMIN_CN_USERNAME"):
        missing.append("GARMIN_CN_USERNAME（.env 文件）")
    if not os.environ.get("GARMIN_CN_PASSWORD"):
        missing.append("GARMIN_CN_PASSWORD（.env 文件）")
    if not os.environ.get("STRAVA_CLIENT_ID"):
        missing.append("STRAVA_CLIENT_ID（.env 文件）")
    if not os.environ.get("STRAVA_CLIENT_SECRET"):
        missing.append("STRAVA_CLIENT_SECRET（.env 文件）")
    if not os.environ.get("STRAVA_REFRESH_TOKEN"):
        missing.append("STRAVA_REFRESH_TOKEN（.env 文件）")

    return missing


def create_clients(config: dict):
    """创建服务客户端"""
    strava = StravaClient(
        client_id=os.environ["STRAVA_CLIENT_ID"],
        client_secret=os.environ["STRAVA_CLIENT_SECRET"],
        refresh_token=os.environ["STRAVA_REFRESH_TOKEN"],
    )

    garmin_cn = GarminCNClient(
        username=os.environ["GARMIN_CN_USERNAME"],
        password=os.environ["GARMIN_CN_PASSWORD"],
        download_dir=config.get("garmin_cn", {}).get("download_dir", "./downloads"),
        timeout=config.get("garmin_cn", {}).get("timeout", 30),
    )

    return SyncService(
        garmin_client=garmin_cn,
        strava_client=strava,
        config=config,
    )


def show_banner():
    """显示启动横幅"""
    console.print(
        Panel.fit(
            "[bold yellow]Garmin Connect CN → Strava[/bold yellow]\n"
            "[dim]国内版 Garmin 运动记录同步到 Strava[/dim]",
            border_style="yellow",
        )
    )


@click.command()
@click.option("--days", "-d", type=int, default=None, help="同步最近多少天（覆盖配置文件）")
@click.option("--config", "-c", "config_path", default="config.yaml", help="配置文件路径")
@click.option("--verbose", "-v", is_flag=True, help="详细日志输出")
@click.option("--daemon", is_flag=True, help="守护模式（每 2 小时同步一次）")
@click.option("--dry-run", is_flag=True, help="仅获取活动列表，不实际同步")
def main(days, config_path, verbose, daemon, dry_run):
    """Garmin Connect CN → Strava 运动记录同步工具"""
    setup_logging(verbose)
    logger = logging.getLogger(__name__)

    show_banner()

    # 检查配置
    missing = check_config({})
    if missing:
        console.print("\n[bold red]❌ 缺少必要配置:[/bold red]")
        for m in missing:
            console.print(f"  • {m}")
        console.print(
            "\n[yellow]请复制 .env.example 为 .env 并填写相应信息[/yellow]"
        )
        console.print(
            "[dim]参见 README.md 获取 Strava API 凭证申请指南[/dim]"
        )
        sys.exit(1)

    # 加载配置
    config = load_config(config_path)
    config = merge_env_config(config)

    if days is not None:
        config.setdefault("sync", {})["days_back"] = days

    try:
        service = create_clients(config)

        if dry_run:
            console.print("\n[bold cyan]🔍 试运行模式 - 仅获取活动列表[/bold cyan]\n")
            if not service.garmin.authenticate():
                console.print("[red]❌ Garmin CN 登录失败[/red]")
                sys.exit(1)

            activities = service.garmin.get_activities(
                days_back=config.get("sync", {}).get("days_back", 30),
                activity_types=config.get("sync", {}).get("activity_types"),
            )

            table = Table(title="Garmin Connect CN 活动列表")
            table.add_column("日期", style="cyan")
            table.add_column("名称", style="white")
            table.add_column("类型", style="green")
            table.add_column("距离 (km)", justify="right")
            table.add_column("时长", justify="right")
            table.add_column("爬升 (m)", justify="right")

            for a in activities:
                table.add_row(
                    a.start_time.strftime("%Y-%m-%d %H:%M"),
                    a.name[:30],
                    a.activity_type.value,
                    str(a.distance_km),
                    a.duration_str,
                    str(round(a.elevation_gain_meters)),
                )

            console.print(table)
            console.print(f"\n共 [bold]{len(activities)}[/bold] 条活动")
            return

        if daemon:
            console.print("[bold green]🔄 守护模式启动（每 2 小时同步一次）[/bold green]")
            console.print("[dim]按 Ctrl+C 停止[/dim]\n")
            while True:
                try:
                    service.sync()
                except Exception as e:
                    logger.error(f"同步异常: {e}")
                time.sleep(7200)  # 2 小时
        else:
            service.sync()

    except KeyboardInterrupt:
        console.print("\n[yellow]⏹ 用户中断[/yellow]")
        sys.exit(0)
    except Exception as e:
        logger.exception(f"运行异常: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
