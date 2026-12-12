"""Case-scoped native workers retain the full locked recovery census."""

from __future__ import annotations

import ast
import json
import os
import subprocess
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

WORKFLOW = (
    Path(__file__).resolve().parents[1] / ".github/workflows/run-benchmark.yaml"
).read_text(encoding="utf-8")
MATRIX_STEP = WORKFLOW.split("      - name: Build dynamic logical-cell matrices", 1)[1]
MATRIX_SOURCE = textwrap.dedent(
    MATRIX_STEP.split("          uv run python - <<'PY'\n", 1)[1].split(
        "          PY\n", 1
    )[0]
)
MATRIX_AST = ast.parse(MATRIX_SOURCE)


def _execute(nodes: list[ast.stmt], scope: dict[str, object]) -> None:
    exec(
        compile(ast.Module(body=nodes, type_ignores=[]), "workflow-matrix", "exec"),
        scope,
    )


def test_smoke_selector_rejects_unknown_locked_case(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    selector_index = next(
        i
        for i, node in enumerate(MATRIX_AST.body)
        if isinstance(node, ast.Assign)
        and isinstance(node.targets[0], ast.Name)
        and node.targets[0].id == "selected_case_id"
    )
    nodes = MATRIX_AST.body[selector_index : selector_index + 2]
    forecast = SimpleNamespace(cases=[SimpleNamespace(case_id="case-a")])
    scope: dict[str, object] = {"os": os, "forecast": forecast}
    monkeypatch.setenv("TERMINAL_CASE_ID", "absent")
    with pytest.raises(SystemExit, match="absent from the locked forecast release"):
        _execute(nodes, scope)
    monkeypatch.setenv("TERMINAL_CASE_ID", "case-a")
    _execute(nodes, scope)
    assert scope["forecast"] is forecast
    assert len(forecast.cases) == 1


@pytest.mark.parametrize(
    ("mode", "selector", "expected"),
    [
        ("native", "case-a", ["case-a"]),
        ("native", "", ["case-a", "case-c"]),
        ("claude-code-terminal", "case-a", ["case-a", "case-c"]),
    ],
)
def test_scope_follows_full_census_restoration(
    monkeypatch: pytest.MonkeyPatch, mode: str, selector: str, expected: list[str]
) -> None:
    restore_index = next(
        i
        for i, node in enumerate(MATRIX_AST.body)
        if isinstance(node, ast.Expr)
        and isinstance(node.value, ast.Call)
        and ast.unparse(node.value.func) == "recovery['prepare']"
    )
    nodes = MATRIX_AST.body[restore_index : restore_index + 2]
    seen: list[str] = []

    def restore(
        matrices: dict[str, list[dict[str, str]]],
        identity: str,
        input_root: Path,
        restored_root: Path,
    ) -> None:
        assert identity == "same-full-run-identity"
        assert input_root.name == "lfb-locked-inputs"
        assert restored_root.name == "lfb-restored-bundle"
        rows = matrices["anthropic"]
        seen.extend(row["case_id"] for row in rows)
        # Model an already completed case imported from the smoke source run.
        rows[:] = [row for row in rows if row["case_id"] != "case-b"]

    matrices = {
        "anthropic": [{"case_id": case} for case in ("case-a", "case-b", "case-c")]
    }
    monkeypatch.setenv("EXECUTION_MODE", mode)
    scope: dict[str, object] = {
        "os": os,
        "Path": Path,
        "recovery": {"prepare": restore},
        "matrices": matrices,
        "run_identity_sha256": "same-full-run-identity",
        "selected_case_id": selector,
    }
    _execute(nodes, scope)
    assert seen == ["case-a", "case-b", "case-c"]
    assert [row["case_id"] for row in matrices["anthropic"]] == expected
    identity = next(
        node
        for node in MATRIX_AST.body
        if isinstance(node, ast.Assign)
        and isinstance(node.targets[0], ast.Name)
        and node.targets[0].id == "run_identity_sha256"
    )
    assert "selected_case_id" not in ast.unparse(identity)
    assert "TERMINAL_CASE_ID" not in ast.unparse(identity)


def test_job_matrix_keeps_only_worker_parameters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = tmp_path / "matrix"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("MAX_PARALLEL", "1")
    first = next(
        i
        for i, node in enumerate(MATRIX_AST.body)
        if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == "output"
    )
    metadata = {
        "cell_id": "a" * 64,
        "cell_id_slug": "a" * 64,
        "provider": "openai",
        "repeat_index": 1,
        "model_key": "openai:example",
        "ablation": "none",
    }
    cell = {
        **metadata,
        "unit_id": "CANARY_UNIT",
        "case_id": "CANARY_CASE",
        "required_unit_ids": ["CANARY_UNIT"],
        "future_field": "CANARY_SECRET",
    }
    _execute(
        MATRIX_AST.body[first:],
        {"json": json, "os": os, "matrices": {"openai": [cell]}},
    )
    printed = output.read_text()
    assert "CANARY" not in printed
    items = dict(line.split("=", 1) for line in printed.splitlines())
    assert json.loads(items["openai_matrix"]) == {"include": [metadata]}
    assert cell["unit_id"] == "CANARY_UNIT"
    assert items["openai_count"] == items["pending_count"] == "1"


@pytest.mark.parametrize(
    "selection",
    [
        "single",
        "multiple",
        "missing",
        "duplicate",
        "invalid",
        "newline",
        "null-byte",
        "whitespace",
    ],
)
def test_worker_reads_exact_unit_only_after_opening_private_inputs(
    tmp_path: Path, selection: str
) -> None:
    source = tmp_path / "expected-cells.json"
    raw = {
        "newline": "CANARY_UNIT\n",
        "null-byte": "CANARY_UNIT\0",
        "whitespace": "   ",
    }.get(selection, "CANARY_UNIT with spaces u0")
    cell: dict[str, object] = {
        "cell_id": "c" * 64,
        "unit_id": raw,
        "required_unit_ids": [raw],
    }
    if selection == "multiple":
        cell.update(unit_id=None, required_unit_ids=[raw, "another-unit"])
    if selection == "invalid":
        cell["unit_id"] = "mismatched"
    rows = {"missing": [], "duplicate": [cell, cell]}.get(selection, [cell])
    source.write_text(
        json.dumps([{"cell_id": "unrelated", "unit_id": "unrelated"}, *rows])
    )
    lines = [
        line.strip()
        for line in WORKFLOW.splitlines()
        if line.strip().startswith('UNIT_ID="$(')
    ]
    assert len(lines) == 4 and len(set(lines)) == 1
    script = lines[0].replace(
        "/tmp/lfb-forecast-inputs/expected-cells.json", '"${CENSUS}"'
    )
    result = subprocess.run(
        ["bash", "-ec", script + '\nprintf "%s" "$UNIT_ID"'],
        cwd=Path(__file__).resolve().parents[1],
        env={"PATH": os.environ["PATH"], "CELL_ID": "c" * 64, "CENSUS": str(source)},
        text=True,
        capture_output=True,
    )
    assert "CANARY" not in result.stderr
    if selection in {"single", "multiple"}:
        assert result.returncode == 0 and result.stdout == (
            raw if selection == "single" else ""
        )
    else:
        assert result.returncode != 0 and result.stdout == ""


@pytest.mark.parametrize(
    ("inputs", "scoped", "expected"),
    [
        ({}, "false", ""),
        ({"case": ""}, "false", ""),
        ({"case": "CANARY u0"}, "true", "CANARY u0"),
        ({"case": "CANARY"}, "false", None),
        ({}, "true", None),
        ({"case": ""}, "true", None),
        ({"case": "  "}, "true", None),
        ({"case": False}, "false", None),
        ({"case": "\n"}, "true", None),
        ({"case": "CANARY\0"}, "true", None),
    ],
)
def test_dispatch_scope_cannot_widen_or_silently_change(
    tmp_path: Path,
    inputs: dict[str, object],
    scoped: str,
    expected: str | None,
) -> None:
    root = Path(__file__).resolve().parents[1]
    recover = (root / ".github/workflows/recover-benchmark.yaml").read_text()
    event = tmp_path / "dispatch.json"
    for workflow, field, variable, count in (
        (WORKFLOW, "terminal_case_id", "TERMINAL_CASE_ID", 3),
        (recover, "case_id", "CASE_ID", 1),
    ):
        event.write_text(
            json.dumps({"inputs": {field: inputs["case"]} if inputs else {}})
        )
        extract = [
            line.strip()
            for line in workflow.splitlines()
            if line.strip().startswith(variable + '="$(')
            and "GITHUB_EVENT_PATH" in line
        ]
        assert len(extract) == count and len(set(extract)) == 1
        result = subprocess.run(
            ["bash", "-ec", extract[0] + '\nprintf "%s" "$' + variable + '"'],
            cwd=root,
            env={
                "PATH": os.environ["PATH"],
                "GITHUB_EVENT_PATH": str(event),
                "CASE_SCOPED": scoped,
            },
            text=True,
            capture_output=True,
        )
        assert "CANARY" not in result.stderr
        if expected is None:
            assert result.returncode != 0 and result.stdout == ""
        else:
            assert result.returncode == 0 and result.stdout == expected
