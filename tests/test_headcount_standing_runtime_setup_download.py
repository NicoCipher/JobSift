"""The actual one-time archive downloader never buffers beyond the bound."""
import os
import sys

import pytest

from job_scout.headcount_standing_runtime_setup import _read_bounded_output
from job_scout.index_journal_genesis import GenesisHeld


def test_exact_stdout_only():
    assert _read_bounded_output([sys.executable,'-c','import os; os.write(1,b"abc"); os.write(2,b"ignored"*1000)'],
                                env=os.environ.copy(),expected=3,timeout=2)==b'abc'


@pytest.mark.parametrize('script',['import os; os.write(1,b"oversize"*10000)', 'import time; time.sleep(5)'])
def test_overrun_or_timeout_holds(script):
    with pytest.raises(GenesisHeld):
        _read_bounded_output([sys.executable,'-c',script],env=os.environ.copy(),expected=3,timeout=.25)
