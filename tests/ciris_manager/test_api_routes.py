"""
Unit tests for CIRISManager API routes.
"""

import pytest
from fastapi.testclient import TestClient
from fastapi import FastAPI
from unittest.mock import Mock, AsyncMock, patch
from ciris_manager.api.routes import create_routes
from ciris_manager.models import AgentInfo
from ciris_manager.agent_registry import RegisteredAgent


class TestAPIRoutes:
    """Test cases for API routes."""

    @pytest.fixture
    def mock_manager(self):
        """Create mock CIRISManager instance."""
        manager = Mock()

        # Mock config
        manager.config = Mock()
        manager.config.running = True
        manager.config.manager = Mock()
        manager.config.manager.templates_directory = "/tmp/test-templates"

        # Mock agent registry
        manager.agent_registry = Mock()
        manager.agent_registry.list_agents = Mock(return_value=[])
        manager.agent_registry.get_agent_by_name = Mock(return_value=None)
        manager.agent_registry.get_agent = Mock(return_value=None)
        manager.agent_registry.unregister_agent = AsyncMock()

        # Mock port manager
        manager.port_manager = Mock()
        manager.port_manager.allocated_ports = {"agent-test": 8080}
        manager.port_manager.reserved_ports = {8888, 3000}
        manager.port_manager.start_port = 8080
        manager.port_manager.end_port = 8200

        # Mock template verifier
        manager.template_verifier = Mock()
        manager.template_verifier.list_pre_approved_templates = Mock(
            return_value={"scout": "Scout template", "sage": "Sage template"}
        )

        # Mock status
        manager.get_status = Mock(
            return_value={
                "running": True,
                "components": {"watchdog": "running", "container_manager": "running"},
            }
        )

        # Mock create_agent as async
        manager.create_agent = AsyncMock()

        # Mock delete_agent as async
        manager.delete_agent = AsyncMock(return_value=True)

        # Mock docker_client to prevent discovery issues
        manager.docker_client = None

        return manager

    @pytest.fixture
    def mock_auth(self):
        """Mock authentication dependency."""

        def override_get_current_user():
            return {"id": "test-user-id", "email": "test@example.com", "name": "Test User"}

        return override_get_current_user

    @pytest.fixture
    def client(self, mock_manager, mock_auth):
        """Create test client with auth mocked."""
        app = FastAPI()
        app.state.manager = mock_manager

        # Import the actual auth dependency used by routes
        from ciris_manager.api.routes.dependencies import _get_auth_dependency_runtime

        # Override the authentication dependency
        app.dependency_overrides[_get_auth_dependency_runtime] = mock_auth

        router = create_routes(mock_manager)
        app.include_router(router, prefix="/manager/v1")
        return TestClient(app)

    def test_health_check(self, client):
        """Test health check endpoint."""
        response = client.get("/manager/v1/health")
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "healthy"
        assert data["service"] == "ciris-manager"

    def test_get_status(self, client, mock_manager):
        """Test status endpoint."""
        response = client.get("/manager/v1/status")
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "running"
        assert data["version"] == "2.2.0"
        assert "components" in data
        assert data["components"]["watchdog"] == "running"

    @patch("ciris_manager.docker_discovery.DockerAgentDiscovery")
    def test_list_agents_empty(self, mock_discovery_class, client):
        """Test listing agents when none exist."""
        # Mock the discovery instance
        mock_discovery = Mock()
        mock_discovery.discover_agents.return_value = []
        mock_discovery_class.return_value = mock_discovery

        response = client.get("/manager/v1/agents")
        assert response.status_code == 200
        data = response.json()
        assert data["agents"] == []

    @patch("ciris_manager.docker_discovery.DockerAgentDiscovery")
    def test_list_agents_with_data(self, mock_discovery_class, client, mock_manager):
        """Test listing agents with data."""
        # Mock the discovery instance with AgentInfo objects

        mock_discovery = Mock()
        mock_agents = [
            AgentInfo(
                agent_id="agent-scout",
                agent_name="Agent Scout",
                container_name="ciris-agent-scout",
                api_port=8081,
                status="running",
                image="ghcr.io/cirisai/ciris-agent:latest",
            ),
            AgentInfo(
                agent_id="agent-sage",
                agent_name="Agent Sage",
                container_name="ciris-agent-sage",
                api_port=8082,
                status="running",
                image="ghcr.io/cirisai/ciris-agent:latest",
            ),
        ]
        mock_discovery.discover_agents.return_value = mock_agents
        mock_discovery_class.return_value = mock_discovery

        response = client.get("/manager/v1/agents")
        assert response.status_code == 200
        data = response.json()
        assert len(data["agents"]) == 2

        # Check first agent
        assert data["agents"][0]["agent_id"] == "agent-scout"
        assert data["agents"][0]["agent_name"] == "Agent Scout"
        assert data["agents"][0]["api_port"] == 8081

    def test_get_agent_exists(self, client, mock_manager):
        """Test getting specific agent that exists."""
        agent = RegisteredAgent(
            agent_id="agent-scout",
            name="Scout",
            port=8081,
            template="scout",
            compose_file="/path/to/scout/docker-compose.yml",
        )

        # Mock get_agents_by_agent_id for resolve_agent logic
        mock_manager.agent_registry.get_agents_by_agent_id.return_value = [agent]

        response = client.get("/manager/v1/agents/agent-scout")
        assert response.status_code == 200
        data = response.json()
        assert data["agent_id"] == "agent-scout"
        assert data["name"] == "Scout"
        assert data["port"] == 8081

    def test_get_agent_not_found(self, client, mock_manager):
        """Test getting agent that doesn't exist."""
        # Mock get_agents_by_agent_id returning empty list for resolve_agent logic
        mock_manager.agent_registry.get_agents_by_agent_id.return_value = []

        response = client.get("/manager/v1/agents/nonexistent")
        assert response.status_code == 404
        data = response.json()
        assert "not found" in data["detail"]

    def test_create_agent_success(self, client, mock_manager):
        """Test successful agent creation."""
        mock_manager.create_agent.return_value = {
            "agent_id": "agent-scout",
            "container": "ciris-agent-scout",
            "port": 8081,
            "api_endpoint": "http://localhost:8081",
            "compose_file": "/path/to/compose.yml",
            "status": "starting",
        }

        response = client.post(
            "/manager/v1/agents",
            json={"template": "scout", "name": "Scout", "environment": {"CUSTOM": "value"}},
        )

        assert response.status_code == 200
        data = response.json()
        assert data["agent_id"] == "agent-scout"
        assert data["name"] == "Scout"
        assert data["container"] == "ciris-agent-scout"
        assert data["port"] == 8081
        assert data["status"] == "starting"

        # Verify create_agent was called correctly (includes billing params from model defaults)
        mock_manager.create_agent.assert_called_once_with(
            template="scout",
            name="Scout",
            environment={"CUSTOM": "value"},
            wa_signature=None,
            use_mock_llm=None,
            enable_discord=None,
            billing_enabled=False,
            billing_api_key=None,
            server_id=None,
            database_url=None,
            database_ssl_cert_path=None,
            agent_occurrence_id=None,
        )

    def test_create_agent_with_billing_enabled(self, client, mock_manager):
        """Test agent creation with billing enabled."""
        mock_manager.create_agent.return_value = {
            "agent_id": "agent-scout",
            "container": "ciris-agent-scout",
            "port": 8081,
            "api_endpoint": "http://localhost:8081",
            "compose_file": "/path/to/compose.yml",
            "status": "starting",
        }

        response = client.post(
            "/manager/v1/agents",
            json={
                "template": "scout",
                "name": "Scout",
                "billing_enabled": True,
                "billing_api_key": "test-billing-key-abc123",
            },
        )

        assert response.status_code == 200
        data = response.json()
        assert data["agent_id"] == "agent-scout"

        # Verify create_agent was called with billing parameters
        mock_manager.create_agent.assert_called_once_with(
            template="scout",
            name="Scout",
            environment={},
            wa_signature=None,
            use_mock_llm=None,
            enable_discord=None,
            billing_enabled=True,
            billing_api_key="test-billing-key-abc123",
            server_id=None,
            database_url=None,
            database_ssl_cert_path=None,
            agent_occurrence_id=None,
        )

    def test_create_agent_with_billing_disabled(self, client, mock_manager):
        """Test agent creation with billing disabled."""
        mock_manager.create_agent.return_value = {
            "agent_id": "agent-scout",
            "container": "ciris-agent-scout",
            "port": 8081,
            "api_endpoint": "http://localhost:8081",
            "compose_file": "/path/to/compose.yml",
            "status": "starting",
        }

        response = client.post(
            "/manager/v1/agents",
            json={
                "template": "scout",
                "name": "Scout",
                "billing_enabled": False,
            },
        )

        assert response.status_code == 200

        # Verify billing_enabled=False was passed
        mock_manager.create_agent.assert_called_once_with(
            template="scout",
            name="Scout",
            environment={},
            wa_signature=None,
            use_mock_llm=None,
            enable_discord=None,
            billing_enabled=False,
            billing_api_key=None,
            server_id=None,
            database_url=None,
            database_ssl_cert_path=None,
            agent_occurrence_id=None,
        )

    def test_create_agent_billing_defaults_to_false(self, client, mock_manager):
        """Test that billing defaults to False when not specified."""
        mock_manager.create_agent.return_value = {
            "agent_id": "agent-scout",
            "container": "ciris-agent-scout",
            "port": 8081,
            "api_endpoint": "http://localhost:8081",
            "compose_file": "/path/to/compose.yml",
            "status": "starting",
        }

        response = client.post(
            "/manager/v1/agents",
            json={
                "template": "scout",
                "name": "Scout",
            },
        )

        assert response.status_code == 200

        # Verify billing was not passed (will use model default which is False)
        call_kwargs = mock_manager.create_agent.call_args.kwargs
        # billing_enabled should be False (from model default)
        assert not call_kwargs.get("billing_enabled")
        assert call_kwargs.get("billing_api_key") is None

    def test_create_agent_with_wa_signature(self, client, mock_manager):
        """Test agent creation with WA signature."""
        mock_manager.create_agent.return_value = {
            "agent_id": "agent-custom",
            "container": "ciris-agent-custom",
            "port": 8083,
            "api_endpoint": "http://localhost:8083",
            "compose_file": "/path/to/compose.yml",
            "status": "starting",
        }

        response = client.post(
            "/manager/v1/agents",
            json={"template": "custom", "name": "Custom", "wa_signature": "test_signature"},
        )

        assert response.status_code == 200
        mock_manager.create_agent.assert_called_once_with(
            template="custom",
            name="Custom",
            environment={},  # API defaults to empty dict, not None
            wa_signature="test_signature",
            use_mock_llm=None,
            enable_discord=None,
            billing_enabled=False,
            billing_api_key=None,
            server_id=None,
            database_url=None,
            database_ssl_cert_path=None,
            agent_occurrence_id=None,
        )

    def test_create_agent_invalid_template(self, client, mock_manager):
        """Test agent creation with invalid template."""
        mock_manager.create_agent.side_effect = ValueError("Template not found")

        response = client.post(
            "/manager/v1/agents", json={"template": "nonexistent", "name": "Test"}
        )

        assert response.status_code == 400
        data = response.json()
        assert "Template not found" in data["detail"]

    def test_create_agent_permission_denied(self, client, mock_manager):
        """Test agent creation without permission."""
        mock_manager.create_agent.side_effect = PermissionError("WA signature required")

        response = client.post("/manager/v1/agents", json={"template": "custom", "name": "Custom"})

        assert response.status_code == 403
        data = response.json()
        assert "WA signature required" in data["detail"]

    def test_create_agent_internal_error(self, client, mock_manager):
        """Test agent creation with internal error."""
        mock_manager.create_agent.side_effect = Exception("Internal error")

        response = client.post("/manager/v1/agents", json={"template": "scout", "name": "Scout"})

        assert response.status_code == 500
        data = response.json()
        assert "Failed to create agent" in data["detail"]

    def test_delete_agent_exists(self, client, mock_manager):
        """Test deleting existing agent."""
        agent = RegisteredAgent(
            agent_id="agent-scout",
            name="Scout",
            port=8081,
            template="scout",
            compose_file="/path/to/scout/docker-compose.yml",
        )

        # Mock get_agents_by_agent_id for resolve_agent logic
        mock_manager.agent_registry.get_agents_by_agent_id.return_value = [agent]

        response = client.delete("/manager/v1/agents/agent-scout")
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "deleted"
        assert data["agent_id"] == "agent-scout"

        # Verify delete_agent was called
        mock_manager.delete_agent.assert_called_once_with("agent-scout")

    def test_delete_agent_operation_failed(self, client, mock_manager):
        """Test deleting agent when operation fails."""
        agent = RegisteredAgent(
            agent_id="agent-scout",
            name="Scout",
            port=8081,
            template="scout",
            compose_file="/path/to/scout/docker-compose.yml",
        )

        # Mock get_agents_by_agent_id for resolve_agent logic
        mock_manager.agent_registry.get_agents_by_agent_id.return_value = [agent]
        mock_manager.delete_agent.return_value = False  # Deletion failed

        response = client.delete("/manager/v1/agents/agent-scout")
        assert response.status_code == 500
        data = response.json()
        assert "Failed to delete agent" in data["detail"]

    def test_delete_agent_not_found(self, client, mock_manager):
        """Test deleting non-existent agent."""
        # Mock get_agents_by_agent_id returning empty list for resolve_agent logic
        mock_manager.agent_registry.get_agents_by_agent_id.return_value = []

        response = client.delete("/manager/v1/agents/nonexistent")
        assert response.status_code == 404
        data = response.json()
        assert "not found" in data["detail"]

    @patch("ciris_manager.docker_discovery.DockerAgentDiscovery")
    def test_delete_discovered_agent_not_managed(self, mock_discovery_class, client, mock_manager):
        """Test deleting a discovered agent that wasn't created by CIRISManager."""
        # Agent not in registry - mock get_agents_by_agent_id returning empty list
        mock_manager.agent_registry.get_agents_by_agent_id.return_value = []

        # But agent exists in Docker discovery

        mock_discovery = Mock()
        mock_discovery.discover_agents.return_value = [
            AgentInfo(
                agent_id="external-agent",
                agent_name="External Agent",
                container_name="ciris-external-agent",
                status="running",
            )
        ]
        mock_discovery_class.return_value = mock_discovery

        response = client.delete("/manager/v1/agents/external-agent")
        assert response.status_code == 400
        data = response.json()
        assert "was not created by CIRISManager" in data["detail"]
        assert "docker-compose" in data["detail"]

    @patch("pathlib.Path.exists")
    @patch("pathlib.Path.glob")
    def test_list_templates(self, mock_glob, mock_exists, client, mock_manager):
        """Test listing templates."""
        # Mock template directory exists
        mock_exists.return_value = True

        # Mock template files
        mock_template_files = [Mock(stem="scout"), Mock(stem="sage")]
        mock_glob.return_value = mock_template_files

        response = client.get("/manager/v1/templates")
        assert response.status_code == 200
        data = response.json()
        assert "scout" in data["templates"]
        assert "sage" in data["templates"]
        assert data["templates"]["scout"] == "Scout agent template"
        assert "scout" in data["pre_approved"]
        assert "sage" in data["pre_approved"]

    def test_get_allocated_ports(self, client, mock_manager):
        """Test getting allocated ports."""
        response = client.get("/manager/v1/ports/allocated")
        assert response.status_code == 200
        data = response.json()
        assert data["allocated"] == [8080]
        assert 8888 in data["reserved"]
        assert 3000 in data["reserved"]
        assert data["range"]["start"] == 8080
        assert data["range"]["end"] == 8200

    def _with_servers(self, mock_manager):
        mock_manager.docker_client = Mock()
        mock_manager.docker_client.list_servers = Mock(return_value=["main", "scout1"])
        mock_manager.deployment_orchestrator = Mock()
        mock_manager.deployment_orchestrator.has_active_deployment = Mock(return_value=False)
        mock_manager.cleanup_images_on_servers = AsyncMock(
            return_value={"main": {"removed_count": 1, "removed_tags": ["x:1"], "dry_run": True}}
        )

    def test_image_cleanup_defaults_to_dry_run(self, client, mock_manager):
        self._with_servers(mock_manager)
        response = client.post("/manager/v1/images/cleanup?server_id=main")
        assert response.status_code == 200
        assert response.json()["dry_run"] is True
        mock_manager.cleanup_images_on_servers.assert_awaited_once_with(
            server_ids=["main"], dry_run=True
        )

    def test_image_cleanup_unknown_server(self, client, mock_manager):
        self._with_servers(mock_manager)
        response = client.post("/manager/v1/images/cleanup?server_id=nope")
        assert response.status_code == 404

    def test_image_cleanup_refused_during_deployment(self, client, mock_manager):
        self._with_servers(mock_manager)
        mock_manager.deployment_orchestrator.has_active_deployment.return_value = True
        response = client.post("/manager/v1/images/cleanup?server_id=main&dry_run=false")
        assert response.status_code == 409
        mock_manager.cleanup_images_on_servers.assert_not_awaited()

    def test_get_default_env(self, client):
        """Test getting default env vars."""
        response = client.get("/manager/v1/env/default")
        assert response.status_code == 200
        data = response.json()
        # Check that it contains the expected env vars
        assert "LLM_PROVIDER=openai" in data["content"]
        assert "DATABASE_URL=sqlite:////app/data/ciris_engine.db" in data["content"]
        assert "API_HOST=0.0.0.0" in data["content"]
        assert "API_PORT=8080" in data["content"]

    def test_get_default_env_not_empty(self, client):
        """Test that default env is never empty."""
        response = client.get("/manager/v1/env/default")
        assert response.status_code == 200
        data = response.json()
        assert data["content"] != ""
        assert len(data["content"]) > 0

    def test_get_default_env_format(self, client):
        """Test that default env is in correct format."""
        response = client.get("/manager/v1/env/default")
        assert response.status_code == 200
        data = response.json()
        # Check it's in KEY=value format
        lines = data["content"].split("\n")
        for line in lines:
            assert "=" in line
