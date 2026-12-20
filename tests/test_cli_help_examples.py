"""Tests that the --help examples and the docs/CLI.md examples stay valid.

Every example in the --help epilog and in the docs/CLI.md "### Examples"
block must parse with the real parser, and both lists must hold the same
commands in the same order.
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from src.cli import HELP_EPILOG, parse_args

ROOT = Path(__file__).resolve().parent.parent
CLI_DOC = ROOT / "docs" / "CLI.md"
EXPECTED_EXAMPLES = 7
GROUP_TITLES = (
    "config and listener:",
    "model switching:",
    "timeouts and connections:",
    "logging:",
)


def _help_examples() -> list[list[str]]:
    """Return the flag lists of the `model-switcher ...` epilog lines."""
    examples = []
    for line in HELP_EPILOG.splitlines():
        stripped = line.strip()
        if stripped.startswith("model-switcher "):
            examples.append(shlex.split(stripped)[1:])
    return examples


def _doc_examples() -> list[list[str]]:
    """Return the flag lists of the `./run.sh ...` lines in ### Examples."""
    text = CLI_DOC.read_text(encoding="utf-8")
    # The first bash block after the heading (its comment lines start
    # with "# ", so a heading lookahead would end the section early).
    block = re.search(
        r"^### Examples\n(.*?)^```bash\n(.*?)^```", text, re.M | re.S
    )
    assert block, "### Examples has no bash code block"
    assert not re.search(r"^#", block.group(1), re.M), (
        "the bash block is not directly under ### Examples"
    )
    examples = []
    for line in block.group(2).splitlines():
        stripped = line.strip()
        if stripped.startswith("./run.sh "):
            examples.append(shlex.split(stripped)[1:])
    return examples


def test_help_and_doc_examples_match():
    help_examples = _help_examples()
    assert len(help_examples) == EXPECTED_EXAMPLES
    assert _doc_examples() == help_examples


@pytest.mark.parametrize(
    "argv",
    _help_examples() + _doc_examples(),
    ids=lambda argv: " ".join(argv),
)
def test_example_parses(argv):
    try:
        parse_args(argv)
    except SystemExit as exc:  # pragma: no cover - failure path
        pytest.fail(f"example {argv} exited with {exc.code}")


def test_help_output_layout():
    env = dict(os.environ, COLUMNS="80")
    result = subprocess.run(
        [sys.executable, "-B", "-m", "src", "--help"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    out = result.stdout
    for title in GROUP_TITLES + ("examples:", "exit status:", "see also:"):
        assert f"\n{title}\n" in out, title
    assert "--config FILE" in out
    too_wide = [line for line in out.splitlines() if len(line) > 79]
    assert not too_wide, too_wide
