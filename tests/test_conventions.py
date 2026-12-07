"""Architecture checks for repo conventions.

Tools signal failure by raising ``ToolError``. ``FunctionTool.execute`` passes a returned
``ToolResult`` through untouched, so ``return ToolResult(success=False, ...)`` inside a ``@tool``
function skips the ``ToolError`` path (message, details, tool name) that ``BaseTool.run`` relies on.
"""

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "agent_tooling"


def _is_tool_decorator(node: ast.expr) -> bool:
    target = node.func if isinstance(node, ast.Call) else node
    return isinstance(target, ast.Name) and target.id == "tool"


def _is_failed_tool_result(node: ast.expr | None) -> bool:
    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)):
        return False
    if node.func.id != "ToolResult":
        return False
    return any(
        kw.arg == "success" and isinstance(kw.value, ast.Constant) and kw.value.value is False
        for kw in node.keywords
    )


def failed_result_returns(tree: ast.AST) -> list[int]:
    """Line numbers of ``return ToolResult(success=False, ...)`` inside ``@tool`` functions."""
    lines = []
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not any(_is_tool_decorator(d) for d in fn.decorator_list):
            continue
        lines.extend(
            n.lineno
            for n in ast.walk(fn)
            if isinstance(n, ast.Return) and _is_failed_tool_result(n.value)
        )
    return lines


def test_tool_functions_raise_tool_error_instead_of_returning_failures():
    offenders = [
        f"{path.relative_to(SRC.parent.parent)}:{line}"
        for path in sorted(SRC.rglob("*.py"))
        for line in failed_result_returns(ast.parse(path.read_text(), filename=str(path)))
    ]
    assert not offenders, f"@tool functions must raise ToolError, not return failures: {offenders}"


def test_detector_flags_returned_failure():
    tree = ast.parse(
        "@tool(name='x')\n"
        "def x():\n"
        "    return ToolResult(success=False, error='no')\n"
        "def not_a_tool():\n"
        "    return ToolResult(success=False, error='fine')\n"
    )
    assert failed_result_returns(tree) == [3]
