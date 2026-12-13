"""The run-attempt allowance counts case failures, not guard-blocked jobs."""

import json
import runpy
from pathlib import Path

import pytest
import yaml

SCRIPT = Path(__file__).parents[1] / ".github/scripts/check-jev-failures.py"
MODULE = runpy.run_path(str(SCRIPT))


def job(
    number: int,
    conclusion: str = "failure",
    step: str | None = None,
    name: str | None = None,
) -> dict[str, object]:
    return {
        "id": number,
        "name": name
        or (
            "Vercel AI Gateway and TypeSafe Jev resumable forecast cells "
            f"(case {number})"
        ),
        "steps": [{"name": step or MODULE["EXECUTE_STEP"], "conclusion": conclusion}],
    }


@pytest.mark.parametrize("count,expected", [(0, 0), (1, 0), (2, 0), (3, 1), (4, 1)])
def test_failed_case_allowance(tmp_path: Path, count: int, expected: int) -> None:
    path = tmp_path / "jobs.json"
    path.write_text(json.dumps([{"jobs": [job(i) for i in range(count)]}]))
    assert MODULE["main"](path) == expected


def test_counts_all_pages_and_ignores_other_failures(tmp_path: Path) -> None:
    path = tmp_path / "jobs.json"
    path.write_text(
        json.dumps(
            [
                {"jobs": [job(1), job(2, "success"), job(3, "cancelled")]},
                {
                    "jobs": [
                        job(4, step="Check Jev failed-case allowance"),
                        job(5, name="OpenAI cells"),
                        job(6),
                        job(1),
                    ]
                },
            ]
        )
    )
    assert MODULE["main"](path) == 0
    pages = json.loads(path.read_text())
    pages.append({"jobs": [job(7)]})
    path.write_text(json.dumps(pages))
    assert MODULE["main"](path) == 1


@pytest.mark.parametrize("provider", ["typesafe", "vercel_ai_gateway"])
def test_jev_failure_limit_uses_real_worker_and_execution_step_names(
    tmp_path: Path, provider: str
) -> None:
    workflow = SCRIPT.parents[1] / "workflows/run-benchmark.yaml"
    gateway = yaml.safe_load(workflow.read_text())["jobs"]["run-gateway"]
    (execution,) = (
        step
        for step in gateway["steps"]
        if "legalforecast run execute " in step.get("run", "")
    )
    path = tmp_path / "jobs.json"
    jobs: list[dict[str, object]] = []
    for number in range(1, 4):
        title = (
            gateway["name"]
            .replace("${{ matrix.provider }}", provider)
            .replace("${{ matrix.ablation }}", "none")
            .replace("${{ matrix.cell_id }}", f"{number:064x}")
        )
        assert "${{" not in title and len(title) <= 100
        jobs.append(job(number, step=execution["name"], name=title))
        path.write_text(json.dumps([{"jobs": jobs}]))
        assert MODULE["main"](path) == int(number == 3)
