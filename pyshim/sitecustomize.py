"""让 pip 在受限文件沙箱下可用。

沙箱进程创建 0o700 目录后自身无法再访问（用户 SID 为 deny-only），
因此把 tempfile.mkdtemp 换成使用默认权限的目录。
"""

from __future__ import annotations

import os
import random
import string
import tempfile

_ALPHABET = string.ascii_lowercase + string.digits


def _mkdtemp(suffix: str | None = None, prefix: str | None = None, dir: str | None = None) -> str:
    base = dir or tempfile.gettempdir()
    stem = prefix or "tmp"
    tail = suffix or ""
    for _ in range(10_000):
        candidate = os.path.join(base, stem + "".join(random.choices(_ALPHABET, k=8)) + tail)
        try:
            os.mkdir(candidate)
        except FileExistsError:
            continue
        return candidate
    raise FileExistsError("无法创建临时目录")


tempfile.mkdtemp = _mkdtemp
tempfile._mkdtemp = _mkdtemp  # type: ignore[attr-defined]
