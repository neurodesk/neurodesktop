"""Provider-instance ownership and persistent T3 settings preparation."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
import json
import os
from pathlib import Path
import tempfile
from typing import Protocol


class SettingsPolicy(Protocol):
    """The paths provider preparation needs from the server policy."""

    @property
    def base_dir(self) -> Path: ...

    @property
    def provider_bin(self) -> Path: ...


@dataclass(frozen=True)
class ProviderSeed:
    """A provider instance the image seeds into T3's settings.

    The driver name doubles as the instance id. A missing launcher lets T3
    install and update its own runtime in the user profile.
    """

    driver: str
    launcher: str | None
    # T3 ships some drivers disabled, so their instances need an explicit flag.
    disabled_by_default: bool = False
    # Legacy ``providers.<driver>`` blobs that hold no user configuration.
    # T3 writes ``{"enabled": false}`` for its own default-off drivers.
    inert_legacy: tuple[Mapping[str, object], ...] = ()
    # Earlier images wrote this driver's default into ``providers.<driver>``.
    # Only such a driver can own an entry matching the config seeded below;
    # for every other driver an identical entry was authored by the user.
    promotes_image_default: bool = False
    setup_mode: str | None = None

    def binary_config(self, provider_bin: Path) -> dict[str, str]:
        return (
            {"binaryPath": str(provider_bin / self.launcher)} if self.launcher else {}
        )

    def instance(self, provider_bin: Path) -> dict[str, object]:
        config = self.binary_config(provider_bin)
        if self.setup_mode is not None:
            config["setupMode"] = self.setup_mode
        instance: dict[str, object] = {"driver": self.driver}
        if self.disabled_by_default:
            instance["enabled"] = True
        instance["config"] = config
        return instance

    def prepare_instance(
        self,
        instances: Mapping[str, object],
        providers: Mapping[str, object],
        provider_bin: Path,
    ) -> dict[str, object] | None:
        current = instances.get(self.driver)
        if self.setup_mode is not None and isinstance(current, dict):
            previous: dict[str, object] = {
                "driver": self.driver,
                "config": self.binary_config(provider_bin),
            }
            # T3 can write the enabled flag back when saving a seeded instance.
            if current.get("enabled") is True:
                previous["enabled"] = True
            if current == previous:
                return {**current, **self.instance(provider_bin)}
        if self.is_user_owned(instances, providers, provider_bin):
            return None
        return self.instance(provider_bin)

    def is_user_owned(
        self,
        instances: Mapping[str, object],
        providers: Mapping[str, object],
        provider_bin: Path,
    ) -> bool:
        if self.driver in instances:
            return True
        if any(
            isinstance(instance, dict) and instance.get("driver") == self.driver
            for instance in instances.values()
        ):
            return True
        if self.driver not in providers:
            return False
        legacy = providers[self.driver]
        if self.promotes_image_default and legacy == self.binary_config(provider_bin):
            return False
        return legacy not in self.inert_legacy


CODEX_SEED = ProviderSeed(
    "codex", "codex", promotes_image_default=True, setup_mode="existing"
)
PROVIDER_SEEDS = (
    CODEX_SEED,
    ProviderSeed("claudeAgent", "claude"),
    ProviderSeed("antigravity", None, disabled_by_default=True),
    ProviderSeed(
        "opencode",
        "opencode",
        disabled_by_default=True,
        inert_legacy=({}, {"enabled": False}),
    ),
)


def prepare_startup_settings(policy: SettingsPolicy) -> None:
    """Seed absent providers without overriding user settings or update preferences."""
    directory = policy.base_dir / "userdata"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = directory / "settings.json"
    settings: object
    try:
        settings = json.loads(target.read_text())
    except FileNotFoundError:
        settings = {}
    except (ValueError, UnicodeError):
        return  # Let T3 report malformed user settings without replacing them.
    if not isinstance(settings, dict):
        return
    instances = settings.get("providerInstances", {})
    providers = settings.get("providers", {})
    if (
        isinstance(instances, dict)
        and isinstance(providers, dict)
        and all(isinstance(instance, dict) for instance in instances.values())
    ):
        seeded = {}
        for seed in PROVIDER_SEEDS:
            instance = seed.prepare_instance(instances, providers, policy.provider_bin)
            if instance is not None:
                seeded[seed.driver] = instance
        if seeded:
            updated = {**instances, **seeded}
            settings["providerInstances"] = updated
            # Managed Codex accounts can reject T3's full-access turn even
            # after a successful probe. Seed the shared new-chat default only
            # during setup or migration, preserving later resets in T3.
            codex = updated.get("codex", {})
            if (
                codex.get("driver") == "codex"
                and codex.get("enabled", True)
                and codex.get("config")
                == CODEX_SEED.instance(policy.provider_bin)["config"]
            ):
                settings.setdefault("defaultRuntimeMode", "auto-accept-edits")
            _write_settings(directory, settings)


def _write_settings(directory: Path, settings: Mapping[str, object]) -> None:
    target = directory / "settings.json"
    descriptor, name = tempfile.mkstemp(prefix=".settings-", dir=directory)
    try:
        with os.fdopen(descriptor, "w") as stream:
            json.dump(settings, stream, indent=2)
            stream.write("\n")
        os.replace(name, target)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(name)
