"""`config update` recreates the container unless told to save only."""

from argparse import Namespace
from unittest.mock import Mock

import pytest

from ciris_manager_client.commands.config import ConfigCommands


@pytest.mark.parametrize("no_restart, restart", [(False, True), (True, False)])
def test_no_restart_saves_without_recreating(no_restart, restart, capsys):
    ctx = Mock(quiet=True, verbose=False, output_format="table")
    ctx.client.update_agent_config.return_value = {"status": "updated"}
    args = Namespace(
        agent_id="datum",
        env=["CIRIS_TEMPLATE=datum"],
        from_file=None,
        no_restart=no_restart,
        occurrence_id=None,
        server_id="main",
    )
    assert ConfigCommands.update(ctx, args) == 0
    sent = ctx.client.update_agent_config.call_args.args[1]
    assert sent == {"environment": {"CIRIS_TEMPLATE": "datum"}, "restart": restart}
    assert ("not touched" in capsys.readouterr().out) is no_restart
