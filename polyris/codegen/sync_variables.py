"""sync_variables — generate run_task's date variables from the registry.

Canonical source: ``polyris/variables.py`` (``VARIABLES``). This reads it via a
normal import (NOT regex) and regenerates two places of::

    sam/sfn_templates/helpers/run_task/sfn.tpl.json

* the ``Output`` expression of ``Prepare_Task_Input``: every variable, merged with the run's own;
* the ``$days := {...}`` object in the ``Arguments`` of ``Run_Task_Athena``: the ``DAY_FORMS`` alone,
  never merged with the run's variables, since their text goes into a query (ADR #144).

The replacement is **surgical** — only those two spans are rewritten; the
rest of the template's formatting is untouched (unlike the enum codegen, this target
is a hand-maintained file).

Usage::

  python -m polyris.codegen.sync_variables          # write
  python -m polyris.codegen.sync_variables --check   # exit 1 if it would change
"""
import argparse
import re
import sys
from pathlib import Path

from polyris.variables import DAY_FORMS, VARIABLES

REPO_ROOT = Path(__file__).resolve().parents[2]
TEMPLATE_PATH = REPO_ROOT / "sam" / "sfn_templates" / "helpers" / "run_task" / "sfn.tpl.json"

# The template is not pure JSON (it contains ``${...}`` deploy-time placeholders), so
# we locate the generated Output by text, not by json parsing. The ``$dateVars``
# expression is the single JSON string value containing ``$dateVars``; the JSONata
# inside uses only single quotes, so a double-quoted ``"[^"]*"`` span bounds it safely.
_OUTPUT_RE = re.compile(r'"(\{%[^"]*\$dateVars[^"]*%\})"')

# No day form holds a brace, so the object ends at the first one.
_DAYS_RE = re.compile(r"(\$days := \{[^{}]*\})")

# Fixed JSONata scaffolding around the generated object. ``$cd`` is the run's date, a
# partition key of any granularity; ``$pd`` the first day of that partition, which the
# dispatcher always sends, and ``$dt`` its midnight in milliseconds, which the day forms
# read. All come from run_task's input
# (``run_task_input.Key``, read from the execution's context); the suffix merges the
# computed vars with the run's own ``variables``, which win.
_INPUT = "$states.context.Execution.Input"
_PREFIX = ("{% ( $cd := " + _INPUT + ".date; $pd := " + _INPUT + ".partition_date; "
           "$dt := $toMillis($pd & 'T00:00:00Z'); $dateVars := { ")
_SUFFIX = (" }; $vars := " + _INPUT + ".variables; "
           "$merged := $merge([$dateVars, $vars]); "
           "$states.input ~> |$| {'variables': $merged} | ) %}")


def render_output() -> str:
    """Build the full ``Output`` JSONata expression from the registry."""
    fields = ", ".join(f"'{name}': {spec['expr']}" for name, spec in VARIABLES.items())
    return _PREFIX + fields + _SUFFIX


def render_days() -> str:
    """Build the ``$days`` object of ``Run_Task_Athena`` from the registry."""
    return "$days := { " + ", ".join(f"'{name}': {VARIABLES[name]['expr']}" for name in DAY_FORMS) + " }"


def _replace(text: str, pattern: "re.Pattern[str]", new: str, what: str) -> str:
    matches = list(pattern.finditer(text))
    if len(matches) != 1:
        raise RuntimeError(
            f"expected exactly one {what} in {TEMPLATE_PATH.name}, "
            f"found {len(matches)} — aborting."
        )
    start, end = matches[0].span(1)
    return text[:start] + new + text[end:]


def _render(text: str) -> str:
    """The template's text with both generated places as the registry gives them."""
    text = _replace(text, _OUTPUT_RE, render_output(), "$dateVars Output")
    return _replace(text, _DAYS_RE, render_days(), "$days object")


def is_in_sync() -> bool:
    text = TEMPLATE_PATH.read_text()
    return _render(text) == text


def write() -> bool:
    """Rewrite the generated places. Returns True if the file changed."""
    text = TEMPLATE_PATH.read_text()
    new = _render(text)
    if new == text:
        return False
    TEMPLATE_PATH.write_text(new)
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true",
                        help="Exit 1 if the template would change; don't write.")
    args = parser.parse_args()

    rel = TEMPLATE_PATH.relative_to(REPO_ROOT)
    if args.check:
        if is_in_sync():
            print("✅ run_task's date variables in sync with polyris/variables.py")
            return 0
        sys.stderr.write(
            f"❌ {rel} is out of sync with polyris/variables.py\n"
            "Run: python -m polyris.codegen.sync_variables\n"
        )
        return 1

    if write():
        print(f"✅ Wrote {rel}")
    else:
        print("✅ Already in sync, no changes written")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
