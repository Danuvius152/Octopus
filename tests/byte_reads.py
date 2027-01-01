"""Install the Wiki read probes for the lifetime of a pytest patch."""

import os
from pathlib import Path

from scripts.wiki_byte_reads import byte_read_hooks
from server.wiki import store


def observe_byte_reads(monkeypatch, *, before=None, after=None):
    open_file, open_descriptor, check_file = byte_read_hooks(before=before, after=after)
    monkeypatch.setattr(store, "check_public_file", check_file)
    monkeypatch.setattr(Path, "open", open_file)
    monkeypatch.setattr(os, "fdopen", open_descriptor)
