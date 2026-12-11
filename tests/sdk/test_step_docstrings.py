"""The examples in the docstrings of the steps, which an editor shows: each one builds a valid pipeline.

Most of them read ``$.current_date`` in a JSONata expression, which AWS refuses, or put an expression inside a
text, which AWS sends as it is written: ``input/{% … %}/data.json`` became the name of the S3 object. One used a
parameter that does not exist.
"""
import inspect
import re
import textwrap

import pytest

from polyris import DAG, steps
from polyris.generators import WRAPPER_STEP_TYPES, generate_step_function_json
from polyris.validation import validate_asl_from_dag

CLASSES = {name: cls for name, cls in vars(steps).items() if inspect.isclass(cls) and issubclass(cls, steps.Step)
           and "Example:" in (cls.__doc__ or "")}


def example_pipeline(name: str) -> DAG:
    """The pipeline that the example in a class's docstring makes."""
    after = re.split(r"Example[^\n]*:\n", inspect.cleandoc(CLASSES[name].__doc__), maxsplit=1)[1]
    code = textwrap.dedent(re.match(r"(?:[ ]+.*\n?|\n)+", after)[0])  # the indented block; prose may follow it
    with DAG(f"example-{name.lower()}", schedule="@daily") as dag:
        exec(code, dict(vars(steps)))  # the example names only classes of its own module
    return dag


def test_every_step_has_an_example_and_it_is_tried():
    every = {name for name, cls in vars(steps).items() if inspect.isclass(cls) and issubclass(cls, steps.Step)}
    assert set(CLASSES) == every - {"Step"}


@pytest.mark.parametrize("name", CLASSES)
def test_the_example_builds_a_valid_pipeline(name):
    dag = example_pipeline(name)
    assert dag.steps
    valid, errors, _ = validate_asl_from_dag(dag)
    assert (valid, errors) == (True, [])


@pytest.mark.parametrize("name", CLASSES)
def test_an_expression_is_the_whole_text_and_reads_the_input_by_its_name(name):
    dag = example_pipeline(name)
    texts = re.findall(r'"((?:[^"\\\\]|\\\\.)*)"', generate_step_function_json(dag)) + [
        str(value) for step in dag.steps if step.step_type in WRAPPER_STEP_TYPES for value in vars(step).values()]
    for text in texts:
        if "{%" in text or "%}" in text:
            assert text.startswith("{%") and text.endswith("%}"), f"AWS sends this as it is written: {text}"
            assert not re.search(r"(?<![\w)\]])\$\.", text), f"AWS refuses $ at the top level: {text}"
