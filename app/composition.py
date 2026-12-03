"""Build one production model and share its budget across selection and editing."""

from pathlib import Path


def production_gateway(root: Path, provider: str):
    from .infrastructure.request_budget import RequestBudget

    if provider == "glm":
        from .infrastructure.model_gateway import Gateway

        gateway = Gateway(root)
    elif provider == "luna":
        from .infrastructure.luna import LunaGateway

        gateway = LunaGateway(root)
    else:
        raise ValueError(f"Unknown production provider: {provider}")
    if gateway.case_budget is None:
        gateway.case_budget = RequestBudget(root / "case.sqlite", "case", 17, 122000)
    return gateway
