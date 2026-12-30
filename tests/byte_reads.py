"""Install the Wiki read probes for the lifetime of a pytest patch."""

import os
from pathlib import Path

from scripts.wiki_byte_reads import byte_read_hooks


def observe_byte_reads(monkeypatch, *, before=None, after=None):
    open_file, open_descriptor = byte_read_hooks(before=before, after=after)
    monkeypatch.setattr(Path, "open", open_file)
    monkeypatch.setattr(os, "fdopen", open_descriptor)
