"""
Test enhanced settings functionality for agent configuration.
"""

import pytest
from unittest.mock import Mock, AsyncMock, patch
import yaml
from fastapi.testclient import TestClient

from ciris_manager.api.routes import create_routes
from ciris_manager.utils.compose_command import reset_compose_command_cache


@pytest.fixture(autouse=True)
def mock_compose_command():
    """Mock compose command detection to avoid timeout in CI."""
    reset_compose_command_cache()
    with patch(
        "ciris_manager.utils.compose_command.get_compose_command",
        return_value=["docker-compose"],
    ):
        yield
    reset_compose_command_cache()


class TestEnhancedSettings:
    """Test suite for enhanced agent settings functionality."""

    @pytest.fixture
    def mock_manager(self):
        """Create a mock manager instance."""
        from ciris_manager.agent_registry import RegisteredAgent

        manager = Mock()
        manager.config = Mock()
        manager.config.manager = Mock()
        manager.config.manager.templates_directory = "/tmp/test_templates"
        manager.template_verifier = Mock()
        manager.template_verifier.list_pre_approved_templates = Mock(return_value={})

        # Create mock agent for registry lookups
        mock_agent = RegisteredAgent(
            agent_id="test-agent",
            name="Test Agent",
            port=8001,
            template="test",
            compose_file="/path/to/compose.yml",
            server_id="main",
        )

        manager.agent_registry = Mock()
        manager.agent_registry.get_agent = Mock(return_value=mock_agent)
        manager.agent_registry.get_agents_by_agent_id = Mock(return_value=[mock_agent])

        manager.create_agent = AsyncMock(
            return_value={
                "agent_id": "test-agent",
                "container": "ciris-test-agent",
                "port": 8001,
                "api_endpoint": "http://localhost:8001",
                "status": "running",
            }
        )
        return manager

    @pytest.fixture
    def mock_auth(self):
        """Mock authentication dependency."""

        def override_get_current_user():
            return {"id": "test-user-id", "email": "test@example.com", "name": "Test User"}

        return override_get_current_user

    @pytest.fixture
    def app(self, mock_manager, mock_auth):
        """Create a FastAPI app with routes."""
        from fastapi import FastAPI
        from ciris_manager.api.routes.dependencies import _get_auth_dependency_runtime

        app = FastAPI()
        app.state.manager = mock_manager
        app.dependency_overrides[_get_auth_dependency_runtime] = mock_auth

        router = create_routes(mock_manager)
        app.include_router(router, prefix="/manager/v1")
        return app

    @pytest.fixture
    def client(self, app):
        """Create a test client."""
        return TestClient(app)

    def test_get_agent_config_success(self, client):
        """Test successfully getting agent configuration."""
        compose_data = {
            "services": {
                "test-agent": {
                    "environment": {
                        "DISCORD_BOT_TOKEN": "test-token",
                        "DISCORD_CHANNEL_IDS": "123,456,789",
                        "WA_USER_IDS": "user1,user2",
                        "OPENAI_API_KEY": "sk-test",
                        "CIRIS_MOCK_LLM": "true",
                    }
                }
            }
        }

        # Create an async mock for aiofiles.open
        mock_file = AsyncMock()
        mock_file.read = AsyncMock(return_value=yaml.dump(compose_data))
        mock_file.__aenter__ = AsyncMock(return_value=mock_file)
        mock_file.__aexit__ = AsyncMock(return_value=None)

        with patch("aiofiles.open", return_value=mock_file):
            with patch("pathlib.Path.exists", return_value=True):
                response = client.get("/manager/v1/agents/test-agent/config")

        assert response.status_code == 200
        data = response.json()
        assert data["agent_id"] == "test-agent"
        assert "DISCORD_BOT_TOKEN" in data["environment"]
        assert data["environment"]["DISCORD_CHANNEL_IDS"] == "123,456,789"

    def test_get_agent_config_not_found(self, client):
        """Test getting config for non-existent agent."""
        with patch("pathlib.Path.exists", return_value=False):
            response = client.get("/manager/v1/agents/nonexistent/config")

        assert response.status_code == 404
        assert "not found" in response.json()["detail"].lower()

    def test_update_agent_config_discord_adapter(self, client):
        """Test updating agent config to enable Discord adapter."""
        compose_data = {
            "services": {
                "test-agent": {"environment": {"CIRIS_ADAPTER": "api", "CIRIS_MOCK_LLM": "false"}}
            }
        }

        config_update = {
            "environment": {
                "CIRIS_ENABLE_DISCORD": "true",
                "DISCORD_BOT_TOKEN": "new-token",
                "DISCORD_CHANNEL_IDS": "111,222,333",
            }
        }

        yaml_content = yaml.dump(compose_data)
        call_count = [0]

        # Mock async file operations
        # Note: side_effect expects a sync function, not async
        def mock_aiofiles_open(path, mode="r", *args, **kwargs):
            call_count[0] += 1
            mock_file = AsyncMock()
            if mode == "r" or call_count[0] == 1:
                # Reading the compose file
                mock_file.read = AsyncMock(return_value=yaml_content)
            else:
                # Writing the compose file
                mock_file.write = AsyncMock()
            mock_file.__aenter__ = AsyncMock(return_value=mock_file)
            mock_file.__aexit__ = AsyncMock(return_value=None)
            return mock_file

        with patch("aiofiles.open", side_effect=mock_aiofiles_open):
            with patch("pathlib.Path.exists", return_value=True):
                with patch("asyncio.create_subprocess_exec") as mock_subprocess:
                    mock_proc = AsyncMock()
                    mock_proc.communicate = AsyncMock(return_value=(b"", b""))
                    mock_proc.returncode = 0
                    mock_subprocess.return_value = mock_proc

                    response = client.patch(
                        "/manager/v1/agents/test-agent/config", json=config_update
                    )

        assert response.status_code == 200
        assert response.json()["status"] == "updated"

    def test_wa_review_required_for_tier_4_agent(self, client, mock_manager):
        """Test that WA review is required for Tier 4 agents."""
        template_data = {
            "name": "Echo",
            "description": "Echo moderation agent",
            "stewardship": {"stewardship_tier": 4},
        }

        request_data = {
            "template": "echo",
            "name": "test-echo",
            "environment": {},
            "wa_review_completed": False,  # No WA review
        }

        # Create an async mock for aiofiles.open
        mock_file = AsyncMock()
        mock_file.read = AsyncMock(return_value=yaml.dump(template_data))
        mock_file.__aenter__ = AsyncMock(return_value=mock_file)
        mock_file.__aexit__ = AsyncMock(return_value=None)

        with patch("aiofiles.open", return_value=mock_file):
            with patch("pathlib.Path.exists", return_value=True):
                response = client.post("/manager/v1/agents", json=request_data)

        assert response.status_code == 400
        assert "WA review confirmation required" in response.json()["detail"]

    def test_wa_review_accepted_for_tier_4_agent(self, client, mock_manager):
        """Test that Tier 4 agents can be created with WA review."""
        template_data = {
            "name": "Echo",
            "description": "Echo moderation agent",
            "stewardship": {"stewardship_tier": 4},
        }

        request_data = {
            "template": "echo",
            "name": "test-echo",
            "environment": {},
            "wa_review_completed": True,  # WA review confirmed
        }

        # Create an async mock for aiofiles.open
        mock_file = AsyncMock()
        mock_file.read = AsyncMock(return_value=yaml.dump(template_data))
        mock_file.__aenter__ = AsyncMock(return_value=mock_file)
        mock_file.__aexit__ = AsyncMock(return_value=None)

        with patch("aiofiles.open", return_value=mock_file):
            with patch("pathlib.Path.exists", return_value=True):
                response = client.post("/manager/v1/agents", json=request_data)

        assert response.status_code == 200
        assert response.json()["agent_id"] == "test-agent"

    def test_wa_review_not_required_for_tier_2_agent(self, client, mock_manager):
        """Test that WA review is not required for Tier 2 agents."""
        template_data = {
            "name": "Sage",
            "description": "Sage agent",
            "stewardship": {"stewardship_tier": 2},
        }

        request_data = {
            "template": "sage",
            "name": "test-sage",
            "environment": {},
            "wa_review_completed": False,  # No WA review needed
        }

        # Create an async mock for aiofiles.open
        mock_file = AsyncMock()
        mock_file.read = AsyncMock(return_value=yaml.dump(template_data))
        mock_file.__aenter__ = AsyncMock(return_value=mock_file)
        mock_file.__aexit__ = AsyncMock(return_value=None)

        with patch("aiofiles.open", return_value=mock_file):
            with patch("pathlib.Path.exists", return_value=True):
                response = client.post("/manager/v1/agents", json=request_data)

        assert response.status_code == 200

    def test_template_details_endpoint(self, client):
        """Test getting template details including stewardship tier."""
        template_data = {
            "name": "Echo",
            "description": "Echo moderation agent",
            "stewardship": {"stewardship_tier": 4},
        }

        # Create an async mock for aiofiles.open
        mock_file = AsyncMock()
        mock_file.read = AsyncMock(return_value=yaml.dump(template_data))
        mock_file.__aenter__ = AsyncMock(return_value=mock_file)
        mock_file.__aexit__ = AsyncMock(return_value=None)

        with patch("aiofiles.open", return_value=mock_file):
            with patch("pathlib.Path.exists", return_value=True):
                response = client.get("/manager/v1/templates/echo/details")

        assert response.status_code == 200
        data = response.json()
        assert data["stewardship_tier"] == 4
        assert data["requires_wa_review"] is True

    def test_channel_ids_cleaned_up(self, client):
        """Test that Discord channel IDs are properly cleaned."""
        compose_data = {"services": {"test-agent": {"environment": {"CIRIS_ADAPTER": "discord"}}}}

        config_update = {
            "environment": {
                "DISCORD_CHANNEL_IDS": "111\n222\n333"  # Newline separated
            }
        }

        yaml_content = yaml.dump(compose_data)
        call_count = [0]

        # Mock async file operations
        # Note: side_effect expects a sync function, not async
        def mock_aiofiles_open(path, mode="r", *args, **kwargs):
            call_count[0] += 1
            mock_file = AsyncMock()
            if mode == "r" or call_count[0] == 1:
                # Reading the compose file
                mock_file.read = AsyncMock(return_value=yaml_content)
            else:
                # Writing the compose file
                mock_file.write = AsyncMock()
            mock_file.__aenter__ = AsyncMock(return_value=mock_file)
            mock_file.__aexit__ = AsyncMock(return_value=None)
            return mock_file

        with patch("aiofiles.open", side_effect=mock_aiofiles_open):
            with patch("pathlib.Path.exists", return_value=True):
                with patch("asyncio.create_subprocess_exec") as mock_subprocess:
                    mock_proc = AsyncMock()
                    mock_proc.communicate = AsyncMock(return_value=(b"", b""))
                    mock_proc.returncode = 0
                    mock_subprocess.return_value = mock_proc

                    response = client.patch(
                        "/manager/v1/agents/test-agent/config", json=config_update
                    )

        assert response.status_code == 200

    def test_multiple_env_vars_update(self, client):
        """Test updating multiple environment variables at once."""
        compose_data = {"services": {"test-agent": {"environment": {"EXISTING_VAR": "old_value"}}}}

        config_update = {
            "environment": {
                "NEW_VAR_1": "value1",
                "NEW_VAR_2": "value2",
                "EXISTING_VAR": "new_value",
                "DISCORD_BOT_TOKEN": "token123",
                "OPENAI_API_KEY": "sk-test",
            }
        }

        yaml_content = yaml.dump(compose_data)
        call_count = [0]

        # Mock async file operations
        # Note: side_effect expects a sync function, not async
        def mock_aiofiles_open(path, mode="r", *args, **kwargs):
            call_count[0] += 1
            mock_file = AsyncMock()
            if mode == "r" or call_count[0] == 1:
                # Reading the compose file
                mock_file.read = AsyncMock(return_value=yaml_content)
            else:
                # Writing the compose file
                mock_file.write = AsyncMock()
            mock_file.__aenter__ = AsyncMock(return_value=mock_file)
            mock_file.__aexit__ = AsyncMock(return_value=None)
            return mock_file

        with patch("aiofiles.open", side_effect=mock_aiofiles_open):
            with patch("pathlib.Path.exists", return_value=True):
                with patch("asyncio.create_subprocess_exec") as mock_subprocess:
                    mock_proc = AsyncMock()
                    mock_proc.communicate = AsyncMock(return_value=(b"", b""))
                    mock_proc.returncode = 0
                    mock_subprocess.return_value = mock_proc

                    response = client.patch(
                        "/manager/v1/agents/test-agent/config", json=config_update
                    )

        assert response.status_code == 200
        assert "updated" in response.json()["status"]

    def test_update_agent_config_without_restart(self, client, mock_manager):
        """Test updating agent configuration without restarting container."""

        config_update = {
            "environment": {"TEST_VAR": "test_value"},
            "restart": False,  # Don't restart the container
        }

        # Mock file operations
        compose_content = """
version: '3'
services:
  test:
    image: test:latest
    environment:
      EXISTING_VAR: existing_value
"""

        def mock_aiofiles_open(path, mode):
            mock_file = AsyncMock()
            if "r" in mode:
                mock_file.read = AsyncMock(return_value=compose_content)
            else:
                mock_file.write = AsyncMock(return_value=None)
            mock_file.__aenter__ = AsyncMock(return_value=mock_file)
            mock_file.__aexit__ = AsyncMock(return_value=None)
            return mock_file

        with patch("aiofiles.open", side_effect=mock_aiofiles_open):
            with patch("pathlib.Path.exists", return_value=True):
                # Note: We should NOT call docker-compose up when restart=False
                with patch("asyncio.create_subprocess_exec") as mock_subprocess:
                    response = client.patch(
                        "/manager/v1/agents/test-agent/config", json=config_update
                    )

                    # Subprocess should NOT have been called
                    mock_subprocess.assert_not_called()

        assert response.status_code == 200
        result = response.json()
        assert result["status"] == "updated"
        assert "will be applied on next restart" in result["message"].lower()

    def test_update_agent_config_with_restart_default(self, client, mock_manager):
        """Test updating agent configuration with default restart behavior."""

        config_update = {
            "environment": {"TEST_VAR": "test_value"}
            # No restart field - should default to True
        }

        # Mock file operations
        compose_content = """
version: '3'
services:
  test:
    image: test:latest
    environment:
      EXISTING_VAR: existing_value
"""

        def mock_aiofiles_open(path, mode):
            mock_file = AsyncMock()
            if "r" in mode:
                mock_file.read = AsyncMock(return_value=compose_content)
            else:
                mock_file.write = AsyncMock(return_value=None)
            mock_file.__aenter__ = AsyncMock(return_value=mock_file)
            mock_file.__aexit__ = AsyncMock(return_value=None)
            return mock_file

        with patch("aiofiles.open", side_effect=mock_aiofiles_open):
            with patch("pathlib.Path.exists", return_value=True):
                # Should call docker-compose up when restart is not specified
                with patch("asyncio.create_subprocess_exec") as mock_subprocess:
                    mock_proc = AsyncMock()
                    mock_proc.communicate = AsyncMock(return_value=(b"", b""))
                    mock_proc.returncode = 0
                    mock_subprocess.return_value = mock_proc

                    response = client.patch(
                        "/manager/v1/agents/test-agent/config", json=config_update
                    )

                    # Subprocess SHOULD have been called
                    mock_subprocess.assert_called_once()

        assert response.status_code == 200
        result = response.json()
        assert result["status"] == "updated"
        assert "container recreated" in result["message"].lower()


class TestEnvFileParser:
    """Test .env file parsing functionality."""

    def test_parse_basic_env_file(self):
        """Test parsing a basic .env file."""
        content = """
        # Comment line
        KEY1=value1
        KEY2=value2
        KEY_WITH_SPACES = value with spaces
        """

        # This would be tested in JavaScript, but we can test the concept
        lines = content.strip().split("\n")
        env = {}

        for line in lines:
            line = line.strip()
            if not line or line.startswith("#"):
                continue

            if "=" in line:
                key, value = line.split("=", 1)
                env[key.strip()] = value.strip()

        assert env["KEY1"] == "value1"
        assert env["KEY2"] == "value2"
        assert env["KEY_WITH_SPACES"] == "value with spaces"

    def test_parse_env_with_quotes(self):
        """Test parsing .env file with quoted values."""
        content = """
        QUOTED="value in quotes"
        SINGLE_QUOTED='another value'
        NO_QUOTES=plain value
        """

        lines = content.strip().split("\n")
        env = {}

        for line in lines:
            line = line.strip()
            if not line or line.startswith("#"):
                continue

            if "=" in line:
                key, value = line.split("=", 1)
                key = key.strip()
                value = value.strip()

                # Remove quotes if present
                if (value.startswith('"') and value.endswith('"')) or (
                    value.startswith("'") and value.endswith("'")
                ):
                    value = value[1:-1]

                env[key] = value

        assert env["QUOTED"] == "value in quotes"
        assert env["SINGLE_QUOTED"] == "another value"
        assert env["NO_QUOTES"] == "plain value"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])


class TestConfigUpdateOccurrence:
    """config update targets one instance of a multi-occurrence agent."""

    @pytest.fixture
    def instances(self):
        from ciris_manager.agent_registry import RegisteredAgent

        default = RegisteredAgent(
            agent_id="scout",
            name="Scout",
            port=8000,
            template="scout",
            compose_file="/opt/ciris/agents/scout/docker-compose.yml",
            server_id="scout1",
        )
        second = RegisteredAgent(
            agent_id="scout",
            name="Scout",
            port=8000,
            template="scout",
            compose_file="/opt/ciris/agents/scout/docker-compose-002.yml",
            server_id="scout2",
            occurrence_id="002",
        )
        return default, second

    @pytest.fixture
    def client(self, instances):
        from fastapi import FastAPI
        from ciris_manager.api.routes.dependencies import _get_auth_dependency_runtime

        default, second = instances
        manager = Mock()
        # The manager runs on its own server: every agent host is remote.
        manager.docker_client.get_server_config = Mock(return_value=Mock(is_local=False))
        manager.agent_registry = Mock()
        manager.agent_registry.get_agents_by_agent_id = Mock(return_value=[default, second])
        manager.agent_registry.get_agent = Mock(
            side_effect=lambda agent_id, occurrence_id=None, server_id=None: (
                second if occurrence_id == "002" or server_id == "scout2" else default
            )
        )

        app = FastAPI()
        app.state.manager = manager
        app.dependency_overrides[_get_auth_dependency_runtime] = lambda: {
            "email": "test@example.com"
        }
        app.include_router(create_routes(manager), prefix="/manager/v1")
        return TestClient(app)

    @staticmethod
    def _files(opened):
        compose = "services:\n  agent:\n    environment:\n      CIRIS_DB_URL: old\n"

        def fake_open(path, mode="r", *args, **kwargs):
            opened.append((str(path), mode))
            f = AsyncMock()
            f.read = AsyncMock(return_value=compose)
            f.__aenter__ = AsyncMock(return_value=f)
            f.__aexit__ = AsyncMock(return_value=None)
            return f

        return fake_open

    def test_ambiguous_agent_id_is_refused(self, client):
        opened: list = []
        with patch("aiofiles.open", side_effect=self._files(opened)):
            with patch("pathlib.Path.exists", return_value=True):
                response = client.patch(
                    "/manager/v1/agents/scout/config",
                    json={"environment": {"CIRIS_DB_URL": "new"}},
                )
        assert response.status_code == 400, response.text
        assert not any("w" in mode for _, mode in opened)

    def test_occurrence_edits_its_own_file_and_recreates_it(self, client):
        opened: list = []
        orchestrator = Mock()
        orchestrator._recreate_agent_container = AsyncMock(return_value=True)
        with patch("aiofiles.open", side_effect=self._files(opened)):
            with patch("pathlib.Path.exists", return_value=True):
                with patch(
                    "ciris_manager.deployment.get_deployment_orchestrator",
                    return_value=orchestrator,
                ):
                    response = client.patch(
                        "/manager/v1/agents/scout/config?occurrence_id=002&server_id=scout2",
                        json={"environment": {"CIRIS_DB_URL": "new"}},
                    )
        assert response.status_code == 200, response.text
        written = [p for p, mode in opened if "w" in mode and not p.endswith(".bak")]
        assert written == ["/opt/ciris/agents/scout/docker-compose-002.yml"]
        orchestrator._recreate_agent_container.assert_awaited_once_with(
            "scout", server_id="scout2", new_image=None, occurrence_id="002"
        )

    def test_main_on_a_remote_host_is_recreated_there_not_with_local_compose(
        self, client, instances
    ):
        """Server "main" is a remote host when the manager runs on its own server."""
        instances[0].server_id = "main"
        orchestrator = Mock()
        orchestrator._recreate_agent_container = AsyncMock(return_value=True)
        with patch("aiofiles.open", side_effect=self._files([])):
            with patch("pathlib.Path.exists", return_value=True):
                with patch(
                    "ciris_manager.deployment.get_deployment_orchestrator",
                    return_value=orchestrator,
                ):
                    with patch("asyncio.create_subprocess_exec") as compose:
                        response = client.patch(
                            "/manager/v1/agents/scout/config?server_id=main",
                            json={"environment": {"CIRIS_TEMPLATE": "datum"}},
                        )
        assert response.status_code == 200, response.text
        compose.assert_not_called()
        orchestrator._recreate_agent_container.assert_awaited_once_with(
            "scout", server_id="main", new_image=None, occurrence_id=None
        )
