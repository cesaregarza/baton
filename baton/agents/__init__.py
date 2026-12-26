"""Agents compose permissions, mailbox access, and thread access."""

from .agent import Agent
from .permissions import Capability, Permissions

__all__ = ["Agent", "Capability", "Permissions"]
