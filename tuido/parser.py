import re
from pathlib import Path
from tuido.models import Task, Board


GITHUB_REPO_PATTERN = r"[A-Za-z0-9][A-Za-z0-9_-]*/[A-Za-z0-9_.-]+"
GITHUB_ISSUE_PREFIX = r"<!--\s*github:"
TIMESTAMP_PATTERN = r"~(\d{4}-\d{2}-\d{2}T\d{2}:\d{2})"
GITHUB_ASSIGNEE = re.compile(r"@[A-Za-z0-9](?:[A-Za-z0-9_-]*[A-Za-z0-9])?")
TASK_METADATA_TOKEN = re.compile(rf"#\w+|![Pp][0-4]|{TIMESTAMP_PATTERN}")


def parse_task_content(content: str, *, github: bool = False) -> dict:
    """Parse task content to extract metadata."""
    result = {
        "title": None,
        "project": None,
        "tags": [],
        "priority": None,
        "updated_at": None,
        "assignees": [],
        "github_issue": None,
    }

    if github:
        # A timestamp may follow a manually entered reference when added via CLI.
        issue_match = re.search(rf"(?<!\S){GITHUB_ISSUE_PREFIX}\s*(.*?)\s*-->(?=\s*(?:{TIMESTAMP_PATTERN})?\s*$)", content)
        if issue_match:
            result["github_issue"] = issue_match.group(1)
            content = content[:issue_match.start()] + content[issue_match.end():]

        # Only standalone @logins in the trailing metadata are assignees.
        mentions = []
        for token in reversed(list(re.finditer(r"\S+", content))):
            if GITHUB_ASSIGNEE.fullmatch(token[0]):
                mentions.append(token)
            elif not TASK_METADATA_TOKEN.fullmatch(token[0]):
                break
        for token in mentions:
            content = content[:token.start()] + content[token.end():]
        result["assignees"] = list(dict.fromkeys(token[0][1:].lower() for token in reversed(mentions)))

    # Extract timestamp (e.g., ~2026-02-28T14:30)
    timestamp_match = re.search(TIMESTAMP_PATTERN, content)
    if timestamp_match:
        result["updated_at"] = timestamp_match.group(1)
        content = re.sub(TIMESTAMP_PATTERN, "", content).strip()

    # Extract project from trailing [project] format (global view)
    # Match pattern like "task title 「ProjectName」" (after timestamp is removed)
    project_pattern = r"\「([^\]]+?)\」\s*"
    project_match = re.search(project_pattern, content)
    if project_match:
        result["project"] = project_match.group(1).strip()
        content = re.sub(project_pattern, "", content).strip()

    result["content"] = content

    # Extract tags (e.g., #bug, #feature)
    tag_pattern = r"#(\w+)"
    tags = re.findall(tag_pattern, content)
    result["tags"] = tags
    result["title"] = re.sub(tag_pattern, "", content).strip()

    # Extract priority (e.g., !P0, !P1, !P2, !P3, !P4)
    priority_pattern = r"!([Pp][0-4])"
    priority_match = re.search(priority_pattern, content)
    if priority_match:
        result["priority"] = priority_match.group(1).upper()
        result["title"] = re.sub(priority_pattern, "", result["title"]).strip()

    return result


def parse_front_matter(lines: list[str]) -> tuple[dict, int]:
    """Parse YAML front matter from the beginning of file.

    Standard format:
        ---
        key: value
        nested:
          subkey: subvalue
        ---
        # Title
        content...

    Supports nested blocks with 2-space indentation.
    Returns (settings_dict, line_index_to_continue_parsing)
    """
    settings = {}

    if len(lines) < 2:
        return settings, 0

    # File must start with '---'
    if lines[0].strip() != "---":
        return settings, 0

    # Find closing '---'
    end_idx = -1
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end_idx = i
            break

    if end_idx == -1:
        return settings, 0

    # Parse settings content between --- markers with support for nested blocks
    current_nested_key = None

    for i in range(1, end_idx):
        line = lines[i]
        stripped = line.strip()

        if not stripped or stripped.startswith("#"):
            continue

        # Check if this is a nested block start (key: with no value, followed by indented content)
        # or a simple key: value
        if ":" in stripped:
            key, value = stripped.split(":", 1)
            key = key.strip()
            value = value.strip()

            # Check if next non-empty line is indented (indicating a nested block)
            next_line_indent = 0
            for j in range(i + 1, end_idx):
                next_stripped = lines[j].strip()
                if next_stripped and not next_stripped.startswith("#"):
                    next_line_indent = len(lines[j]) - len(lines[j].lstrip())
                    break

            current_indent = len(line) - len(line.lstrip())

            if not value and next_line_indent > current_indent:
                # This is a nested block start
                current_nested_key = key
                settings[key] = {}
            elif current_nested_key is not None:
                # Check if this line is indented under current nested block
                if current_indent > 0:
                    settings[current_nested_key][key] = value
                else:
                    # Back to top level
                    current_nested_key = None
                    settings[key] = value
            else:
                # Top level key-value
                settings[key] = value
        elif current_nested_key is not None:
            # Handle lines that might be part of nested block but don't have ':'
            current_indent = len(line) - len(line.lstrip())
            if current_indent == 0:
                current_nested_key = None

    return settings, end_idx + 1


def parse_todo_file(file_path: Path) -> Board:
    """Parse a TODO.md file and return a Board."""
    if not file_path.exists():
        raise FileNotFoundError(f"TODO.md not found at {file_path}")

    with open(file_path, "r", encoding="utf-8") as f:
        board, _ = parse_todo_lines(f.readlines())
    return board


def parse_todo_lines(lines: list[str]) -> tuple[Board, dict[int, Task]]:
    """Parse a board and map zero-based source lines to tasks for targeted writeback."""
    settings, start_idx = parse_front_matter(lines)
    board = Board(title="TODO Board", settings=settings)
    github = board.remote_provider == "github"
    task_lines: dict[int, Task] = {}

    current_column = None
    for line_index in range(start_idx, len(lines)):
        stripped = lines[line_index].strip()
        if not stripped:
            continue

        # Check for section headers (二级标题 ##)
        if stripped.startswith("## "):
            column_name = stripped[3:].strip()
            current_column = column_name
            # 确保栏目存在（保留空栏目）
            if column_name not in board.columns:
                board.columns[column_name] = []
            continue

        # Only parse lines starting with '- '
        if stripped.startswith("- "):
            # 如果没有当前栏目，使用默认值
            if current_column is None:
                current_column = "Todo"
                if current_column not in board.columns:
                    board.columns[current_column] = []

            content = stripped[2:].strip()
            metadata = parse_task_content(content, github=github)

            task = Task(column=current_column, **{key: value for key, value in metadata.items() if key != "content"})
            board.columns[current_column].append(task)
            task_lines[line_index] = task

    # 如果没有解析到任何栏目，使用默认值
    if not board.columns:
        board.columns = {"Todo": [], "Active": [], "Done": []}

    return board, task_lines


def save_todo_file(file_path: Path, board: Board) -> None:
    """Save board back to TODO.md file.

    按 board.columns 顺序写入栏目，每个栏目下写入对应任务。
    """
    import yaml

    lines = []

    # Write front matter settings at the beginning
    if board.settings:
        lines.append("---\n")
        # Use YAML dump for proper nested structure handling
        yaml_content = yaml.safe_dump(
            board.settings,
            default_flow_style=False,
            allow_unicode=True,
            sort_keys=False,
        )
        lines.append(yaml_content)
        lines.append("---\n")
        lines.append("\n")

    lines.append("# TUIDO\n")
    lines.append("\n")

    def format_task(task: Task) -> str:
        """Format a task as markdown."""
        content = task.title
        if task.project:
            content += f" 「{task.project}」"
        if task.tags:
            content += " " + " ".join(f"#{tag}" for tag in task.tags)
        if task.priority:
            content += f" !{task.priority.upper()}"
        if task.assignees:
            content += " " + " ".join(f"@{login}" for login in task.assignees)
        if task.updated_at:
            content += f" ~{task.updated_at}"
        if task.github_issue is not None:
            content += f" <!-- github: {task.github_issue} -->"
        return f"- {content}"

    # 按栏目顺序写入（board.columns 是有序 dict）
    for column, tasks in board.columns.items():
        # 即使栏目没有任务也写入空栏目（保留栏目结构）
        lines.append(f"## {column}\n")
        for task in tasks:
            lines.append(format_task(task) + "\n")
        lines.append("\n")

    # Join lines and strip trailing whitespace to avoid extra blank lines at end
    content = "".join(lines).rstrip()
    with open(file_path, "w", encoding="utf-8") as f:
        f.write(content)
