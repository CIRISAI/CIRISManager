"""ciris-manager-client admin prune-images."""

from argparse import Namespace
from unittest.mock import Mock

from ciris_manager_client.commands.admin import AdminCommands
from ciris_manager_client.protocols import EXIT_ERROR, EXIT_SUCCESS


def _ctx(result):
    ctx = Mock()
    ctx.output_format = "table"
    ctx.quiet = False
    ctx.verbose = False
    ctx.client.cleanup_images = Mock(return_value=result)
    return ctx


def test_dry_run_by_default(capsys):
    ctx = _ctx(
        {"dry_run": True, "servers": {"main": {"removed_count": 1, "removed_tags": ["a:1"]}}}
    )
    rc = AdminCommands.prune_images(ctx, Namespace(server_id="main", apply=False))
    assert rc == EXIT_SUCCESS
    ctx.client.cleanup_images.assert_called_once_with(server_id="main", dry_run=True)
    out = capsys.readouterr().out
    assert "Would remove 1" in out and "a:1" in out and "--apply" in out


def test_apply_removes(capsys):
    ctx = _ctx({"dry_run": False, "servers": {"main": {"removed_count": 2, "removed_tags": []}}})
    rc = AdminCommands.prune_images(ctx, Namespace(server_id=None, apply=True))
    assert rc == EXIT_SUCCESS
    ctx.client.cleanup_images.assert_called_once_with(server_id=None, dry_run=False)
    assert "Removed 2" in capsys.readouterr().out


def test_server_error_is_nonzero():
    ctx = _ctx({"dry_run": True, "servers": {"scout2": {"error": "TLS handshake failed"}}})
    assert AdminCommands.prune_images(ctx, Namespace(server_id="scout2", apply=False)) == EXIT_ERROR
