"""Provider adapters, looked up by the `adapter` field of the registry."""

from __future__ import annotations

from tierhopper.adapters.base import AdapterError, ProviderAdapter


def get_adapter(name: str) -> ProviderAdapter:
    if name == "modal":
        from tierhopper.adapters.modal_adapter import ModalAdapter

        return ModalAdapter()
    if name == "kaggle":
        from tierhopper.adapters.kaggle_adapter import KaggleAdapter

        return KaggleAdapter()
    if name == "lightning":
        from tierhopper.adapters.lightning_adapter import LightningAdapter

        return LightningAdapter()
    if name == "runpod":
        from tierhopper.adapters.runpod_adapter import RunPodAdapter

        return RunPodAdapter()
    if name == "vast":
        from tierhopper.adapters.vast_adapter import VastAdapter

        return VastAdapter()
    raise AdapterError(f"no adapter named {name!r}")


IMPLEMENTED = {"modal", "kaggle", "lightning", "runpod", "vast"}
DOCKER_READY: set[str] = set()  # can give a job a working Docker daemon (tierhopper.yaml `docker: true`)
SECRETS_READY = {"lightning", "runpod", "vast"}  # can hand a job its secrets (tierhopper.yaml `secrets:`)

__all__ = ["DOCKER_READY", "IMPLEMENTED", "SECRETS_READY", "AdapterError", "ProviderAdapter", "get_adapter"]
