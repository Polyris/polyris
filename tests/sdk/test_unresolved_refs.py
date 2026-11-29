"""A resource reference that holds ``${...}`` is refused before any AWS call.

Since 1.3 a task's ARN or name reaches its run as written, in the task's spec: nothing substitutes a
``${...}`` in it. The pre-deploy check skipped such a reference as "resolved at CloudFormation deploy
time", so the pipeline deployed and its task failed at its first run.
"""
from __future__ import annotations

import pytest

from polyris import DAG, task
from polyris.resource_check import check_resource_references, print_resource_check_result, unresolved_refs
from polyris.validation import validate_asl_from_dag

ARN = "arn:aws:states:us-east-1:123456789012:stateMachine:etl"


def _dag(**decorated) -> DAG:
    kind, kwargs = next(iter(decorated.items()))
    with DAG("reports", schedule=None) as dag:
        @getattr(task, kind)(**kwargs)
        def load():
            pass
        load()
    return dag


@pytest.mark.parametrize("decorated", [
    {"sfn": {"arn": "${workflow_arn}"}},
    {"lambda_function": {"function_name": "${loader}"}},
    {"glue_job": {"job_name": "${JobName}"}},
    {"sfn": {"arn": "${workflow_arn}", "role": "arn:aws:iam::444455556666:role/etl"}},
])
def test_validate_refuses_a_reference_with_a_placeholder(decorated):
    valid, errors, _ = validate_asl_from_dag(_dag(**decorated))

    assert not valid
    assert any(e.startswith("Task 'load': ") and "nothing substitutes" in e for e in errors), errors


def test_a_real_reference_passes():
    assert validate_asl_from_dag(_dag(sfn={"arn": ARN}))[0]
    assert unresolved_refs(_dag(sfn={"arn": ARN})) == []


def test_the_existence_check_refuses_it_without_an_aws_call(mocker):
    session = mocker.MagicMock()

    result = check_resource_references(_dag(sfn={"arn": "${workflow_arn}"}), session, "us-east-1")

    assert [r.ref for r in result.errors] == ["${workflow_arn}"]
    session.client.assert_not_called()


def test_the_deploy_output_says_why_it_is_refused(mocker, capsys):
    result = check_resource_references(_dag(sfn={"arn": "${workflow_arn}"}), mocker.MagicMock(), "us-east-1")

    print_resource_check_result(result)

    assert "holds a ${...} placeholder, which nothing substitutes: ${workflow_arn}" in capsys.readouterr().out


# ── Steps and EMR tasks (the review of 1.4.0) ──────────────────────────────────────────────────────


def _step_dag(step) -> DAG:
    with DAG("reports", schedule=None) as dag:
        step()
    return dag


@pytest.mark.parametrize("make, field", [
    (lambda: __import__("polyris").GlueTask(step_id="load", job_name="${JobName}"), "job_name"),
    (lambda: __import__("polyris").LambdaTask(step_id="load", function_arn="${loader}"), "function_arn"),
    (lambda: __import__("polyris").SNSTask(step_id="load", topic_arn="${topic}", message="done"), "topic_arn"),
])
def test_validate_refuses_a_steps_resource_with_a_placeholder(make, field):
    """A step's resource reaches its state as written: GlueTask's ${...} failed at its first run, SNSTask's at
    polyris-deploy with an error that blamed polyris's own parameters."""
    valid, errors, _ = validate_asl_from_dag(_step_dag(make))

    assert not valid
    assert any(e.startswith(f"'load': {field}=") and "nothing substitutes" in e for e in errors), errors


def test_validate_refuses_an_emr_cluster_with_a_placeholder():
    with DAG("reports", schedule=None) as dag:
        @task.emr_step(emr_cluster_id="${Cluster}", emr_step={"Name": "s", "HadoopJarStep": {"Jar": "j"}})
        def load():
            pass
        load()

    valid, errors, _ = validate_asl_from_dag(dag)
    assert not valid and any(e.startswith("'load': emr_cluster_id='${Cluster}'") for e in errors), errors


def test_a_placeholder_in_a_steps_text_is_no_resource_and_polyris_deploy_names_it():
    """A message is the author's text: polyris-validate refuses only the fields that name a resource, and
    polyris-deploy stops on a ${...} left in the definition, naming it and what to write instead (the reviews
    of 1.4.0: its error blamed polyris's own parameters)."""
    from polyris import SNSTask
    from polyris.deploy import _generate_cfn_template
    from polyris.resource_check import unresolved_step_refs

    dag = _step_dag(lambda: SNSTask(step_id="load", topic_arn="arn:aws:sns:us-east-1:123456789012:t",
                                    message="Hello ${name}"))
    assert unresolved_step_refs(dag) == []
    with pytest.raises(ValueError, match=r"holds \$\{...\} that nothing substitutes: \['name'\].*write the value"):
        _generate_cfn_template(dag=dag, namespace="acme", stage="dev", region="us-east-1",
                               role_arn="arn:aws:iam::123456789012:role/x",
                               start_run_function_arn="arn:aws:lambda:us-east-1:123456789012:function:f",
                               registry_table="registry", tokens_table="tokens", asset_subscriptions_table="subs",
                               schedule_role_export="acme-dev-polyris-schedule-role-arn")


def test_every_step_class_names_its_resource_fields():
    """A new step class joins resource_check.STEP_RESOURCE_FIELDS, with fields it has."""
    import dataclasses
    import inspect

    import polyris.steps as steps
    from polyris.resource_check import STEP_RESOURCE_FIELDS

    classes = {name: cls for name, cls in inspect.getmembers(steps, inspect.isclass)
               if issubclass(cls, steps.Step) and cls is not steps.Step and cls.__module__ == steps.__name__}
    assert set(classes) == set(STEP_RESOURCE_FIELDS)
    for name, fields in STEP_RESOURCE_FIELDS.items():
        assert set(fields) <= {f.name for f in dataclasses.fields(classes[name])}, name
