import pytest

from devtools.v2_lab.backend import CASES
from devtools.v2_lab.runner import run


@pytest.mark.parametrize("case", CASES)
async def test_lab(case):
    report = {}
    await run(case, report)
    assert report["passed"]
