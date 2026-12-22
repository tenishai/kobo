"""The admin panel's Add-ons: what this room runs on, one card each, read
from the org keys that already turn each one on (the 2026-10-18 one-runtime
and admin-panel design, Arc 2, step 2; issue #173).

An add-on is something the room runs on; an integration is something an
agent reaches out to. Absent means off, as every integration in the room
already works, so a card's state is derived, never stored: `on` when its
keys are set (and, where a cheap probe exists, reachable), `off` when they
are not, `error` when set but unreachable. Nothing here writes anything.

Each card also says which release the service runs, asked of the service
itself and never read from configuration (`ServiceVersions`): a service that
is off, states no release or does not answer has none.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from importlib import metadata
from typing import Any

from .clients import (
    VERSION_TIMEOUT_S,
    ClientError,
    Clients,
    cabal_enabled,
    image_tag,
    version_text,
)
from .composer import runtime_version
from .config import Config
from .model_providers import GatewayView

log = logging.getLogger(__name__)

# The room's own package, as `pyproject.toml` names it.
ROOM_PACKAGE = "tenish-kobo"

# How long one reading of the services' releases is kept. A release changes
# when a service is rolled, so a minute-old answer is still the answer, and
# the page does not ask every service again each time it is opened.
VERSIONS_KEEP_S = 60.0


@dataclass(frozen=True)
class AddonCard:
    id: str
    name: str
    summary: str
    """One sentence, what it does for the room."""
    state: str
    """`on` | `off` | `error`."""
    detail: str
    """One sentence, why it is in that state."""
    keys: list[str] = field(default_factory=list)
    """The org keys (or env names) that turn it on; what a person edits."""
    owner: str = "this team"
    """Who ships it: `this team`, or a sibling team's name, so the pane says
    whose door to knock on."""
    version: str | None = None
    """The release the service runs, as it states it (less a leading "v");
    None when it is off, states none or did not answer."""
    url: str | None = None
    """Where an admin opens the service's own UI in a browser, when the
    deployment names one; the pane links to it. None: no link."""

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "summary": self.summary,
            "state": self.state,
            "detail": self.detail,
            "keys": list(self.keys),
            "owner": self.owner,
            "version": self.version,
            "url": self.url,
        }


def _place(url: str) -> str:
    """An address as a Detail line names it: host, port and path, without
    the scheme. The line shares its row with the Version column, and the
    scheme was the longest part of it that told an admin the least."""
    return url.split("://", 1)[-1].rstrip("/")


def shown_version(version: str | None) -> str | None:
    """A release as the page prints it: what the service stated, less one
    leading "v" so `v1.10.3` and `0.4.50` read alike. None stays None."""
    text = version_text(version)
    if text and len(text) > 1 and text[0] in "vV" and text[1].isdigit():
        text = text[1:]
    return text


def room_version() -> str | None:
    """The release of the room itself: the installed package's version."""
    try:
        return shown_version(metadata.version(ROOM_PACKAGE))
    except metadata.PackageNotFoundError:
        return None


def _tool_gateway_version(config: Config, clients: Clients) -> Callable[[], str | None] | None:
    """The tool gateway's address states no release, so it is read from what
    the cluster runs: the Deployment named for the room's Gateway
    (`agentgateway_gateway`, `<namespace>/<name>`), its image's tag. Only a
    gateway run by its controller has one the room can name."""
    namespace, _, name = config.agentgateway_gateway.rpartition("/")
    kubectl = getattr(clients, "kubectl", None)
    if not (config.agentgateway_url and namespace and name and kubectl is not None):
        return None
    return lambda: image_tag(kubectl.deploy_image(namespace, name))


def version_readers(config: Config, clients: Clients | None) -> dict[str, Callable[[], str | None]]:
    """One read per service that is on and has somewhere to ask, by card id.
    Observability has none (its address answers with a sign-in), and Memory
    is the runtime's (`_memory`), so neither is here."""
    if clients is None:
        return {}
    readers: dict[str, Callable[[], str | None]] = {}

    def ask(card: str, on: object, client: object | None) -> None:
        if on and client is not None:
            readers[card] = lambda: client.version()  # type: ignore[attr-defined]

    ask("deployment", config.gojira_cluster, getattr(clients, "gojira", None))
    ask("secrets", config.sero_url, getattr(clients, "sero", None))
    ask("switchboard", cabal_enabled(config), getattr(clients, "cabal", None))
    ask("access", config.bab_url, getattr(clients, "bab", None))
    ask("models", config.models_gateway_url, getattr(clients, "models_gateway", None))
    tool_gateway = _tool_gateway_version(config, clients)
    if tool_gateway is not None:
        readers["tool-gateway"] = tool_gateway
    return readers


class ServiceVersions:
    """The releases the room's services run, read from the services and kept
    for `keep_s`.

    Every read runs at once on a thread of its own, and the page waits
    `wait_s` for the lot, so one slow service costs the page that and no
    more. A read never fails the page: no answer, an error or a late answer
    is None. A read still out when the next reading starts is not asked
    again, so a service that never answers holds one thread, not one more a
    minute. The caller holds no database session while this runs."""

    def __init__(self, *, keep_s: float = VERSIONS_KEEP_S, wait_s: float = VERSION_TIMEOUT_S) -> None:
        self._keep_s = keep_s
        self._wait_s = wait_s
        self._lock = threading.Lock()
        self._held: tuple[float, dict[str, str | None]] | None = None
        self._out: dict[str, threading.Thread] = {}

    def forget(self) -> None:
        """Drop the kept reading, so the next read asks the services."""
        with self._lock:
            self._held = None

    def read(self, config: Config, clients: Clients | None) -> dict[str, str | None]:
        """Card id to the release its service states, for the services asked."""
        # One reading at a time: a second caller waits for the first one's
        # answer and is handed it.
        with self._lock:
            if self._held is not None and time.monotonic() - self._held[0] < self._keep_s:
                return dict(self._held[1])
            found = self._ask(version_readers(config, clients))
            self._held = (time.monotonic(), found)
            return dict(found)

    def _ask(self, readers: dict[str, Callable[[], str | None]]) -> dict[str, str | None]:
        answers: dict[str, str | None] = {}

        def run(card: str, reader: Callable[[], str | None]) -> None:
            try:
                answers[card] = reader()
            except Exception:  # a line on a page, never a failure
                log.debug("version read failed: %s", card, exc_info=True)

        started: list[threading.Thread] = []
        for card, reader in readers.items():
            earlier = self._out.get(card)
            if earlier is not None and earlier.is_alive():
                continue
            thread = threading.Thread(target=run, args=(card, reader), daemon=True, name=f"service-version-{card}")
            self._out[card] = thread
            thread.start()
            started.append(thread)
        deadline = time.monotonic() + self._wait_s
        for thread in started:
            thread.join(max(0.0, deadline - time.monotonic()))
        # A copy: a read that comes back late writes to `answers`, not here.
        return {card: shown_version(answers.get(card)) for card in readers}


def _deploy_platform(config: Config, clients: Clients | None) -> AddonCard:
    base = {
        "id": "deployment",
        "name": "Deployment",
        "summary": "Turns each agent's repository into a running deployment and keeps it there.",
        "keys": ["gojira_cluster", "gojira_url", "gojira_token"],
        "owner": "deploy team",
    }
    if not config.gojira_cluster:
        return AddonCard(state="off", detail="No cluster configured; Create cannot run without it.", **base)
    ok = False
    if clients is not None:
        try:
            ok = clients.gojira.ping()
        except ClientError:
            ok = False
    if not ok:
        return AddonCard(state="error", detail="Configured, but the deploy service did not answer just now.", **base)
    return AddonCard(state="on", detail=f"Connected to {config.gojira_cluster}.", **base)


def _secrets(config: Config) -> AddonCard:
    base = {
        "id": "secrets",
        "name": "Secrets",
        "summary": "Holds each agent's secrets in OpenBao through sero and delivers them to its namespace.",
        "keys": ["sero_url", "sero_audience", "sero_namespace"],
    }
    if not config.sero_url:
        return AddonCard(state="off", detail="Not configured; agents keep secrets as plain Kubernetes Secrets.", **base)
    return AddonCard(state="on", detail=f"sero at {_place(config.sero_url)}.", **base)


def _observability(config: Config) -> AddonCard:
    base = {
        "id": "observability",
        "name": "Observability",
        "summary": "Dashboards, logs and alerts for every agent, linked from its page.",
        "keys": ["noto_url", "noto_project"],
    }
    if not (config.noto_url and config.noto_project):
        missing = [k for k, v in (("noto_url", config.noto_url), ("noto_project", config.noto_project)) if not v]
        return AddonCard(state="off", detail=f"Not configured ({', '.join(missing)} unset); agent pages show no dashboard link.", **base)
    return AddonCard(state="on", detail=f"Dashboards at {_place(config.noto_url)}.", **base)


def _switchboard(config: Config) -> AddonCard:
    base = {
        "id": "switchboard",
        "name": "Switchboard",
        "summary": "Lets agents find and ask each other, and registers each one in the directory.",
        "keys": ["cabal_url", "agent_endpoint_template", "CABAL_OPERATOR_TOKEN"],
        "owner": "orchestration team",
    }
    if cabal_enabled(config):
        return AddonCard(state="on", detail=f"Directory at {_place(config.cabal_url)}.", **base)
    if config.cabal_url and not os.environ.get("CABAL_OPERATOR_TOKEN"):
        return AddonCard(state="error", detail="URL set but the operator token is missing from the environment.", **base)
    return AddonCard(state="off", detail="Not configured; agents work alone.", **base)


def _tool_gateway(config: Config) -> AddonCard:
    base = {
        "id": "tool-gateway",
        "name": "Tool gateway",
        "summary": "Gives agents their tools behind one door, scoped per agent by grants.",
        "keys": ["liminal_url", "agentgateway_url", "agentgateway_ui_url"],
        "owner": "gateway team",
    }
    if config.agentgateway_url:
        # The gateway's own UI is linked only at an https address: the deployment puts it
        # behind a sign-in there, and a link to anything else is not one to offer.
        ui = config.agentgateway_ui_url.strip()
        return AddonCard(state="on", detail=f"agentgateway at {_place(config.agentgateway_url)}.",
                         url=ui if ui.startswith("https://") else None, **base)
    if not config.liminal_url:
        return AddonCard(state="off", detail="Not configured; agents are composed with no gateway block.", **base)
    return AddonCard(state="on", detail=f"Gateway at {_place(config.liminal_url)}.", **base)


def _memory(config: Config) -> AddonCard:
    return AddonCard(
        id="memory",
        name="Memory",
        summary="Each agent's own store of what it was taught and learned, kept on its volume.",
        state="on",
        detail="Built into the runtime; every composed agent has it.",
        keys=["runtime_image", "memory_replica_bucket"],
        owner="memory team",
        # Memory ships in the runtime, so its release is the runtime's.
        version=shown_version(runtime_version(config.runtime_image)) if config.runtime_image else None,
    )


def _models(config: Config, view: GatewayView | None) -> AddonCard:
    """The room's model gateway (kobo#390): on when the org names it, with
    what the connected providers put on it; `view` is the filler's reading
    (`model_providers.gateway_view`), None when the gateway is off."""
    base = {
        "id": "models",
        "name": "Models",
        "summary": "One place agents reach their models through, filled from the clouds the room connects.",
        "keys": ["models_gateway_url", "models_gateway_master_key_secret"],
    }
    if not config.models_gateway_url:
        return AddonCard(state="off", detail="Not configured; agents reach models with their own credentials.", **base)
    if view is None or not view.ready:
        return AddonCard(state="error", detail=f"Not reachable at {_place(config.models_gateway_url)}.", **base)
    providers = f"{view.providers} provider{'' if view.providers == 1 else 's'} connected"
    models = f"{view.models} model{'' if view.models == 1 else 's'} available"
    default = f", default {view.default_label}" if view.default_label else ", no default yet"
    return AddonCard(state="on", detail=f"{providers}, {models}{default}.", **base)


def _access(config: Config, clients: Clients | None) -> AddonCard:
    base = {
        "id": "access",
        "name": "Access",
        "summary": "Holds what each agent may do at each vendor and lends it a credential for an hour at a time.",
        "keys": ["bab_url", "KOBO_BAB_TOKEN"],
    }
    if not config.bab_url:
        return AddonCard(state="off", detail="Not configured; agents reach vendors through lanes only.", **base)
    bab = getattr(clients, "bab", None) if clients is not None else None
    if bab is None:
        return AddonCard(state="error", detail="Configured, but the room holds no console token for it (KOBO_BAB_TOKEN).", **base)
    if not bab.health():
        return AddonCard(state="error", detail="Configured, but the permission service did not answer just now.", **base)
    return AddonCard(state="on", detail=f"Permissions and leases through {_place(config.bab_url)}.", **base)


def addon_cards(
    config: Config, clients: Clients | None, *, models: GatewayView | None = None,
    versions: dict[str, str | None] | None = None,
) -> list[dict[str, Any]]:
    """Every add-on card, in the order the pane shows them. Never raises: a
    probe that fails is an `error` card, not a failed page. `models` is the
    model gateway's reading, made from the integration rows the route read
    before it let its session go. `versions` is `ServiceVersions.read`: the
    release each service stated, by card id; a card that is off shows none."""
    versions = versions or {}
    cards = (
        _deploy_platform(config, clients),
        _secrets(config),
        _observability(config),
        _switchboard(config),
        _tool_gateway(config),
        _access(config, clients),
        _memory(config),
        _models(config, models),
    )
    return [
        (card if card.version or card.state == "off" else replace(card, version=versions.get(card.id))).as_dict()
        for card in cards
    ]
