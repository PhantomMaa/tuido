"""Plan and push a TODO.md board to a GitHub Issues repository."""

import os
import re
from dataclasses import dataclass
from pathlib import Path
from stat import S_IMODE
from tempfile import NamedTemporaryFile
from typing import Any

import click

from tuido.github import GitHubError, GitHubIssues
from tuido.models import Task
from tuido.parser import GITHUB_ISSUE_PREFIX, GITHUB_REPO_PATTERN

ISSUE_REF = re.compile(rf"({GITHUB_REPO_PATTERN})#([1-9][0-9]*)")


@dataclass
class IssueChange:
    line: int
    number: int | None
    before: dict[str, Any]
    fields: dict[str, Any]


def plan_push(client: GitHubIssues, lines: list[str], tasks: dict[int, Task]) -> tuple[list[IssueChange], list[Task]]:
    changes: list[IssueChange] = []
    skipped: list[Task] = []
    refs: dict[int, int] = {}
    seen: set[int] = set()

    # Validate all local bindings before making any API calls.
    for line, task in tasks.items():
        ref_count = len(re.findall(GITHUB_ISSUE_PREFIX, lines[line]))
        if task.github_issue is not None or ref_count:
            match = ISSUE_REF.fullmatch(task.github_issue or "")
            if ref_count != 1 or not match or match[1].lower() != client.repo.lower():
                raise GitHubError(f"Line {line + 1}: expected one Issue reference in {client.repo} (<!-- github: {client.repo}#123 -->).")
            number = int(match[2])
            if number in seen:
                raise GitHubError(f"Line {line + 1}: Issue #{number} is linked to more than one task.")
            seen.add(number)
            refs[line] = number
        if not task.title and (line in refs or task.column != "Closed"):
            raise GitHubError(f"Line {line + 1}: Issue title cannot be empty.")

    for line, task in tasks.items():
        number = refs.get(line)
        if number is None:
            if task.column == "Closed":
                skipped.append(task)
            else:
                fields: dict[str, Any] = {"title": task.title}
                if task.assignees:
                    fields["assignees"] = task.assignees
                changes.append(IssueChange(line, None, {}, fields))
            continue

        before = client.request("GET", number)
        if "pull_request" in before:
            raise GitHubError(f"Line {line + 1}: #{number} is a pull request, not an issue.")
        desired = {"title": task.title, "state": "closed" if task.column == "Closed" else "open"}
        if task.assignees:
            desired["assignees"] = sorted(task.assignees)
        actual = issue_fields(before, desired)
        diff = {key: value for key, value in desired.items() if actual[key] != value}
        if diff:
            changes.append(IssueChange(line, number, actual, diff))
    return changes, skipped


def issue_fields(issue: dict[str, Any], desired: dict[str, Any]) -> dict[str, Any]:
    actual = {key: issue.get(key) for key in desired}
    if "assignees" in desired:
        actual["assignees"] = sorted(user["login"].lower() for user in issue.get("assignees", []))
    return actual


def show_preview(repo: str, changes: list[IssueChange], skipped: list[Task], task_count: int) -> None:
    def assignees(names: list[str]) -> str:
        return " ".join(f"@{name}" for name in names) or "(none)"

    click.echo(f"GitHub Issues preview: {repo}")
    for task in skipped:
        click.echo(f"  Skip unlinked Closed task: {task.title}")
    for change in changes:
        if change.number is None:
            click.echo(f"  Create: {change.fields['title']} (assignees: {assignees(change.fields.get('assignees', []))})")
            continue
        click.echo(f"  Update #{change.number}: {change.before['title']}")
        for field, value in change.fields.items():
            old_value = change.before[field]
            if field == "assignees":
                old_value, value = assignees(old_value), assignees(value)
            click.echo(f"    {field}: {old_value} → {value}")
    click.echo(f"{len(changes)} to push, {len(skipped)} skipped, {task_count - len(changes) - len(skipped)} unchanged.")


def check_snapshot(path: Path, lines: list[str]) -> None:
    if path.read_bytes() != "".join(lines).encode("utf-8"):
        raise GitHubError(f"{path} changed during push; rerun after reviewing the file.")


def save_reference(path: Path, lines: list[str], index: int, reference: str) -> None:
    raw_line = lines[index]
    text = raw_line.rstrip("\r\n")
    end = len(text.rstrip())
    updated = f"{text[:end]} <!-- github: {reference} -->{raw_line[end:]}"
    check_snapshot(path, lines)
    # Replace atomically while retaining all other Markdown and the file mode.
    temp_path = None
    try:
        with NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as temp:
            temp_path = Path(temp.name)
            temp.write("".join([*lines[:index], updated, *lines[index + 1 :]]).encode("utf-8"))
            temp_path.chmod(S_IMODE(path.stat().st_mode))
        check_snapshot(path, lines)
        temp_path.replace(path)
        lines[index] = updated
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def run_github_push(repo: str, path: Path, lines: list[str], tasks: dict[int, Task], *, dry_run: bool) -> int:
    if not re.fullmatch(GITHUB_REPO_PATTERN, repo) or repo.split("/")[1] in {".", ".."}:
        click.echo("Error: remote.github_repo must be in OWNER/REPO format.", err=True)
        return 1
    client = GitHubIssues(repo)
    try:
        path = path.resolve()
        changes, skipped = plan_push(client, lines, tasks)
        show_preview(repo, changes, skipped, len(tasks))
        if dry_run or not changes or not click.confirm("Push these changes to GitHub?"):
            return 0
        if any(change.number is None for change in changes) and not os.access(path.parent, os.W_OK):
            raise GitHubError(f"Cannot save Issue references: {path.parent} is not writable.")

        for change in changes:
            check_snapshot(path, lines)
            if change.number is None:
                try:
                    issue = client.request("POST", payload=change.fields)
                    number = issue.get("number")
                    if type(number) is not int or number < 1:
                        raise GitHubError("GitHub did not return an Issue number.")
                except GitHubError as exc:
                    raise GitHubError(
                        f"Create failed on line {change.line + 1}: {exc}\nCheck {repo} for a newly created issue before retrying."
                    ) from exc
                reference = f"{repo}#{number}"
                try:
                    save_reference(path, lines, change.line, reference)
                except (OSError, GitHubError) as exc:
                    raise GitHubError(
                        f"Created {reference} but could not save the reference. Add <!-- github: {reference} --> to line {change.line + 1} before retrying: {exc}"
                    ) from exc
                click.echo(f"Created {reference}")
            else:
                number = change.number
                issue = client.request("PATCH", number, payload=change.fields)

            # GitHub may silently ignore assignees who cannot be assigned in the repo.
            expected = change.fields.copy()
            if "assignees" in expected:
                expected["assignees"] = sorted(expected["assignees"])
            actual = issue_fields(issue, expected)
            if actual != expected:
                mismatches = ", ".join(key for key in expected if actual[key] != expected[key])
                raise GitHubError(f"{repo}#{number}: GitHub did not apply {mismatches}. Check the repository permissions and assignee logins.")
            if change.number is not None:
                click.echo(f"Updated {repo}#{number}")
    except (OSError, GitHubError) as exc:
        click.echo(f"Error: {exc}", err=True)
        return 1
    return 0
