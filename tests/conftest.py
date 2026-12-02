import asyncio
import tempfile
from pathlib import Path

import pytest

import kiri_core

from .helpers import ROOT


@pytest.fixture
def config_dir():
    with tempfile.TemporaryDirectory(
            prefix=".kiri-test-", dir=ROOT) as folder:
        yield Path(folder)


@pytest.fixture(params=["asyncio", "uvloop"])
def run_loop(request):
    if request.param == "uvloop":
        if kiri_core.uvloop is None:
            pytest.skip("未安装可选的 uvloop")
        return kiri_core._run
    return asyncio.run
