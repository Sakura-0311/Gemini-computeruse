"""The repository's single MCP listener and V2 reverse-forward definition."""

from dataclasses import dataclass
import json
from pathlib import Path


_REPO_CONFIG_PATH = Path(__file__).resolve().parents[2] / "mcp-endpoint.json"
_PKG_CONFIG_PATH = Path(__file__).with_name("mcp-endpoint.json")
CONFIG_PATH = _REPO_CONFIG_PATH if _REPO_CONFIG_PATH.is_file() else _PKG_CONFIG_PATH


@dataclass(frozen=True)
class Endpoint:
    bind_host: str
    bind_port: int
    tunnel_host: str
    tunnel_port: int
    path: str

    @property
    def loopback(self) -> tuple[str, int]:
        return self.bind_host, self.bind_port

    @property
    def forward(self) -> str:
        return f"{self.tunnel_host}:{self.tunnel_port}:{self.bind_host}:{self.bind_port}"

    @property
    def local_url(self) -> str:
        return f"http://{self.bind_host}:{self.bind_port}{self.path}"


def load_endpoint(path: Path = CONFIG_PATH) -> Endpoint:
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(value, dict):
            raise ValueError
        bind_host, tunnel_host = value["bind_host"], value["tunnel_host"]
        bind_port, tunnel_port, endpoint_path = value["bind_port"], value["tunnel_port"], value["path"]
        if (bind_host != "127.0.0.1" or tunnel_host != "127.0.0.1"
                or type(bind_port) is not int or not 1 <= bind_port <= 65535
                or type(tunnel_port) is not int or not 1 <= tunnel_port <= 65535
                or bind_port == tunnel_port or endpoint_path != "/mcp"):
            raise ValueError
        return Endpoint(bind_host, bind_port, tunnel_host, tunnel_port, endpoint_path)
    except (OSError, UnicodeError, json.JSONDecodeError, KeyError, TypeError, ValueError) as error:
        raise ValueError("mcp-endpoint.json must define one IPv4 loopback MCP endpoint and its V2 forward.") from error


ENDPOINT = load_endpoint()
