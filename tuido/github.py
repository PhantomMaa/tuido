"""GitHub Issues API using the user's existing gh authentication."""

import json
import os
import subprocess
from typing import Any


class GitHubError(Exception):
    """An issue sync request could not be completed."""


class GitHubIssues:
    def __init__(self, repo: str):
        self.repo = repo

    def request(self, method: str, number: int | None = None, *, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        endpoint = f"repos/{self.repo}/issues"
        if number is not None:
            endpoint += f"/{number}"
        command = ["gh", "api", "--hostname", "github.com", "--method", method, endpoint]
        if payload is not None:
            command.extend(["--input", "-"])
        try:
            result = subprocess.run(
                command,
                input=json.dumps(payload) if payload is not None else "",
                capture_output=True,
                text=True,
                timeout=30,
                env={**os.environ, "GH_PROMPT_DISABLED": "1"},
            )
        except FileNotFoundError as exc:
            raise GitHubError("Install GitHub CLI (gh) and run gh auth login --hostname github.com.") from exc
        except subprocess.TimeoutExpired as exc:
            raise GitHubError(f"GitHub request timed out: {method} {endpoint}") from exc
        except OSError as exc:
            raise GitHubError(f"Could not run gh: {exc}") from exc
        if result.returncode != 0:
            raise GitHubError(result.stderr.strip() or f"GitHub request failed: {method} {endpoint}")
        try:
            issue = json.loads(result.stdout)
        except ValueError as exc:
            raise GitHubError(f"Invalid GitHub response: {method} {endpoint}") from exc
        if not isinstance(issue, dict):
            raise GitHubError(f"Invalid GitHub response: {method} {endpoint}")
        return issue
