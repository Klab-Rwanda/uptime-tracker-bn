"""SDK configuration."""


class SDKConfig:
    def __init__(
        self,
        api_key: str,
        project_id: str,
        *,
        environment: str = "production",
        app_version: str | None = None,
        base_url: str = "http://localhost:8000",
    ) -> None:
        self.api_key = api_key
        self.project_id = project_id
        self.environment = environment
        self.app_version = app_version
        self.base_url = base_url.rstrip("/")
