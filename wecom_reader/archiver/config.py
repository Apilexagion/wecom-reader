"""Configuration and taxonomy for the attachment-analysis & raw-data archive."""

import os
from datetime import datetime, timezone, timedelta

# Default archive root (auto-created if missing). Override via WECOM_ARCHIVE_ROOT.
DEFAULT_ARCHIVE_ROOT = os.path.join(os.path.expanduser("~"), "wecom_archive_raw")

# Full-data directory name (holds all raw data ever archived).
FULL_ARCHIVE_NAME = "wecom_conversation_archive"

# Incremental directory suffix template: <time1>_to_<time2>_archive
INCREMENTAL_TEMPLATE = "{time1}_to_{time2}_archive"

SCHEMA_VERSION = "1.0"
CST = timezone(timedelta(hours=8))

# Business categories tailored to decoration / e-sports venue projects.
# Semantic analysis picks zero or one primary category plus free tags.
BUSINESS_CATEGORIES = [
    "设计图纸",        # 平面图/效果图/施工图/立面图/天花图/色卡/材质图
    "报价与结算",      # 报价单/清单/结算单/预算/签证单/付款
    "合同与协议",      # 合同/协议/签字件/盖章件
    "施工记录",        # 水印现场照片/施工进度/施工日志
    "材料与样品",      # 材料单/下单/色板/产品图/样品
    "沟通与协调",      # 聊天截图/通知/安排/群公告
    "验收与问题",      # 验收/整改/问题反馈/质检
    "证照与资质",      # 营业执照/资质/身份证/签证资料
    "其他",
]

# Project flow stages (for progress inference / dashboard alignment).
FLOW_STAGES = [
    "接洽", "量房", "方案设计", "效果图", "施工图", "报价",
    "合同签订", "材料下单", "进场施工", "中期施工", "收尾",
    "竣工验收", "售后",
]

# Document version slots (for per-project media filing, e.g. 平面图第一版).
DOC_SLOT_PATTERNS = [
    "平面图", "效果图", "施工图", "天花图", "立面图", "报价单",
    "结算单", "清单", "合同", "签证单", "现场照片", "色卡",
]


def archive_root() -> str:
    return os.environ.get("WECOM_ARCHIVE_ROOT", DEFAULT_ARCHIVE_ROOT)


def full_archive_dir(root: str | None = None) -> str:
    return os.path.join(root or archive_root(), FULL_ARCHIVE_NAME)


def incremental_dir_name(time1: datetime, time2: datetime) -> str:
    """Build <time1>_to_<time2>_archive using CST timestamps (SMB-safe)."""
    return INCREMENTAL_TEMPLATE.format(
        time1=time1.astimezone(CST).strftime("%Y%m%d_%H%M%S"),
        time2=time2.astimezone(CST).strftime("%Y%m%d_%H%M%S"),
    )


def now_iso() -> str:
    return datetime.now(CST).isoformat(timespec="seconds")


def ts_to_iso(ts: int | float | None) -> str:
    if not ts:
        return ""
    try:
        return datetime.fromtimestamp(float(ts), CST).isoformat(timespec="seconds")
    except (ValueError, OSError, OverflowError):
        return ""


def safe_slug(text: str, max_len: int = 60) -> str:
    """Filesystem-safe project slug from conversation name."""
    import re
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(text or "")).strip(" .")
    cleaned = re.sub(r"\s+", "_", cleaned)
    return (cleaned or "unknown_project")[:max_len]
