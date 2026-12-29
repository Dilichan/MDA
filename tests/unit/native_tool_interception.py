"""Redirect test tools at current owned and legacy Popen argument boundaries.

The actual process, pipes and production ownership remain real. The Popen
class and its native _execute_child contract retain their exact identity.
This helper allocates no resources and introduces no cleanup owner.
"""
from __future__ import annotations

import subprocess
import threading


def redirect_native_tool(monkeypatch, api, translate, record):
    original_init = subprocess.Popen.__init__
    original_owned = getattr(api, "popen_owned", None)
    entered = threading.local()

    def initialize(child, arguments, *args, **kwargs):
        replacement = None if getattr(entered, "owned", False) else translate(arguments)
        original_init(child, arguments if replacement is None else replacement, *args, **kwargs)
        if replacement is not None:
            record(arguments, child)

    def owned(arguments, *args, **kwargs):
        replacement = translate(arguments)
        entered.owned = True
        try:
            child = original_owned(arguments if replacement is None else replacement, *args, **kwargs)
        finally:
            entered.owned = False
        if replacement is not None:
            record(arguments, child)
        return child

    # The current atomic factory can bypass Popen's constructor. Translate
    # before invoking that factory; leave the native Job contract untouched.
    if original_owned is not None:
        monkeypatch.setattr(api, "popen_owned", owned)
    # Keep the class itself: a newly imported atomic Popen subclass must not
    # retain a temporary spy base after this test's monkeypatch is restored.
    monkeypatch.setattr(subprocess.Popen, "__init__", initialize)
