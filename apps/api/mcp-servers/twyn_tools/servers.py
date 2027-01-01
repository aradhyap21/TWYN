"""Incident-scoped MCP servers. Fix tools describe changes for the existing twin and gate."""

import asyncio
import os

from mcp.server.fastmcp import FastMCP

from twyn_tools.contracts import Target, action_payload
from twyn_tools.sources import Fixture, Kubernetes, error_rate, log_signals


def k8s_server(target: Target, source: Fixture | Kubernetes) -> FastMCP:
    server = FastMCP("k8s-tools")

    @server.tool()
    async def read_pods() -> dict[str, object]:
        return await asyncio.to_thread(source.pods)

    @server.tool()
    async def read_logs() -> dict[str, object]:
        return await log_signals(source)

    @server.tool()
    async def read_events() -> dict[str, object]:
        return await asyncio.to_thread(source.events)

    @server.tool()
    def restart_pod() -> dict[str, object]:
        return action_payload(target, "restart_pod", 0)

    @server.tool()
    def rollback_deployment() -> dict[str, object]:
        return action_payload(target, "rollback_deployment", 0)

    @server.tool()
    async def scale() -> dict[str, object]:
        pods = await read_pods()
        return action_payload(target, "scale", pods["replicas"])

    @server.tool()
    def patch_config() -> dict[str, object]:
        return action_payload(target, "patch_config", 0)

    return server


def metrics_server(source: Fixture | Kubernetes) -> FastMCP:
    server = FastMCP("metrics-tools")

    @server.tool()
    async def query_error_rate() -> dict[str, object]:
        return await error_rate(source)

    return server


def scoped_servers(target: Target, source=None):
    if source is None:
        backend = os.getenv("TWYN_TWIN_BACKEND", "fake").lower()
        if backend not in {"fake", "kube"}:
            raise ValueError("Unknown twin backend")
        source = Kubernetes(target) if backend == "kube" else Fixture()
    return k8s_server(target, source), metrics_server(source)


if __name__ == "__main__":
    import sys

    target = Target(
        service=os.environ["TWYN_AGENT_SERVICE"],
        cluster=os.getenv("TWYN_PROD_CLUSTER", "twyn-prod"),
        namespace=os.getenv("TWYN_WORKLOAD_NAMESPACE", "production"),
    )
    k8s, metrics = scoped_servers(target)
    {"k8s-tools": k8s, "metrics-tools": metrics}[sys.argv[1]].run(transport="stdio")
