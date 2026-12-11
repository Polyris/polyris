"""
Step classes for SFN-DSL.

This module contains the base Step class and all Step subclasses:
- Wait, Pass, HttpTask, LambdaTask, Succeed
- AWS Service integrations: DynamoDBTask, SNSTask, SQSTask, S3Task, GlueTask, 
  AthenaTask, ECSTask, EventBridgeTask, BedrockTask
"""

import re
from typing import List, Optional, Dict, Any, TYPE_CHECKING, Union, Set
from dataclasses import dataclass, field

from .context import get_current_dag
from .wiring import Wired

if TYPE_CHECKING:
    from .task import Task
    from .dag import DAG


#: What Wait(timestamp_path=...) takes: the same place of the input as in JSONata, `$states.input.a[0]` for `$.a[0]`.
_INPUT_PATH = re.compile(r"\$(\.[A-Za-z_]\w*|\[\d+\])+")

#: The steps that run as rows of the run, as tasks do: they take dependencies, and tasks may depend on them.
#: Every other step is direct: a branch of the pipeline's state machine, with nothing before or after it.
WRAPPER_STEP_TYPES = frozenset({'lambda', 'glue', 'ecs', 'athena'})


# ============================================
# Step Base Class - All pipeline steps inherit from this
# ============================================

@dataclass(eq=False)
class Step(Wired):
    """
    Base class for all pipeline steps.
    Enables mixing Task, Wait, Pass, etc. in the same DAG.
    """
    step_id: str
    step_type: str = "step"
    
    # Internal
    # Runtime truth: task >> step appends Task objects here too.
    # init=False: write path is _add_dependency only; direct constructor kwarg
    # would populate the list without updating _dependency_set (silent desync).
    dependencies: List[Union['Step', 'Task']] = field(default_factory=list, init=False)
    _dependency_set: Set[Any] = field(default_factory=set, init=False, repr=False)
    _dag: Optional['DAG'] = field(default=None, repr=False)

    def _add_dependency(self, dep: Union['Step', 'Task']) -> None:
        if dep not in self._dependency_set:
            self._dependency_set.add(dep)
            self.dependencies.append(dep)

    @property
    def node_id(self) -> str:
        """Unique identifier for this node in the DAG graph."""
        return self.step_id
    
# ============================================
# Wait Step - Delay before next step
# ============================================

@dataclass(eq=False)
class Wait(Step):
    """
    Wait step: a direct step, so nothing comes before or after it. For a delay before a task, give
    the task ``wait_before``.

    Example:
        Wait(seconds=20)
        Wait(timestamp="2027-01-01T09:00:00Z")
        Wait(timestamp="{% $states.input.current_date & 'T09:00:00Z' %}")   # 09:00 of a daily run's day
    """
    step_id: str = ""
    step_type: str = "wait"
    
    # Wait duration (use one of these)
    seconds: Optional[int] = None
    timestamp: Optional[str] = None  # ISO 8601 format
    timestamp_path: Optional[str] = None  # JSONPath to timestamp in input
    
    def __post_init__(self):
        provided = sum([
            self.seconds is not None,
            self.timestamp is not None,
            self.timestamp_path is not None,
        ])
        if provided == 0:
            raise ValueError(
                "Wait(...) requires exactly one of: seconds, timestamp, "
                "timestamp_path. A Wait state with none of these generates "
                "{'Type': 'Wait'} with no duration — locally valid-looking "
                "ASL that AWS Step Functions rejects at deploy time."
            )
        if provided > 1:
            raise ValueError(
                "Wait(...) accepts exactly one of: seconds, timestamp, "
                "timestamp_path — received more than one."
            )
        if self.timestamp_path is not None and not _INPUT_PATH.fullmatch(self.timestamp_path):
            raise ValueError(
                f"Wait(timestamp_path=...) is a path of names and indexes in the run's input, such as "
                f"'$.release.at' or '$.dates[0]'; got {self.timestamp_path!r}. For more, write "
                f"timestamp='{{% ... %}}' with a JSONata expression."
            )
        if not self.step_id:
            if self.seconds is not None:
                self.step_id = f"Wait_{self.seconds}s"
            elif self.timestamp is not None and not self.timestamp.startswith("{%"):
                self.step_id = f"Wait_until_{self.timestamp.replace(':', '-').replace('T', '_')}"
            elif self.timestamp is not None:  # an expression makes no name
                self.step_id = "Wait_until"
            else:
                self.step_id = "Wait"
        
        # Auto-register with current DAG
        dag = get_current_dag()
        if dag:
            dag.add_step(self)


# ============================================
# Pass Step - Transform/compute data
# ============================================

@dataclass(eq=False)
class Pass(Step):
    """
    Pass step - transform data, compute variables.

    
    Example:
        Pass(
            step_id="prepare_params",
            output={
                "s3_path": "{% 's3://acme-lake/' & $states.input.current_date & '/' %}",
                "table_name": "{% 'sales_' & $replace($states.input.current_date, '-', '') %}"
            }
        )
    """
    step_id: str = ""
    step_type: str = "pass"
    
    # Output transformation (JSONata expressions)
    output: Optional[Dict[str, Any]] = None
    
    # Or use result_path to add to existing input
    result: Any = None
    result_path: Optional[str] = None  # Where to put result in state
    
    def __post_init__(self):
        if not self.step_id:
            self.step_id = "Pass"
        
        # Auto-register with current DAG
        dag = get_current_dag()
        if dag:
            dag.add_step(self)


# ============================================
# HttpTask - Call HTTP API without Step Function
# ============================================

@dataclass(eq=False)
class HttpTask(Step):
    """
    HTTP API call step.

    
    Example:
        notify = HttpTask(
            step_id="notify_slack",
            url="https://hooks.slack.com/services/...",
            method="POST",
            body={"text": "Pipeline completed!"},
            headers={"Content-Type": "application/json"},
            connection_arn="arn:aws:events:us-east-1:123456789012:connection/slack/0a1b",
        )
    """
    step_id: str = ""
    step_type: str = "http"
    
    url: str = ""
    method: str = "GET"  # GET, POST, PUT, DELETE
    headers: Dict[str, str] = field(default_factory=dict)
    body: Any = None
    
    # Authentication
    connection_arn: Optional[str] = None  # EventBridge connection ARN for auth: required
    
    def __post_init__(self):
        if not self.url:
            raise ValueError(
                "HttpTask(...) requires 'url'. Without it, the generated "
                "state has an empty ApiEndpoint, which passes local "
                "validation but fails when the state actually tries to "
                "make the HTTP call."
            )
        if not self.connection_arn:
            raise ValueError(
                "HttpTask(...) requires 'connection_arn': Step Functions calls an HTTP "
                "endpoint through an EventBridge connection, which holds its authorization "
                "(e.g. connection_arn=\"arn:aws:events:us-east-1:123456789012:connection/webhook/0a1b\"). "
                "Without one the pipeline passed validation and failed at its run."
            )
        if not self.step_id:
            self.step_id = "HttpTask"
        
        # Auto-register with current DAG
        dag = get_current_dag()
        if dag:
            dag.add_step(self)


# ============================================
# Lambda Task - Direct Lambda invocation
# ============================================

@dataclass(eq=False)
class LambdaTask(Step):
    """
    Direct Lambda invocation (without nested Step Function).

    
    Example:
        validate = LambdaTask(
            step_id="validate_data",
            function_arn="arn:aws:lambda:us-east-1:123456789012:function:validate",
            payload={"bucket": "acme-lake", "table": "orders"}
        )
    """
    step_id: str = ""
    step_type: str = "lambda"
    
    function_arn: str = ""
    payload: Optional[Dict[str, Any]] = None
    
    # Retry
    retries: int = 0
    retry_interval: int = 1
    
    def __post_init__(self):
        if not self.step_id:
            self.step_id = "LambdaTask"
        
        # Auto-register with current DAG
        dag = get_current_dag()
        if dag:
            dag.add_step(self)


# ============================================
# Succeed Step - Early successful exit
# ============================================

@dataclass(eq=False)
class Succeed(Step):
    """
    Succeed step - end its branch of the pipeline successfully.

    Example:
        Succeed(step_id="done")
    """
    step_id: str = ""
    step_type: str = "succeed"
    
    # Optional output
    output: Optional[Dict[str, Any]] = None
    
    def __post_init__(self):
        if not self.step_id:
            self.step_id = "Succeed"
        
        # Auto-register with current DAG
        dag = get_current_dag()
        if dag:
            dag.add_step(self)


# ============================================
# AWS SERVICE INTEGRATIONS (Native SDK)
# ============================================

@dataclass(eq=False)
class DynamoDBTask(Step):
    """
    Direct DynamoDB operation (no Lambda needed).
    
    Example:
        # Get item
        get_config = DynamoDBTask(
            step_id="get_config",
            operation="get_item",
            table_name="config-table",
            key={"pk": {"S": "orders"}}
        )
        
        # Put item
        save_result = DynamoDBTask(
            step_id="save_result", 
            operation="put_item",
            table_name="results",
            item={"pk": {"S": "{% $states.input.current_date %}"}, "state": {"S": "started"}}
        )
        
        # Query
        get_items = DynamoDBTask(
            step_id="get_items",
            operation="query",
            table_name="items",
            key_condition="pk = :pk",
            expression_attribute_values={":pk": {"S": "{% $states.input.current_date %}"}}
        )
    """
    step_id: str = ""
    step_type: str = "dynamodb"
    
    operation: str = "get_item"  # get_item, put_item, update_item, delete_item, query, scan
    table_name: str = ""
    
    # For get_item, delete_item
    key: Optional[Dict[str, Any]] = None
    
    # For put_item
    item: Optional[Dict[str, Any]] = None
    
    # For update_item
    update_expression: Optional[str] = None
    expression_attribute_names: Optional[Dict[str, str]] = None
    expression_attribute_values: Optional[Dict[str, Any]] = None
    condition_expression: Optional[str] = None
    
    # For query
    key_condition: Optional[str] = None
    index_name: Optional[str] = None
    
    # Result handling
    result_path: str = "$.dynamodb_result"
    
    def __post_init__(self):
        if not self.table_name:
            raise ValueError("DynamoDBTask(...) requires 'table_name'.")
        from .generators import _DYNAMODB_RESOURCES
        if self.operation not in _DYNAMODB_RESOURCES:
            raise ValueError(
                f"DynamoDBTask: invalid operation {self.operation!r}. "
                f"Valid: {sorted(_DYNAMODB_RESOURCES)}"
            )
        _op_requires = {
            "get_item": ("key", self.key),
            "delete_item": ("key", self.key),
            "put_item": ("item", self.item),
            "update_item": ("update_expression", self.update_expression),
            "query": ("key_condition", self.key_condition),
        }
        if self.operation in _op_requires:
            field_name, value = _op_requires[self.operation]
            if not value:
                raise ValueError(
                    f"DynamoDBTask(operation={self.operation!r}) requires '{field_name}'."
                )
        if not self.step_id:
            self.step_id = f"DynamoDB_{self.operation}"
        dag = get_current_dag()
        if dag:
            dag.add_step(self)


@dataclass(eq=False)
class SNSTask(Step):
    """
    Publish to SNS topic.
    
    Example:
        notify = SNSTask(
            step_id="notify_team",
            topic_arn="arn:aws:sns:us-east-1:123456789012:alerts",
            message="{% 'The orders pipeline started for ' & $states.input.current_date %}",
            subject="Orders"
        )
    """
    step_id: str = ""
    step_type: str = "sns"
    
    topic_arn: str = ""
    message: str = ""
    subject: Optional[str] = None
    message_attributes: Optional[Dict[str, Any]] = None
    
    def __post_init__(self):
        if not self.topic_arn:
            raise ValueError("SNSTask(...) requires 'topic_arn'.")
        if not self.message:
            raise ValueError("SNSTask(...) requires 'message'.")
        if not self.step_id:
            self.step_id = "SNS_Publish"
        dag = get_current_dag()
        if dag:
            dag.add_step(self)


@dataclass(eq=False)
class SQSTask(Step):
    """
    Send message to SQS queue.
    
    Example:
        enqueue = SQSTask(
            step_id="enqueue_job",
            queue_url="https://sqs.us-east-1.amazonaws.com/123/my-queue",
            message_body="{% $string({'date': $states.input.current_date}) %}"  # a string: any other value sends the run's input
        )
    """
    step_id: str = ""
    step_type: str = "sqs"
    
    queue_url: str = ""
    message_body: Any = None
    delay_seconds: int = 0
    message_attributes: Optional[Dict[str, Any]] = None
    message_group_id: Optional[str] = None  # For FIFO queues
    
    def __post_init__(self):
        if not self.queue_url:
            raise ValueError("SQSTask(...) requires 'queue_url'.")
        if not self.step_id:
            self.step_id = "SQS_SendMessage"
        dag = get_current_dag()
        if dag:
            dag.add_step(self)


@dataclass(eq=False)
class S3Task(Step):
    """
    S3 operations.
    
    Example:
        # Get object
        get_data = S3Task(
            step_id="get_input",
            operation="get_object",
            bucket="my-bucket",
            key="{% 'input/' & $states.input.current_date & '/data.json' %}"
        )
        
        # Put object  
        save_data = S3Task(
            step_id="save_output",
            operation="put_object",
            bucket="my-bucket",
            key="{% 'markers/' & $states.input.current_date & '/started.json' %}",
            body="{% $string({'date': $states.input.current_date}) %}"
        )
    """
    step_id: str = ""
    step_type: str = "s3"
    
    operation: str = "get_object"  # get_object, put_object, copy_object, delete_object
    bucket: str = ""
    key: str = ""
    
    # For put_object
    body: Any = None
    content_type: Optional[str] = None
    
    # For copy_object
    copy_source: Optional[str] = None
    
    result_path: str = "$.s3_result"
    
    def __post_init__(self):
        if not self.bucket:
            raise ValueError("S3Task(...) requires 'bucket'.")
        if not self.key:
            raise ValueError("S3Task(...) requires 'key'.")
        from .generators import _S3_RESOURCES
        if self.operation not in _S3_RESOURCES:
            raise ValueError(
                f"S3Task: invalid operation {self.operation!r}. "
                f"Valid: {sorted(_S3_RESOURCES)}"
            )
        if self.operation == "put_object" and not self.body:
            raise ValueError("S3Task(operation='put_object') requires 'body'.")
        if self.operation == "copy_object" and not self.copy_source:
            raise ValueError("S3Task(operation='copy_object') requires 'copy_source'.")
        if not self.step_id:
            self.step_id = f"S3_{self.operation}"
        dag = get_current_dag()
        if dag:
            dag.add_step(self)


@dataclass(eq=False)
class GlueTask(Step):
    """
    Run AWS Glue job.

    Example:
        etl_job = GlueTask(
            step_id="run_etl",
            job_name="my-etl-job",
            arguments={
                "--source_path": "s3://bucket/input/",
                "--target_path": "s3://bucket/output/",
                "--partition": "region=EU",
            }
        )

    Note:
        ``arguments`` values are passed to Glue verbatim — polyris does NOT
        template them. See ``@task.glue_job`` for details.
    """
    step_id: str = ""
    step_type: str = "glue"

    job_name: str = ""
    arguments: Optional[Dict[str, str]] = None

    # Sync vs async
    wait_for_completion: bool = True

    def __post_init__(self):
        if not self.job_name:
            raise ValueError("GlueTask(...) requires 'job_name'.")
        from .task import _reject_template_syntax
        if self.arguments:
            for _k, _v in self.arguments.items():
                _reject_template_syntax(f"GlueTask(arguments={{{_k!r}: ...}})", _v)
        if not self.step_id:
            self.step_id = f"Glue_{self.job_name}"
        dag = get_current_dag()
        if dag:
            dag.add_step(self)


@dataclass(eq=False)
class AthenaTask(Step):
    """
    Run Athena query.

    Example:
        query = AthenaTask(
            step_id="run_query",
            query_string="SELECT * FROM sales WHERE region = 'EU'",
            database="my_database",
            output_location="s3://bucket/athena-results/"
        )

    Note:
        ``query_string`` is passed to Athena verbatim — polyris does NOT
        template it. See ``@task.athena_query`` for details.
    """
    step_id: str = ""
    step_type: str = "athena"

    query_string: str = ""
    database: str = ""
    output_location: str = ""
    workgroup: str = "primary"

    wait_for_completion: bool = True

    def __post_init__(self):
        if not self.query_string:
            raise ValueError("AthenaTask(...) requires 'query_string'.")
        if not self.database:
            raise ValueError("AthenaTask(...) requires 'database'.")
        if not self.output_location:
            raise ValueError("AthenaTask(...) requires 'output_location'.")
        from .task import _reject_template_syntax
        _reject_template_syntax("AthenaTask(query_string=...)", self.query_string)
        if not self.step_id:
            self.step_id = "Athena_Query"
        dag = get_current_dag()
        if dag:
            dag.add_step(self)


@dataclass(eq=False)
class ECSTask(Step):
    """
    Run ECS/Fargate task. It runs as a task, as ``@task.ecs_task`` does: ``overrides`` are its
    ``container_overrides``, in Step Functions' PascalCase keys, and each container listed under
    ``ContainerOverrides`` gets the ``POLYRIS_*`` variables (``POLYRIS_RUN_DATE`` is the run's date).
    
    Example:
        container_job = ECSTask(
            step_id="run_container",
            cluster="my-cluster",
            task_definition="my-task",
            launch_type="FARGATE",
            subnets=["subnet-0a1b2c3d4e5f"],
            overrides={
                "ContainerOverrides": [{
                    "Name": "main",
                    "Environment": [{"Name": "MODE", "Value": "full"}]
                }]
            }
        )
    """
    step_id: str = ""
    step_type: str = "ecs"
    
    cluster: str = ""
    task_definition: str = ""
    launch_type: str = "FARGATE"  # FARGATE or EC2
    
    # Network config for Fargate
    subnets: Optional[List[str]] = None
    security_groups: Optional[List[str]] = None
    assign_public_ip: str = "DISABLED"
    
    # Overrides
    overrides: Optional[Dict[str, Any]] = None
    
    wait_for_completion: bool = True
    
    def __post_init__(self):
        if not self.cluster:
            raise ValueError("ECSTask(...) requires 'cluster'.")
        if not self.task_definition:
            raise ValueError("ECSTask(...) requires 'task_definition'.")
        # Mirrors @task.ecs_task()'s identical check (polyris/task.py) — Fargate
        # tasks run in an ENI and require at least one subnet; an empty
        # Subnets list fails opaquely at runTask. This is a separate,
        # independent construction path (a direct Step, not the @task.ecs_task
        # decorator) that previously had no such check at all.
        if self.launch_type == "FARGATE" and not self.subnets:
            raise ValueError(
                "ECSTask(launch_type='FARGATE') requires subnets "
                "(Fargate tasks run in an ENI). Pass subnets=[...]."
            )
        if not self.step_id:
            self.step_id = "ECS_RunTask"
        dag = get_current_dag()
        if dag:
            dag.add_step(self)


@dataclass(eq=False)
class EventBridgeTask(Step):
    """
    Put events to EventBridge.
    
    Example:
        emit_event = EventBridgeTask(
            step_id="emit_completion",
            event_bus="default",
            source="my.pipeline",
            detail_type="PipelineCompleted",
            detail="{% $string({'status': 'success'}) %}"  # a string: any other value sends the run's input
        )
    """
    step_id: str = ""
    step_type: str = "eventbridge"
    
    event_bus: str = "default"
    source: str = ""
    detail_type: str = ""
    detail: Optional[Dict[str, Any]] = None
    
    def __post_init__(self):
        if not self.source:
            raise ValueError("EventBridgeTask(...) requires 'source'.")
        if not self.detail_type:
            raise ValueError("EventBridgeTask(...) requires 'detail_type'.")
        if not self.step_id:
            self.step_id = "EventBridge_PutEvents"
        dag = get_current_dag()
        if dag:
            dag.add_step(self)


@dataclass(eq=False)
class BedrockTask(Step):
    """
    Invoke Bedrock model (AI/ML).
    
    Example:
        ai_process = BedrockTask(
            step_id="analyze_text",
            model_id="anthropic.claude-3-sonnet",
            body={
                "prompt": "{% 'Write a title for the sales report of ' & $states.input.current_date %}",
                "max_tokens": 1000
            }
        )
    """
    step_id: str = ""
    step_type: str = "bedrock"
    
    model_id: str = ""
    body: Optional[Dict[str, Any]] = None
    content_type: str = "application/json"
    accept: str = "application/json"
    
    result_path: str = "$.ai_result"
    
    def __post_init__(self):
        if not self.model_id:
            raise ValueError("BedrockTask(...) requires 'model_id'.")
        if not self.body:
            raise ValueError("BedrockTask(...) requires 'body'.")
        if not self.step_id:
            self.step_id = "Bedrock_InvokeModel"
        dag = get_current_dag()
        if dag:
            dag.add_step(self)
