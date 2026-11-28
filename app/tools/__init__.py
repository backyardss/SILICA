"""Tool registry.

Every tool declares its name, description, input schema, output format,
required permission, execution method, timeout, environment, error behaviour,
and whether it can cause external or irreversible effects.

Tools flagged `effects=True` are never executed without explicit human
approval (see orchestrator). Retrieved web content is treated as untrusted
data: it is returned and stored as data, never interpreted as instructions.
"""
from __future__ import annotations

from typing import Any, Awaitable, Callable

from .base import Tool, ToolContext, ToolResult
from .research import (ToolFetchPage, ToolSearchWeb, ToolWikipedia,
                       ToolScholarly, ToolWorldBank)
from .analysis import (ToolCalc, ToolTable, ToolCompare, ToolSupplierCost)
from .development import ToolWriteFile, ToolReadFile, ToolRunTests, ToolBuildSite
from .webapp import ToolBuildWebApp, ToolVerifyArtifact
from .artifacts import ToolBuildArtifact
from .business import (ToolBusinessModel, ToolDraftCommunication, ToolInventoryTrack,
                        ToolRequestHumanAction)
from .outbound import (ToolPublishSite, ToolSendEmail, ToolPurchaseOrder,
                       ToolRegisterBusiness)
from .connectors import (ToolPushToGithub, ToolDeployRender, ToolWordpressPublish,
                         ToolConnectorStatus, ToolRequestCredential)
from .marketing import (ToolResearchAds, ToolSocialInsights, ToolLaunchAdCampaign,
                         ToolFindBuyers)

_ALL: list[Tool] = [
    # research
    ToolSearchWeb(), ToolFetchPage(), ToolWikipedia(), ToolScholarly(), ToolWorldBank(),
    # analysis
    ToolCalc(), ToolTable(), ToolCompare(), ToolSupplierCost(),
    # development
    ToolWriteFile(), ToolReadFile(), ToolRunTests(), ToolBuildSite(),
    ToolBuildWebApp(), ToolVerifyArtifact(), ToolBuildArtifact(),
    # business operations
    ToolBusinessModel(), ToolDraftCommunication(), ToolInventoryTrack(),
    ToolRequestHumanAction(),
    # outbound: these declare effects=True and are gated on operator approval
    ToolPublishSite(), ToolSendEmail(), ToolPurchaseOrder(), ToolRegisterBusiness(),
    # connectors: put the work live on real services (effects=True, gated)
    ToolPushToGithub(), ToolDeployRender(), ToolWordpressPublish(),
    ToolConnectorStatus(), ToolRequestCredential(),
    # marketing: find and reach buyers (campaigns are created paused)
    ToolResearchAds(), ToolSocialInsights(), ToolFindBuyers(),
    ToolLaunchAdCampaign(),
]


class Registry:
    def __init__(self, tools: list[Tool] | None = None):
        self._tools = {t.name: t for t in (tools if tools is not None else _ALL)}

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def names(self) -> list[str]:
        return sorted(self._tools)

    def add(self, tool: Tool) -> None:
        """Register a tool at runtime. Used for approved generated tools."""
        self._tools[tool.name] = tool

    def all(self) -> list[Tool]:
        return list(self._tools.values())

    def descriptors(self, permissions: dict[str, bool] | None = None) -> list[dict[str, Any]]:
        perms = permissions or {}
        out = []
        for t in self.all():
            allowed = perms.get(t.name, t.default_enabled)
            out.append({**t.descriptor(), "enabled": bool(allowed)})
        return out


__all__ = [
    "Tool", "ToolContext", "ToolResult", "Registry",
    "ToolSearchWeb", "ToolFetchPage", "ToolWikipedia", "ToolScholarly", "ToolWorldBank",
    "ToolCalc", "ToolTable", "ToolCompare", "ToolSupplierCost",
    "ToolWriteFile", "ToolReadFile", "ToolRunTests", "ToolBuildSite",
    "ToolBusinessModel", "ToolDraftCommunication", "ToolInventoryTrack",
    "ToolRequestHumanAction",
    "ToolPublishSite", "ToolSendEmail", "ToolPurchaseOrder", "ToolRegisterBusiness",
]
