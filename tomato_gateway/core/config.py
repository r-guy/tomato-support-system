import os
from dataclasses import dataclass


def _provider_url(name: str) -> str:
    # Accept either a complete chat-completions URL or an API base URL.
    full_url = os.getenv(f"PROVIDER_{name}_URL", "").strip()
    base_url = (
        os.getenv(f"PROVIDER_{name}_BASE_URL", "").strip()
        or os.getenv("PROVIDER_BASE_URL", "").strip()
    )
    url = full_url or base_url
    if not url:
        return ""
    if url.rstrip("/").endswith("/chat/completions"):
        return url
    if url.rstrip("/").endswith("/v1"):
        return f"{url.rstrip('/')}/chat/completions"
    return f"{url.rstrip('/')}/v1/chat/completions"


@dataclass(frozen=True)
class ProviderConfig:
    name: str
    url: str
    api_key: str = ""

    @property
    def configured(self) -> bool:
        return bool(self.url)


@dataclass(frozen=True)
class GatewayConfig:
    providers: tuple[ProviderConfig, ...]
    max_attempts: int = 3
    retry_base_delay: float = 0.25
    timeout_connect: float = 3.05
    timeout_read: float = 60.0
    circuit_failure_threshold: int = 5
    circuit_recovery_seconds: float = 30.0
    chaos_enabled: bool = False

    @classmethod
    def from_env(cls) -> "GatewayConfig":
        providers = tuple(
            provider
            for provider in (
                ProviderConfig(
                    "Provider A",
                    _provider_url("A"),
                    os.getenv("PROVIDER_A_API_KEY", "").strip()
                    or os.getenv("PROVIDER_A_KEY", "").strip(),
                ),
                ProviderConfig(
                    "Provider B",
                    _provider_url("B"),
                    os.getenv("PROVIDER_B_API_KEY", "").strip()
                    or os.getenv("PROVIDER_B_KEY", "").strip(),
                ),
            )
            if provider.configured
        )
        return cls(
            providers=providers,
            max_attempts=max(1, int(os.getenv("TOMATO_MAX_ATTEMPTS", "3"))),
            retry_base_delay=max(0.0, float(os.getenv("TOMATO_RETRY_BASE_DELAY", "0.25"))),
            timeout_connect=max(0.1, float(os.getenv("TOMATO_TIMEOUT_CONNECT", "3.05"))),
            timeout_read=max(0.1, float(os.getenv("TOMATO_TIMEOUT_READ", "60"))),
            circuit_failure_threshold=max(1, int(os.getenv("TOMATO_CIRCUIT_FAILURE_THRESHOLD", "5"))),
            circuit_recovery_seconds=max(0.0, float(os.getenv("TOMATO_CIRCUIT_RECOVERY_SECONDS", "30"))),
            chaos_enabled=os.getenv("TOMATO_CHAOS_ENABLED", "").strip().lower() in {"1", "true", "yes", "on"},
        )
