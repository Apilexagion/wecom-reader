"""Attachment analysis & raw-data archive for WeCom chat history.

Two-stage pipeline:
  1. collect()       - deterministic host-side extraction (DB + originals + context)
  2. apply_analysis()- semantic merge from WorkBuddy/cloud model (content + labels)

Archive root: configurable via WECOM_ARCHIVE_ROOT (default: ~/wecom_archive_raw)
  - wecom_conversation_archive/      full raw data
  - <time1>_to_<time2>_archive/      per-increment new-only data
"""

from . import apply, collector, config, media, store

__all__ = ["apply", "collector", "config", "media", "store"]
