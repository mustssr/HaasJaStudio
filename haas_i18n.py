# -*- coding: utf-8 -*-
"""界面语言：按 Windows 显示语言自动选择中文或英文（可用环境变量 HAAS_LANG=zh/en 强制测试）。"""
import ctypes
import os

LANG = "zh"


def _detect_lang():
    override = (os.environ.get("HAAS_LANG") or "").strip().lower()
    if override.startswith("zh"):
        return "zh"
    if override.startswith("en"):
        return "en"
    if os.name == "nt":
        try:
            # 用户界面显示语言（Windows 设置 → 时间和语言 → 语言）
            langid = ctypes.windll.kernel32.GetUserDefaultUILanguage()
            primary = langid & 0x3FF
            if primary == 0x04:  # LANG_CHINESE（简繁均使用中文界面）
                return "zh"
            return "en"
        except Exception:
            pass
    env_locale = (os.environ.get("LANG") or os.environ.get("LC_ALL") or "").lower()
    if env_locale.startswith("zh"):
        return "zh"
    return "en" if env_locale else "zh"


LANG = _detect_lang()
IS_ZH = (LANG == "zh")


def T(zh, en):
    """中文系统返回中文文案，其他系统返回英文文案。"""
    return zh if IS_ZH else en