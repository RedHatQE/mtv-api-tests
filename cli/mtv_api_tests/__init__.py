"""MTV API Tests CLI tool."""

from __future__ import annotations

from enum import StrEnum

import typer

from cli.mtv_api_tests.common import (
    DEFAULT_TEST_IMAGE,
    JOB_YAML_PATH,
    TEST_CATEGORIES,
    console,
)
from cli.mtv_api_tests.coverage import coverage_command
from cli.mtv_api_tests.generate import generate_command
from cli.mtv_api_tests.run import run_command

app = typer.Typer(help="MTV test setup and execution tool.", invoke_without_command=True, add_completion=False)


class RunMode(StrEnum):
    local = "local"
    job = "job"


@app.callback()
def main(ctx: typer.Context) -> None:
    """MTV test setup and execution tool.

    Args:
        ctx: Typer context with invoked subcommand info.
    """
    if ctx.invoked_subcommand is None:
        console.print(ctx.get_help())


@app.command()
def generate(
    image: str = typer.Option(DEFAULT_TEST_IMAGE, help="Container image for OCP Job"),  # noqa: M511
    category: str = typer.Option("", help=f"Test category ({', '.join(TEST_CATEGORIES)})"),  # noqa: M511
    explicit_vddk_image: bool = typer.Option(  # noqa: M511
        False, "--explicit-vddk-image", help="Add --explicit-vddk-image to the generated pytest command"
    ),
) -> None:
    """Interactive wizard to generate .providers.json and mtv-api-tests-manifests.yaml for MTV tests.

    Args:
        image: Container image for OCP Job.
        category: Pre-selected test category (empty for interactive).
        explicit_vddk_image: Add --explicit-vddk-image to the generated pytest command.

    Raises:
        typer.Exit: On user abort or invalid input.
    """
    generate_command(image=image, category=category, explicit_vddk_image=explicit_vddk_image)


@app.command()
def run(
    mode: RunMode = typer.Option(..., help="Execution mode: 'local' (uv run pytest) or 'job' (oc apply)"),  # noqa: M511
    category: str = typer.Option("", help=f"Test category ({', '.join(TEST_CATEGORIES)})"),  # noqa: M511
    source_provider: str = typer.Option("", help="Source provider key from .providers.json"),  # noqa: M511
    destination_provider: str = typer.Option("", help="OCP destination provider key from .providers.json"),  # noqa: M511
    storage_class: str = typer.Option("", help="OpenShift storage class name"),  # noqa: M511
    test_filter: str = typer.Option("", "-k", help="Pytest -k filter (e.g. MTV-559, thin)"),  # noqa: M511
    job_yaml: str = typer.Option(str(JOB_YAML_PATH), help="Path to Job YAML (for --mode job)"),  # noqa: M511
    explicit_vddk_image: bool = typer.Option(  # noqa: M511
        False,
        "--explicit-vddk-image",
        help="Pass --explicit-vddk-image to pytest (--mode local only; rejected with --mode job)",
    ),
    toehold: bool = typer.Option(False, "--toehold", help="Run through the copy appliance transfer path"),  # noqa: M511
) -> None:
    """Run tests locally or as an OpenShift Job.

    Args:
        mode: Execution mode ('local' or 'job').
        category: Pre-selected test category (empty for interactive).
        source_provider: Source provider key from .providers.json (empty for interactive).
        destination_provider: OCP destination provider key (empty for auto/interactive).
        storage_class: OpenShift storage class name (empty for interactive).
        test_filter: Pytest -k filter expression.
        job_yaml: Path to Job YAML file (for --mode job).
        explicit_vddk_image: Pass --explicit-vddk-image to pytest (--mode local only; rejected with --mode job).
        toehold: Whether to run through the copy appliance transfer path.

    Raises:
        typer.Exit: On test completion or error.
    """
    run_command(
        mode=mode.value,
        category=category,
        source_provider=source_provider,
        destination_provider=destination_provider,
        storage_class=storage_class,
        test_filter=test_filter,
        job_yaml=job_yaml,
        explicit_vddk_image=explicit_vddk_image,
        toehold=toehold,
    )


@app.command()
def coverage(
    keywords: list[str] | None = typer.Argument(None, help="Keywords to search (AND semantics)"),  # noqa: M511
    missing_plans: bool = typer.Option(False, "--missing-plans", help="List classes with missing plans"),  # noqa: M511
    as_json: bool = typer.Option(False, "--json", help="Output JSON for scripting"),  # noqa: M511
) -> None:
    """Answer 'is scenario X covered?' by searching test-class plan docstrings.

    Args:
        keywords: Keywords to search (case-insensitive, AND semantics).
        missing_plans: List classes with missing/non-conforming plans instead of searching.
        as_json: Output JSON for scripting.

    Raises:
        typer.Exit: When no keyword and no --missing-plans is given.
    """
    coverage_command(keywords=keywords or [], missing_plans=missing_plans, as_json=as_json)
