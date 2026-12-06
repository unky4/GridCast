"""Slim containers do not ship Git; training still records source file hashes."""

from gridcast.modeling.train import checkout_sha


def test_checkout_sha_without_git(monkeypatch):
    monkeypatch.setattr("gridcast.modeling.train.shutil.which", lambda name: None)
    assert checkout_sha() is None
