import os
import subprocess
import sys
from uuid import uuid4

import pytest


@pytest.mark.skipif(os.name != "nt", reason="Windows session objects")
def test_duplicate_signals_the_running_instance(monkeypatch):
    from rgbctl import instance

    name = instance._NAME + f".Test.{uuid4()}"
    monkeypatch.setattr(instance, "_NAME", name)
    child = f"""
from rgbctl import instance
instance._NAME = {name!r}
with instance.WindowsInstance() as other:
    assert not other.primary
    other.request_show()
"""
    with instance.WindowsInstance() as primary:
        assert primary.primary
        assert not primary.take_show_request()
        subprocess.run([sys.executable, "-c", child], check=True, timeout=10)
        assert primary.take_show_request()
        assert not primary.take_show_request()

    with instance.WindowsInstance() as after_exit:
        assert after_exit.primary
