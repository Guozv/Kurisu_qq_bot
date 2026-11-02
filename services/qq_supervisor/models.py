from dataclasses import dataclass, field


KINDS = {"online", "transport_down", "reconnecting", "reauth_required", "core_unhealthy",
         "unknown", "wrong_account"}


@dataclass(frozen=True)
class Probe:
    kind: str
    reason: str
    source_at: float | None = None
    details: dict = field(default_factory=dict)

    def __post_init__(self):
        if self.kind not in KINDS:
            raise ValueError("Unknown QQ probe kind")


@dataclass(frozen=True)
class SupervisorPolicy:
    interval: float = 15
    confirmations: int = 3
    native_grace: float = 90
    alert_after: float = 120
    restart_cooldown: float = 1800
    probe_timeout: float = 12
    retention: float = 7 * 86400
