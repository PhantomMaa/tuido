"""Offline tests for GitHub Issue push and CLI dispatch."""

import json
import subprocess
from unittest.mock import Mock

import pytest
from click.testing import CliRunner

from tuido.github import GitHubError, GitHubIssues
from tuido.main import cli, main
from tuido.parser import parse_todo_file


REPO = "acme/backend"
HEADER = f"---\nremote:\n  provider: github\n  github_repo: {REPO}\n---\n"


@pytest.fixture
def board_file(tmp_path):
    path = tmp_path / "TODO.md"
    path.write_text(HEADER, encoding="utf-8")
    return path


@pytest.fixture
def request_issue(monkeypatch):
    request = Mock(spec=GitHubIssues(REPO).request)
    monkeypatch.setattr(GitHubIssues, "request", request)
    return request


def invoke(path, *args, input=None):
    return CliRunner().invoke(cli, ["--path", str(path), *args], input=input, standalone_mode=False)


def issue(title, state="open", assignees=(), number=42):
    return {"number": number, "title": title, "state": state, "assignees": [{"login": login} for login in assignees]}


def test_create_writeback_and_repeat_push(board_file, request_issue):
    original = (HEADER + "\n# Keep my heading\n\n## Todo\n  - New @alice #bug !P1  \n\n## Closed\n- Local history").replace("\n", "\r\n")
    board_file.write_bytes(original.encode())
    request_issue.return_value = issue("New", assignees=["Alice"])

    result = invoke(board_file, "push", input="y\n")
    assert result.return_value == 0, result.output
    assert "Skip unlinked Closed task: Local history" in result.output
    assert board_file.read_bytes() == original.replace("!P1  ", f"!P1 <!-- github: {REPO}#42 -->  ").encode()
    request_issue.assert_called_once_with("POST", payload={"title": "New", "assignees": ["alice"]})

    request_issue.reset_mock()
    result = invoke(board_file, "push")
    assert result.return_value == 0, result.output
    assert "1 unchanged" in result.output
    request_issue.assert_called_once_with("GET", 42)


@pytest.mark.parametrize(
    ("column", "current", "desired"),
    [("Closed", "open", "closed"), ("Active", "closed", "open")],
)
def test_close_and_reopen_with_title_and_assignees(board_file, request_issue, column, current, desired):
    board_file.write_text(HEADER + f"\n## {column}\n- Renamed @alice @bob <!-- github: {REPO}#42 -->\n")
    request_issue.side_effect = [issue("Old", current, ["Alice", "carol"]), issue("Renamed", desired, ["bob", "alice"])]

    result = invoke(board_file, "push", input="y\n")
    assert result.return_value == 0, result.output
    assert f"state: {current} → {desired}" in result.output
    assert "assignees: @alice @carol → @alice @bob" in result.output
    request_issue.assert_called_with("PATCH", 42, payload={"title": "Renamed", "state": desired, "assignees": ["alice", "bob"]})


def test_no_local_assignee_keeps_remote_assignees(board_file, request_issue):
    board_file.write_text(HEADER + f"\n## Done\n- Renamed <!-- github: {REPO}#42 -->\n")
    request_issue.side_effect = [issue("Old", assignees=["alice"]), issue("Renamed", assignees=["alice"])]

    result = invoke(board_file, "push", input="y\n")
    assert result.return_value == 0, result.output
    request_issue.assert_called_with("PATCH", 42, payload={"title": "Renamed"})


@pytest.mark.parametrize(("args", "answer"), [(["--dry-run"], None), ([], "n\n")])
def test_preview_is_read_only(board_file, request_issue, args, answer):
    original = HEADER + f"\n## Todo\n- New\n\n## Closed\n- Linked <!-- github: {REPO}#42 -->\n"
    board_file.write_text(original)
    request_issue.return_value = issue("Linked")

    result = invoke(board_file, "push", *args, input=answer)
    assert result.return_value == 0, result.output
    assert "Create: New" in result.output
    assert "state: open → closed" in result.output
    assert board_file.read_text() == original
    request_issue.assert_called_once_with("GET", 42)


@pytest.mark.parametrize(
    "lines",
    [
        "- Other repo <!-- github: acme/other#42 -->\n",
        f"- Invalid number <!-- github: {REPO}#0 -->\n",
        f"- Unclosed comment <!-- github: {REPO}#42\n",
        f"- First <!-- github: {REPO}#42 -->\n- Duplicate <!-- github: {REPO.upper()}#42 -->\n",
    ],
)
def test_invalid_issue_reference_blocks_push(board_file, request_issue, lines):
    board_file.write_text(HEADER + "\n## Todo\n- New\n" + lines)
    result = invoke(board_file, "push")
    assert result.return_value == 1
    assert "Error: Line" in result.stderr
    request_issue.assert_not_called()


def test_pull_request_reference_blocks_push(board_file, request_issue):
    board_file.write_text(HEADER + f"\n## Closed\n- PR <!-- github: {REPO}#42 -->\n")
    request_issue.return_value = {**issue("PR"), "pull_request": {}}
    result = invoke(board_file, "push")
    assert result.return_value == 1
    assert "pull request, not an issue" in result.stderr
    request_issue.assert_called_once_with("GET", 42)


def test_rejected_assignee_still_records_created_issue(board_file, request_issue):
    board_file.write_text(HEADER + "\n## Todo\n- New @not-allowed\n")
    request_issue.return_value = issue("New")

    result = invoke(board_file, "push", input="y\n")
    assert result.return_value == 1
    assert "did not apply assignees" in result.stderr
    assert parse_todo_file(board_file).get_all_tasks()[0].github_issue == f"{REPO}#42"


def test_create_writeback_refuses_to_overwrite_concurrent_edit(board_file, request_issue):
    original = HEADER + "\n## Todo\n- New\n"
    board_file.write_text(original)

    def create(*args, **kwargs):
        board_file.write_text(original + "\nEdited during push\n")
        return issue("New")

    request_issue.side_effect = create
    result = invoke(board_file, "push", input="y\n")
    assert result.return_value == 1
    assert f"Created {REPO}#42 but could not save the reference" in result.stderr
    assert board_file.read_text() == original + "\nEdited during push\n"


def test_partial_push_keeps_successful_reference_for_retry(board_file, request_issue):
    board_file.write_text(HEADER + "\n## Todo\n- First\n- Second\n")
    request_issue.side_effect = [issue("First"), GitHubError("temporary error")]
    result = invoke(board_file, "push", input="y\n")
    assert result.return_value == 1
    first, second = parse_todo_file(board_file).get_all_tasks()
    assert first.github_issue == f"{REPO}#42"
    assert second.github_issue is None

    request_issue.reset_mock()
    request_issue.side_effect = [issue("First"), issue("Second", number=43)]
    result = invoke(board_file, "push", input="y\n")
    assert result.return_value == 0, result.output
    request_issue.assert_called_with("POST", payload={"title": "Second"})
    assert request_issue.call_count == 2


def test_add_and_list_github_task_without_columns(board_file):
    result = invoke(board_file, "add", "New @alice")
    assert result.return_value == 0, result.output
    board = parse_todo_file(board_file)
    assert board.remote_provider == "github"
    assert board.get_all_tasks()[0].assignees == ["alice"]
    result = invoke(board_file, "list")
    assert "- New @alice" in result.output


def test_github_pull_does_not_fall_back_to_feishu(board_file, monkeypatch):
    feishu = Mock()
    monkeypatch.setattr("tuido.main.run_pull_command", feishu)
    result = invoke(board_file, "pull")
    assert result.return_value == 1
    feishu.assert_not_called()


def test_legacy_push_and_global_push_dispatch(board_file, monkeypatch):
    board_file.write_text("## Todo\n- Keep @alice in title\n")
    feishu = Mock(return_value=0)
    global_view = Mock(return_value=0)
    monkeypatch.setattr("tuido.main.run_push_command", feishu)
    monkeypatch.setattr("tuido.main.run_push_command_remote", global_view)

    assert invoke(board_file, "push").return_value == 0
    assert feishu.call_args.args[0].get_all_tasks()[0].title == "Keep @alice in title"
    assert invoke(board_file, "--remote", "push").return_value == 0
    global_view.assert_called_once_with()


def test_main_exits_nonzero_on_github_error(board_file, monkeypatch):
    board_file.write_text(HEADER.replace(REPO, "incorrect") + "\n## Todo\n- New\n")
    monkeypatch.setattr("sys.argv", ["tuido", "--path", str(board_file), "push"])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 1


def test_github_requests_use_gh_json_input(monkeypatch):
    run = Mock(return_value=subprocess.CompletedProcess([], 0, stdout='{"number":42}', stderr=""))
    monkeypatch.setattr(subprocess, "run", run)
    payload = {"title": 'Fix "quoted" title', "assignees": ["alice"]}
    assert GitHubIssues(REPO).request("POST", payload=payload) == {"number": 42}
    assert run.call_args.args[0] == ["gh", "api", "--hostname", "github.com", "--method", "POST", f"repos/{REPO}/issues", "--input", "-"]
    assert json.loads(run.call_args.kwargs["input"]) == payload
