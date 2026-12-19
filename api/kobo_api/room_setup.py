"""What a new room asks before anything else: where its model is.

A room with no model offers nothing to build an agent on, so the Agents page
shows one short form in place of the empty list (`ui/src/pages/Setup.svelte`).
The form offers two ways, because there are two: a key from a company that
runs models (the use is billed to that account), or a model the person runs
themselves. It then asks for one model to start with. Finishing it does what
an admin would do by hand on two admin pages: connects the address as a model
provider (`kobo_api.self_hosted`, the Integrations page) and offers the chosen
model (`kobo_api.room_models`, the Models page). Nothing here is a second way
to keep a model; a room set up this way is edited on those pages afterwards,
and the form opened again adds a model to what it connected before.

The places behind the two ways: a hosted API taken by key, told apart by how
its keys begin so the form never asks which company; a model server on the
machine the room runs on, which the room looks for itself (when the install
says how the room reaches that machine, `Config.local_models_host`); and any
address that answers in the OpenAI shape.
"""

from __future__ import annotations

import json
import re
from typing import Any

import httpx
from sqlalchemy.orm import Session

from kobo_api import admin_integrations, model_providers, room_models, self_hosted
from kobo_api.clients import ClientError
from kobo_api.config import Config
from kobo_api.models import AdminIntegration

KEY_NONE, KEY_NEEDED, KEY_OPTIONAL = "none", "needed", "optional"
# The form's two ways, and the one place behind the second that is typed in.
KIND_KEY, KIND_LOCAL, KIND_ADDRESS = "key", "local", "address"
# Anthropic lists its models to its own header, not to a Bearer token.
ANTHROPIC_VERSION = "2023-06-01"
MOST_MODELS = 20
# Looking for a model server on this machine is a quick knock, not a wait.
LOOK_TIMEOUT = httpx.Timeout(4.0, connect=2.0)

# `{host}` in an address is the machine the room runs on. `key_prefix` is how
# the company's keys begin (the longest match names the company); `key_url`
# is where a person makes one.
_PLACES: tuple[dict[str, str], ...] = (
    {"id": "anthropic", "label": "Anthropic", "address": "https://api.anthropic.com", "key": KEY_NEEDED,
     "kind": KIND_KEY, "key_prefix": "sk-ant-", "key_url": "https://console.anthropic.com/settings/keys"},
    {"id": "openai", "label": "OpenAI", "address": "https://api.openai.com", "key": KEY_NEEDED,
     "kind": KIND_KEY, "key_prefix": "sk-", "key_url": "https://platform.openai.com/api-keys"},
    {"id": "ollama", "label": "Ollama", "address": "http://{host}:11434", "key": KEY_NONE, "kind": KIND_LOCAL},
    {"id": "lm-studio", "label": "LM Studio", "address": "http://{host}:1234", "key": KEY_NONE, "kind": KIND_LOCAL},
    {"id": "other", "label": "Another address", "address": "", "key": KEY_OPTIONAL, "kind": KIND_ADDRESS},
)
# Names a hosted list carries that are not models an agent can talk to.
_NOT_CHAT = ("embed", "tts", "whisper", "dall-e", "image", "audio", "realtime", "moderation", "transcribe",
             "davinci", "babbage", "sora")
_PLAIN_GPT = re.compile(r"gpt-(\d+(?:\.\d+)?)")


class SetupRefused(ValueError):
    """The form cannot go on; the message is the sentence the person reads."""


def places(config: Config) -> list[dict[str, str]]:
    """The places behind the form's two ways. One on "this machine" is
    offered only when the install told the room how to reach that machine."""
    host = (config.local_models_host or "").strip()
    out = []
    for place in _PLACES:
        address = place["address"]
        if "{host}" in address:
            if not host:
                continue
            address = address.format(host=host)
        out.append({"key_prefix": "", "key_url": "", **place, "address": address})
    return out


def needed(session: Session, config: Config) -> bool:
    """Whether the room has no model to offer yet. Only a room with a model
    gateway offers models an admin connects; one without it offers the models
    its settings name, and has nothing to set up here."""
    return model_providers.gateway_on(config) and not room_models.enabled_entries(session, config)


def suggest(place: str, listed: list[str]) -> str | None:
    """The model the form starts on, from the names in the order the place
    gave them: the middle of Anthropic's range (it lists the newest first),
    OpenAI's newest plain GPT, otherwise the first."""
    if not listed:
        return None
    if place == "anthropic":
        return next((m for m in listed if "sonnet" in m), listed[0])
    if place == "openai":
        plain = [(float(hit.group(1)), m) for m in listed if (hit := _PLAIN_GPT.fullmatch(m))]
        return max(plain)[1] if plain else listed[0]
    return listed[0]


def _talkers(listed: list[str]) -> list[str]:
    """The listed names an agent can talk to. A list that would be emptied
    is left whole: the person knows their own server."""
    kept = [m for m in listed if not any(word in m.lower() for word in _NOT_CHAT)]
    return kept or listed


def find(address: str, key: str | None, *, place: str = "", client: httpx.Client | None = None,
         timeout: httpx.Timeout | None = None) -> dict[str, Any]:
    """Ask the address what it serves. Answers the address as the room will
    keep it, the model names an agent can talk to, alphabetical, and the one
    the form starts on. Raises `SetupRefused` when the address is not one, or
    nothing answers there. An address that answers but lists nothing gives an
    empty list: the person types the name."""
    try:
        base = self_hosted.normalize_base_url(address)
    except self_hosted.EndpointRefused as exc:
        raise SetupRefused(str(exc)) from None
    key = (key or "").strip() or None
    own = client is None
    client = client or self_hosted.http_client()
    more = {"timeout": timeout} if timeout is not None else {}
    try:
        try:
            resp = client.get(f"{base}/models", headers={"Authorization": f"Bearer {key}"} if key else {}, **more)
            if resp.status_code >= 400 and key:
                resp = client.get(f"{base}/models", headers={"x-api-key": key, "anthropic-version": ANTHROPIC_VERSION}, **more)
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
    listed = _talkers(self_hosted._listed_ids(resp)) if resp.status_code < 400 else []
    return {"address": base, "host": self_hosted.host_of(base), "models": sorted(listed), "suggested": suggest(place, listed)}


def look(config: Config) -> list[dict[str, Any]]:
    """Knock on each model server the room knows on the machine it runs on.
    Answers the ones that answered, each with what `find` says of it. None
    answering is an empty list, not an error: the form says what to start."""
    out = []
    for place in places(config):
        if place["kind"] != KIND_LOCAL:
            continue
        try:
            found = find(place["address"], None, place=place["id"], timeout=LOOK_TIMEOUT)
        except SetupRefused:
            continue
        out.append({"id": place["id"], "label": place["label"], **found})
    return out


def _name(place: str, base: str) -> str:
    """What the connection is called on the Integrations page: the place's
    own name, or the host of an address the person typed."""
    known = next((p["label"] for p in _PLACES if p["id"] == place and p["kind"] != KIND_ADDRESS), None)
    return known or self_hosted.host_of(base)


def _kept(session: Session, place: str, base: str) -> AdminIntegration | None:
    """The connection the form made for this place before, at this address."""
    row = session.get(AdminIntegration, self_hosted.row_id(_name(place, base)))
    spec = (row.spec or {}) if row is not None else {}
    return row if spec.get("auth") == self_hosted.AUTH and spec.get("base_url") == base else None


def held(session: Session, config: Config) -> list[str]:
    """The key places the room already holds a key for: the form opened
    again does not ask for it twice."""
    out = []
    for place in places(config):
        if place["kind"] != KIND_KEY:
            continue
        row = _kept(session, place["id"], self_hosted.normalize_base_url(place["address"]))
        if row is not None and row.credential_ref:
            out.append(place["id"])
    return out


def kept_key(session: Session, clients: Any, place: str, address: str) -> str | None:
    """The key the room keeps for this place at this address, or `None`."""
    try:
        row = _kept(session, place, self_hosted.normalize_base_url(address))
    except self_hosted.EndpointRefused:
        return None
    if row is None or not row.credential_ref:
        return None
    try:
        return self_hosted.read_key(getattr(clients, "kubectl", None) if clients is not None else None, row.credential_ref)
    except ClientError:
        return None


def finish(session: Session, clients: Any, config: Config, *, place: str, address: str, key: str | None,
           models: list[str], actor: str, room_groups: list[str]) -> dict[str, Any]:
    """Connect the address and offer the chosen models. Answers which models
    answered a short test and are now offered, and which did not and why.
    A place the form connected before keeps the models it had, and its key
    when none is given: the form opened again adds to it. Raises
    `SetupRefused` when nothing was connected or no chosen model answered."""
    names = list(dict.fromkeys(m.strip() for m in models if m and m.strip()))
    if not names:
        raise SetupRefused("Pick a model.")
    if len(names) > MOST_MODELS:
        raise SetupRefused(f"Pick at most {MOST_MODELS} models here. More can be added on the Models page.")
    try:
        base = self_hosted.normalize_base_url(address)
    except self_hosted.EndpointRefused as exc:
        raise SetupRefused(str(exc)) from None
    key = (key or "").strip()
    lines, identity = list(names), {"base_url": address}
    before = _kept(session, place, base)
    if before is not None:
        spec = before.spec or {}
        had = [m for m in spec.get("models") or [] if m.get("name") and m["name"] not in names]
        lines = [f"{m['name']} = {m['label']}" if m.get("label") not in (None, m["name"]) else m["name"] for m in had] + lines
        if spec.get("options"):
            identity["options"] = json.dumps(spec["options"])
        key = key or kept_key(session, clients, place, address) or ""
    identity["models"] = "\n".join(lines)
    try:
        row = admin_integrations.connect(
            session, clients, config,
            vendor=self_hosted.VENDOR, name=_name(place, base), base_access="read",
            credential="", address="", trust="untrusted", actor=actor, auth=self_hosted.AUTH,
            identity=identity, secrets={self_hosted.KEY_FIELD: key} if key else {}, groups=None, room_groups=room_groups,
        )
    except (admin_integrations.ConnectRefused, ValueError) as exc:
        said = str(exc)
        raise SetupRefused(said[:1].upper() + said[1:]) from None
    tested = [m for m in (row.spec or {}).get("models") or [] if m.get("name") in names]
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
