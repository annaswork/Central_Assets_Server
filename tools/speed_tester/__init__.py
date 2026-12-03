"""Standalone WebUI load-testing and server health monitoring suite for large-scale deployments."""

from tools.speed_tester.app import app, create_speed_tester_app

__all__ = ["app", "create_speed_tester_app"]
