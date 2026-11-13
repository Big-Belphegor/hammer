"""共享 fixture。"""

from __future__ import annotations

import shutil
import uuid
from pathlib import Path
from typing import Iterator

import pytest


@pytest.fixture
def config_dir() -> Iterator[Path]:
    """工作区内的临时目录，避免 pytest 默认 0o700 临时目录在沙箱下不可访问。"""
    base = Path(__file__).resolve().parent / "_tmp"
    base.mkdir(parents=True, exist_ok=True)
    directory = base / uuid.uuid4().hex
    directory.mkdir()
    try:
        yield directory
    finally:
        shutil.rmtree(directory, ignore_errors=True)
