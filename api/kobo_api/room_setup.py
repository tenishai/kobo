"""What a new room asks before anything else: where its model is.

A room with no model offers nothing to build an agent on, so the Agents page
shows one short form in place of the empty list (`ui/src/pages/Setup.svelte`).
The form asks where the model is, a key when that place takes one, and which
of the models it found to offer. Finishing it does what an admin would do by
hand on two admin pages: connects the address as a model provider
(`kobo_api.self_hosted`, the Integrations page) and offers the chosen models
(`kobo_api.room_models`, the Models page). Nothing here is a second way to
keep a model; a room set up this way is edited on those pages afterwards.

The places offered are a hosted API taken by key, a model server on the
machine the room runs on (when the install says how the room reaches that
machine, `Config.local_models_host`), and any address that answers in the
OpenAI shape.
"""

from __future__ import annotations

from typing import Any

import httpx
from sqlalchemy.orm import Session

from kobo_api import admin_integrations, model_providers, room_models, self_hosted
from kobo_api.config import Config

KEY_NONE, KEY_NEEDED, KEY_OPTIONAL = "none", "needed", "optional"
# Anthropic lists its models to its own header, not to a Bearer token.
ANTHROPIC_VERSION = "2023-06-01"
MOST_MODELS = 20

# id, what the form calls it, the address (`{host}` is the machine the room runs on), the key.
_PLACES: tuple[tuple[str, str, str, str], ...] = (
    ("anthropic", "Anthropic", "https://api.anthropic.com", KEY_NEEDED),
    ("openai", "OpenAI", "https://api.openai.com", KEY_NEEDED),
    ("ollama", "Ollama on this machine", "http://{host}:11434", KEY_NONE),
    ("lm-studio", "LM Studio on this machine", "http://{host}:1234", KEY_NONE),
    ("other", "Another address", "", KEY_OPTIONAL),
)
# What each place's connection is called on the Integrations page.
_NAMES = {"anthropic": "Anthropic", "openai": "OpenAI", "ollama": "Ollama", "lm-studio": "LM Studio", "other": "Models"}


class SetupRefused(ValueError):
    """The form cannot go on; the message is the sentence the person reads."""


def places(config: Config) -> list[dict[str, str]]:
    """The places the form offers. One on "this machine" is offered only when
    the install told the room how to reach that machine."""
    host = (config.local_models_host or "").strip()
    out = []
    for place, label, address, key in _PLACES:
        if "{host}" in address:
            if not host:
                continue
            address = address.format(host=host)
        out.append({"id": place, "label": label, "address": address, "key": key})
    return out


def needed(session: Session, config: Config) -> bool:
    """Whether the room has no model to offer yet. Only a room with a model
    gateway offers models an admin connects; one without it offers the models
    its settings name, and has nothing to set up here."""
    return model_providers.gateway_on(config) and not room_models.enabled_entries(session, config)


def find(address: str, key: str | None, *, client: httpx.Client | None = None) -> dict[str, Any]:
    """Ask the address what it serves. Answers the address as the room will
    keep it and the model names, alphabetical. Raises `SetupRefused` when
    the address is not one, or nothing answers there. An address that answers
    but lists nothing gives an empty list: the person types the name."""
    try:
        base = self_hosted.normalize_base_url(address)
    except self_hosted.EndpointRefused as exc:
        raise SetupRefused(str(exc)) from None
    key = (key or "").strip() or None
    own = client is None
    client = client or self_hosted.http_client()
    try:
        try:
            resp = client.get(f"{base}/models", headers={"Authorization": f"Bearer {key}"} if key else {})
            if resp.status_code >= 400 and key:
                resp = client.get(f"{base}/models", headers={"x-api-key": key, "anthropic-version": ANTHROPIC_VERSION})
        except httpx.HTTPError as exc:
            raise SetupRefused(
                f"Nothing answered at {self_hosted.host_of(base)} ({type(exc).__name__}). "
                "Check the address, and that the model server is running."
            ) from None
    finally:
        if own:
            client.close()
    if resp.status_code in (401, 403):
        raise SetupRefused(f"{self_hosted.host_of(base)} refused the key. Check it and try again.")
    names = sorted(self_hosted._listed_ids(resp)) if resp.status_code < 400 else []
    return {"address": base, "host": self_hosted.host_of(base), "models": names}


def finish(session: Session, clients: Any, config: Config, *, place: str, address: str, key: str | None,
           models: list[str], actor: str, room_groups: list[str]) -> dict[str, Any]:
    """Connect the address and offer the chosen models. Answers which models
    answered a short test and are now offered, and which did not and why.
    Raises `SetupRefused` when nothing was connected or no model answered."""
    names = [m.strip() for m in models if m and m.strip()]
    if not names:
        raise SetupRefused("Pick at least one model.")
    if len(names) > MOST_MODELS:
        raise SetupRefused(f"Pick at most {MOST_MODELS} models here. More can be added on the Models page.")
    key = (key or "").strip()
    try:
        row = admin_integrations.connect(
            session, clients, config,
            vendor=self_hosted.VENDOR, name=_NAMES.get(place, _NAMES["other"]), base_access="read",
            credential="", address="", trust="untrusted", actor=actor, auth=self_hosted.AUTH,
            identity={"base_url": address, "models": "\n".join(names)},
            secrets={self_hosted.KEY_FIELD: key} if key else {}, groups=None, room_groups=room_groups,
        )
    except (admin_integrations.ConnectRefused, ValueError) as exc:
        raise SetupRefused(str(exc)) from None
    tested = list((row.spec or {}).get("models") or [])
    answering = [m for m in tested if m.get("ok")]
    failed = [{"name": m.get("name"), "reason": m.get("reason") or "it did not answer"} for m in tested if not m.get("ok")]
    if not answering:
        why = failed[0]["reason"] if failed else "it did not answer"
        raise SetupRefused(f"{names[0]} did not answer a short test: {why}")
    # A room's first models are offered as they connect; a room that already
    # had a model table has them added to it here.
    room_models.seed(session, config)
    room_models.apply_changes(
        session, config, clients,
        [{"id": self_hosted.catalogue_id(row.id, str(m["name"])), "enabled": True} for m in answering],
        bab=getattr(clients, "bab", None) if clients is not None else None, actor=actor,
    )
    return {"connection": row.id, "offered": [str(m["name"]) for m in answering], "failed": failed}
