from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass

KEYCHAIN_SERVICE = "WebTopologyResearch.Qwen"
KEYCHAIN_ACCOUNT = "DASHSCOPE_API_KEY"
DEFAULT_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
DEFAULT_MODEL = "qwen3-vl-plus"


@dataclass
class Credentials:
    base_url: str
    api_key: str
    model: str
    source: str


def from_env() -> Credentials | None:
    key = os.environ.get("OPENAI_API_KEY") or os.environ.get("DASHSCOPE_API_KEY")
    if not key:
        return None
    return Credentials(
        base_url=os.environ.get("OPENAI_BASE_URL") or DEFAULT_BASE_URL,
        api_key=key,
        model=os.environ.get("OPENAI_MODEL") or DEFAULT_MODEL,
        source="env",
    )


def from_keychain() -> Credentials | None:
    """只读本机钥匙串；不打印、不缓存、不写入文件或日志。"""
    try:
        res = subprocess.run(
            ["/usr/bin/security", "find-generic-password", "-s", KEYCHAIN_SERVICE,
             "-a", KEYCHAIN_ACCOUNT, "-w"],
            capture_output=True, timeout=30, stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if res.returncode:
        return None
    value = res.stdout.strip()
    if not re.fullmatch(rb"[!-~]{8,512}", value):
        return None
    return Credentials(
        base_url=DEFAULT_BASE_URL,
        api_key=value.decode("ascii"),
        model=os.environ.get("OPENAI_MODEL") or DEFAULT_MODEL,
        source="keychain",
    )


def resolve() -> Credentials | None:
    return from_env() or from_keychain()
