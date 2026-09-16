"""flexlm_mcp — read a FlexLM / FlexNet license server through MCP, and find wasted seats."""

__version__ = "0.1.0"

from .parser import parse_lmstat, LmstatReport, Feature, Checkout  # noqa: F401
from .analysis import all_findings, summarize, Finding  # noqa: F401
