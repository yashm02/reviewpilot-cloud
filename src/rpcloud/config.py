"""Settings, from environment variables (prefix RPCLOUD_) or a local .env file."""

from functools import lru_cache
from pathlib import Path

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="RPCLOUD_", env_file=".env", extra="ignore")

    database_url: str = "postgresql://rpcloud:rpcloud@localhost:5432/rpcloud"
    db_pool_size: int = 10

    # GitHub App. The private key is the PEM text, or a path to the .pem file.
    github_app_id: str = ""
    github_private_key: SecretStr | None = None
    github_webhook_secret: SecretStr | None = None
    github_api_url: str = "https://api.github.com"  # the fake GitHub in load tests
    post_reviews: bool = True

    # Who does the reviewing: "reviewpilot" (the real agent; REVIEWPILOT_* settings pick
    # Claude/Gemini and the sandbox) or "fake" (sleeps, then submits a fixed review).
    reviewer: str = "reviewpilot"
    fake_llm_seconds: float = 2.0
    fake_llm_run_tests: bool = False  # the fake reviewer runs the tests (exercises the sandbox)

    # Queue behaviour
    lease_seconds: int = 900  # a job not finished or extended within this is retried
    max_attempts: int = 4
    retry_base_seconds: float = 30.0
    poll_seconds: float = 1.0
    per_installation_concurrency: int = 2  # fairness: one busy customer can't take every worker
    daily_reviews_per_installation: int = 200  # cost guard

    # Worker
    worker_threads: int = 1
    metrics_port: int = 9100

    admin_token: SecretStr | None = None  # for /jobs and /stats; unset = those endpoints are off

    def private_key_pem(self) -> str:
        if self.github_private_key is None:
            return ""
        value = self.github_private_key.get_secret_value()
        if "BEGIN" in value:
            return value.replace("\\n", "\n")
        return Path(value).expanduser().read_text()


@lru_cache
def get_settings() -> Settings:
    return Settings()
