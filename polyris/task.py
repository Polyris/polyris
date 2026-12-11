"""
Task classes for SFN-DSL.

This module contains:
- TaskInstance: Result of calling a @task decorated function
- Task: A task in the pipeline
- TaskDecorator: Task decorator
- task: Singleton TaskDecorator instance
"""

from typing import List, Optional, Dict, Any, Union, Callable, Tuple, TYPE_CHECKING, TypedDict, Unpack, Mapping, Set
from dataclasses import dataclass, field
from datetime import timedelta
from types import MappingProxyType

from .constants import TriggerRuleLiteral, TaskTypeLiteral
from .context import get_current_dag
from .xcom import XComArg

if TYPE_CHECKING:
    from .steps import Step
    from .dag import DAG

# ============================================
# Task-config verbatim-string guard
# ============================================
# polyris forwards `query_string` (Athena) and `batch_parameters` values
# (Batch) to the AWS service verbatim — no Jinja/JSONata templating layer.
# A `{{ ... }}` or `{% ... %}` placeholder in these fields reaches the
# service as literal characters and either breaks the SQL parser (Athena:
# `InvalidRequestException — mismatched input '{'`) or becomes a useless
# string parameter (Batch). Fail loudly at DAG-definition time so the
# author sees it during `polyris-validate`, not after deploy.
# See polyris/CLAUDE.md "Task-config string fields are passed verbatim".
_TEMPLATE_MARKERS = ("{{", "{%")


def _reject_template_syntax(field_name: str, value: Any) -> None:
    """Raise ValueError if ``value`` contains Jinja / JSONata template markers.

    ``field_name`` is used in the error message to point the author at the
    exact field that's misusing the syntax.
    """
    if not isinstance(value, str):
        return
    for marker in _TEMPLATE_MARKERS:
        if marker in value:
            raise ValueError(
                f"{field_name} contains {marker!r} — polyris does not template "
                f"this field. The value is passed to the AWS service verbatim, "
                f"so {marker!r} reaches it as literal characters and breaks "
                f"the SQL parser / becomes a useless string parameter. "
                f"Interpolate at DAG-definition time using a Python f-string, "
                f"or route the runtime value through a Lambda-front task."
            )


# ============================================
# Task Instance - Result of calling a task
# ============================================

class TaskInstance:
    """
    Result of calling a @task decorated function.
    Tracks dependencies based on XComArg inputs.
    """
    def __init__(self, task: 'Task', args: Optional[Tuple] = None, kwargs: Optional[Dict] = None):
        self.task = task
        self.args = args or ()
        self.kwargs = kwargs or {}
        self._downstream: List['TaskInstance'] = []
        self._upstream: List['TaskInstance'] = []
        
        # Extract dependencies from XComArg arguments
        self._extract_dependencies()
        
        # Register with DAG
        if task._dag:
            task._dag._add_task_instance(self)
    
    def _link_upstream(self, upstream: 'TaskInstance') -> None:
        """Record a dependency edge to ``upstream`` (instance + Task level), deduped."""
        if upstream not in self._upstream:
            self._upstream.append(upstream)
        if self not in upstream._downstream:
            upstream._downstream.append(self)
        self.task._add_dependency(upstream.task)

    def _extract_dependencies(self):
        """Extract task dependencies from XComArg / TaskInstance arguments.

        Accepts an XComArg, a TaskInstance, or a list of either (other values are
        ignored). All three resolve to the upstream TaskInstance the edge points to.
        """
        def as_upstream(value) -> Optional['TaskInstance']:
            if isinstance(value, XComArg):
                return value.task_instance
            if isinstance(value, TaskInstance):
                return value
            return None

        for arg in list(self.args) + list(self.kwargs.values()):
            items = arg if isinstance(arg, list) else [arg]
            for item in items:
                upstream = as_upstream(item)
                if upstream is not None:
                    self._link_upstream(upstream)
    
    @property
    def output(self) -> XComArg:
        """Get XComArg representing this task's output."""
        return XComArg(self)
    
    @property
    def wait_before(self):
        """Proxy wait_before to underlying Task."""
        return self.task.wait_before
    
    @wait_before.setter
    def wait_before(self, value):
        """Set wait_before on underlying Task."""
        self.task.wait_before = value
    
    def __rshift__(self, other: Union['TaskInstance', List['TaskInstance']]) -> Union['TaskInstance', List['TaskInstance']]:
        """task1() >> task2() sets task2 downstream of task1"""
        # Import here to avoid circular imports
        from .task_group import TaskGroup
        from .steps import Step
        from .helpers import Label
        
        if isinstance(other, TaskGroup):
            # Connect to all roots of the group
            for root in other.roots:
                root._add_dependency(self.task)
            return other
        elif isinstance(other, Label):
            # TaskInstance >> Label: store upstream in label and return label
            other._upstream = self
            return other
        elif isinstance(other, Step):
            # TaskInstance >> Step: add task as dependency of step
            other._add_dependency(self.task)
            return other
        elif isinstance(other, list):
            for t in other:
                if isinstance(t, Step):
                    t._add_dependency(self.task)
                else:
                    self._set_downstream(t)
            return other
        else:
            self._set_downstream(other)
            return other
    
    def __lshift__(self, other: Union['TaskInstance', List['TaskInstance']]) -> Union['TaskInstance', List['TaskInstance']]:
        """task2() << task1() sets task2 downstream of task1.

        Two bugs fixed here:

        1. Chain-breaking: every branch previously returned `self` instead
           of `other`. For `a << b << c` (Python evaluates left-to-right as
           `(a << b) << c`), returning `self` from `a << b` means the second
           operation becomes `a << c` again — `b` is silently skipped out of
           the chain entirely. For `load << transform << extract` (a real,
           three-or-more-item chain), this silently produced `load` depending
           on BOTH `transform` and `extract` directly, with `transform` having
           no dependency on `extract` at all, and no error anywhere to
           reveal the wrong graph. `__rshift__` already returns `other` for
           exactly this reason (verified: `>>` chaining is correct); `<<` now
           matches.

        2. Type-asymmetry: every operand type __rshift__ supports (TaskGroup,
           Step, Label, list-with-Steps) must also work reversed via <<, or
           the two operators silently stop being equivalent ways to write the
           same edge. Previously only a bare TaskInstance/list-of-instances
           worked; TaskGroup, Step, and Label all raised AttributeError
           ('object has no attribute _set_downstream'), since that method
           only exists on TaskInstance.
        """
        from .task_group import TaskGroup
        from .steps import Step
        from .helpers import Label

        if isinstance(other, TaskGroup):
            # Mirror of __rshift__'s "connect to all roots": here self is
            # downstream, so connect it after all of the group's leaves.
            for leaf in other.leaves:
                self.task._add_dependency(leaf)
            return other
        elif isinstance(other, Label):
            # Delegate to Label's own reverse-chain support (task2 << Label
            # << task1 completes as task1 >> task2 once both ends are known).
            return other.__rlshift__(self)
        elif isinstance(other, Step):
            # Mirror of __rshift__'s Step branch (which adds the *task* as a
            # dependency of the step): here self is downstream, so add the
            # step as a dependency of self.task instead.
            self.task._add_dependency(other)
            return other
        elif isinstance(other, list):
            for t in other:
                if isinstance(t, Step):
                    self.task._add_dependency(t)
                else:
                    t._set_downstream(self)
            return other
        else:
            other._set_downstream(self)
            return other
    
    def __rrshift__(self, other) -> 'TaskInstance':
        """[task1(), task2()] >> task3() or Step >> task()"""
        from .steps import Step
        
        if isinstance(other, Step):  # pragma: no cover -- Step.__rshift__ handles TaskInstance directly, so `step >> task()` never falls through to here
            # Step >> TaskInstance: add step as dependency
            self.task._add_dependency(other)
            return self
        elif isinstance(other, list):
            for t in other:
                if isinstance(t, Step):
                    self.task._add_dependency(t)
                else:
                    t._set_downstream(self)
            return self
        return NotImplemented

    def _set_downstream(self, task_instance: 'TaskInstance'):
        """Set a task instance as downstream."""
        if task_instance not in self._downstream:
            self._downstream.append(task_instance)
        if self not in task_instance._upstream:
            task_instance._upstream.append(self)
        task_instance.task._add_dependency(self.task)
    
    def set_downstream(self, task_or_list):
        """Explicitly set downstream task(s)."""
        self >> task_or_list
    
    def set_upstream(self, task_or_list):
        """Explicitly set upstream task(s)."""
        self << task_or_list

# ============================================
# Task Definition
# ============================================

@dataclass(eq=False)
class Task:
    """
    A task in the pipeline.
    
    Supports multiple execution types via task_type:
    - sfn: Nested Step Function (default)
    - lambda: Direct Lambda invocation
    - glue: AWS Glue job
    - ecs: ECS/Fargate task
    - athena: Athena query
    """
    task_id: str
    python_callable: Optional[Callable] = None
    
    # Task type - determines how task is executed
    task_type: TaskTypeLiteral = "sfn"
    
    # === Common fields (all task types) ===
    
    # ARN mapping (for sfn/lambda)
    arn: str = ""
    
    # Cross-account execution
    role: str = "same"  # 'same', a key of config.py's roles dict (e.g. 'analytics'), or a role ARN
    
    retries: int = 0
    retry_delay: timedelta = field(default_factory=lambda: timedelta(minutes=5))
    max_retry_delay: Optional[timedelta] = None
    retry_exponential_backoff: bool = False
    retry_jitter: bool = False
    
    # One attempt of the work; None: no limit (ADR #137 §5). A timeout is a failed attempt.
    execution_timeout: Optional[timedelta] = None
    # A cap on all of the task's waiting; None: no cap of its own (a wait_for wait still ends
    # after 7 days). It never falls back to execution_timeout (ADR #137 §5).
    orchestration_timeout: Optional[timedelta] = None
    
    
    trigger_rule: TriggerRuleLiteral = "all_success"
    
    
    doc: str = ""
    doc_md: str = ""
    
    # Backfill behavior
    skip_on_backfill: bool = False  # Skip this task during backfill runs (ADR #12, ADR #60)
    
    # SFN-specific
    wait_before: Union[int, timedelta] = 0  # Wait before starting (seconds or timedelta)
    
    # === Lambda-specific fields ===
    function_name: str = ""  # Lambda function name (if not using arn)
    payload: Optional[Dict[str, Any]] = None  # Lambda payload
    
    # === Glue-specific fields ===
    job_name: str = ""  # Glue job name
    glue_arguments: Optional[Dict[str, str]] = None  # --key=value job arguments
    allocated_capacity: Optional[int] = None  # integer DPUs (deprecated; use max_capacity)
    max_capacity: Optional[float] = None  # float DPUs; mutually exclusive with worker_type/number_of_workers
    worker_type: Optional[str] = None  # G.1X, G.2X, etc. (PySpark only)
    number_of_workers: Optional[int] = None
    command_name: Optional[str] = None  # "pythonshell" or "glueetl" — enables cross-type validation

    # === ECS-specific fields ===
    cluster: str = ""
    task_definition: str = ""
    launch_type: str = "FARGATE"
    subnets: Optional[List[str]] = None
    security_groups: Optional[List[str]] = None
    container_overrides: Optional[Dict[str, Any]] = None  # RunTask's Overrides, in Step Functions' PascalCase keys
    assign_public_ip: str = "DISABLED"  # ENABLED for Fargate in a public subnet w/o NAT

    # === Athena-specific fields ===
    query_string: str = ""
    database: str = ""
    output_location: str = ""
    workgroup: str = "primary"

    # === EMR-specific fields ===
    emr_cluster_id: str = ""
    emr_step: Optional[Dict[str, Any]] = None

    # === Batch-specific fields ===
    job_definition: str = ""
    job_queue: str = ""
    batch_parameters: Optional[Dict[str, str]] = None  # Batch SubmitJob parameters
    
    # === Asset-based orchestration ===
    # Assets this task produces (emits events when task succeeds)
    outlets: List[Any] = field(default_factory=list)  # List[Asset]
    # Assets this task consumes (for lineage tracking)
    inlets: List[Any] = field(default_factory=list)   # List[Asset]
    # Assets to wait for before execution (pull-based cross-pipeline deps)
    # Supports: Asset, AssetRef (from .within()), AssetAll, AssetAny
    wait_for: List[Any] = field(default_factory=list)  # List[Asset | AssetRef]
    
    # Internal
    # Runtime truth: mixed DAGs bridge Steps into task deps (see __rshift__).
    # init=False: write path is _add_dependency only; direct constructor kwarg
    # would populate the list without updating _dependency_set (silent desync).
    dependencies: List[Union['Task', 'Step']] = field(default_factory=list, init=False, repr=False)
    _dependency_set: Set[Any] = field(default_factory=set, init=False, repr=False)  # Set[Union[Task, Step]] — Any avoids circular TYPE_CHECKING import
    _dag: Optional['DAG'] = field(default=None, repr=False)
    _task_instances: List[TaskInstance] = field(default_factory=list, repr=False)

    def _add_dependency(self, dep: Union['Task', 'Step']) -> None:
        if dep not in self._dependency_set:
            self._dependency_set.add(dep)
            self.dependencies.append(dep)

    def __post_init__(self):
        """Register asset relationships after task creation."""
        # Register this task as producer for outlet assets
        for asset in self.outlets:
            if hasattr(asset, 'add_producer'):
                asset.add_producer(self)
        
        # Register this task as consumer for inlet assets
        for asset in self.inlets:
            if hasattr(asset, 'add_consumer'):
                asset.add_consumer(self)
    
    @property
    def node_id(self) -> str:
        """Unique identifier for this node in the DAG graph."""
        return self.task_id
    
    @property
    def execution_timeout_seconds(self) -> Optional[int]:
        """One attempt's limit in seconds, or None: no limit."""
        return None if self.execution_timeout is None else int(self.execution_timeout.total_seconds())

    @property
    def orchestration_timeout_seconds(self) -> Optional[int]:
        """The cap on all of the task's waiting in seconds, or None: no cap of its own."""
        return None if self.orchestration_timeout is None else int(self.orchestration_timeout.total_seconds())
    
    @property
    def retry_delay_seconds(self) -> int:
        """Retry delay in seconds."""
        return int(self.retry_delay.total_seconds())

    @property
    def max_retry_delay_seconds(self):
        """Max retry backoff delay in seconds, or None if uncapped."""
        return int(self.max_retry_delay.total_seconds()) if self.max_retry_delay else None
    
    @property
    def wait_before_seconds(self) -> int:
        """Wait before in seconds (handles both int and timedelta)."""
        if isinstance(self.wait_before, timedelta):
            return int(self.wait_before.total_seconds())
        return int(self.wait_before) if self.wait_before else 0
    
    def __call__(self, *args, **kwargs) -> TaskInstance:
        """Call task like a function; returns TaskInstance for wiring dependencies."""
        instance = TaskInstance(self, args, kwargs)
        self._task_instances.append(instance)
        return instance
    
    def __rshift__(self, other):
        """task >> other - works on Task objects directly too"""
        if isinstance(other, Task):
            other._add_dependency(self)
            return other
        elif isinstance(other, list):
            for t in other:
                if isinstance(t, Task):
                    t._add_dependency(self)
            return other
        return NotImplemented

    def __lshift__(self, other):
        """task << other.

        Returns `other` (not `self`), matching __rshift__'s convention —
        see TaskInstance.__lshift__'s docstring for why: returning `self`
        breaks 3+-item chains like `c << b << a`, silently dropping `b` out
        of the chain (verified: this exact bug, at the raw-Task level).
        """
        if isinstance(other, Task):
            self._add_dependency(other)
            return other
        elif isinstance(other, list):
            for t in other:
                if isinstance(t, Task):
                    self._add_dependency(t)
            return other
        return NotImplemented

    def __rrshift__(self, other):
        """[task1, task2] >> task"""
        if isinstance(other, list):
            for t in other:
                if isinstance(t, Task):
                    self._add_dependency(t)
            return self
        return NotImplemented

# ============================================
# Task Decorator
# ============================================

class CommonTaskKwargs(TypedDict, total=False):
    """Parameters shared by every @task.<type> variant decorator (ADR #109).

    Single declaration replaces the former 7x-duplicated signature block.
    Defaults live in ONE place: DEFAULT_ARGS for the parameters a DAG's
    default_args may set, TaskDecorator._create_task for the others. Adding a
    common task parameter = add it here + to _create_task (+ Task field), and
    to DEFAULT_ARGS when default_args may set it; every variant picks it up
    automatically.
    """
    task_id: Optional[str]
    role: str
    wait_before: Union[int, timedelta]
    retries: Optional[int]
    retry_delay: Optional[timedelta]
    retry_exponential_backoff: bool
    retry_jitter: bool
    max_retry_delay: Optional[timedelta]
    execution_timeout: Optional[timedelta]
    orchestration_timeout: Optional[timedelta]
    trigger_rule: TriggerRuleLiteral
    skip_on_backfill: bool
    # Asset-based orchestration — available on every task type via **common
    # (ADR #109). These reach _create_task, the Task fields, and the generator,
    # all of which handle assets generically regardless of task_type.
    outlets: Optional[List[Any]]
    inlets: Optional[List[Any]]
    wait_for: Optional[List[Any]]

_COMMON_TASK_PARAMS = frozenset(CommonTaskKwargs.__annotations__)

#: The keys of an EMR StepConfig that run_task sends (Run_Task_EMR in run_task/sfn.tpl.json).
EMR_STEP_KEYS = frozenset({"Name", "ActionOnFailure", "HadoopJarStep"})
EMR_JAR_STEP_KEYS = frozenset({"Jar", "Args", "Properties"})

#: The keys of a DAG's ``default_args`` that polyris applies: each sets the common parameter of that name for every
#: task of the DAG that does not set its own, and a task that sets neither gets the value here. ``_create_task``
#: applies these and no others; ``polyris-deploy`` and ``polyris-validate -v`` warn about any other key (Airflow's
#: ``owner``, ``email``).
DEFAULT_ARGS: Mapping[str, Any] = MappingProxyType({
    "retries": 0,
    "retry_delay": timedelta(minutes=5),
    "retry_exponential_backoff": False,
    "retry_jitter": False,
    "max_retry_delay": None,
    "execution_timeout": None,
    "orchestration_timeout": None,
    "trigger_rule": "all_success",
    "wait_before": 0,
    "skip_on_backfill": False,
    "role": "same",
})

def _validate_common_kwargs(decorator_name: str, common: Mapping[str, object]) -> None:
    """Strict-kwargs guard (ADR #106, parameter parity D5): typos in common params raise
    immediately with the decorator's own name, instead of surfacing as a
    confusing _create_task error."""
    unknown = set(common) - _COMMON_TASK_PARAMS
    if unknown:
        raise TypeError(
            f"task.{decorator_name}() got an unexpected keyword argument "
            f"{sorted(unknown)[0]!r}"
        )

#: The decorator of each task type, so a refusal names the one the user wrote.
_DECORATOR_OF = {"sfn": "sfn", "lambda": "lambda_function", "glue": "glue_job", "ecs": "ecs_task",
                 "athena": "athena_query", "emr": "emr_step", "batch": "batch_job"}


def _reject_duplicate_outlets(task_type: str, task_id: str, outlets: List[Any]) -> None:
    """The same asset twice in a task's outlets: its success transaction puts one key twice,
    which DynamoDB cancels every time, so the success could never be recorded (ADR #137 §8)."""
    seen: Set[str] = set()
    for asset in outlets:
        name = getattr(asset, 'name', None) or str(asset)
        if name in seen:
            raise ValueError(
                f"@task.{_DECORATOR_OF.get(task_type, task_type)}: outlets of task '{task_id}' name asset "
                f"'{name}' twice. List each asset once, e.g. outlets=[orders, customers]."
            )
        seen.add(name)


class TaskDecorator:
    """
    Task decorator with service-specific variants.

    IMPORTANT: Base @task is not allowed - you must use a service-specific decorator.
    Every decorator orchestrates an *existing* AWS resource; polyris does not
    provision the state machine / function / job / cluster on your behalf.

        @task.sfn(arn="arn:aws:states:...:stateMachine:etl")          # Step Function
        @task.lambda_function(function_name="...")                    # Lambda
        @task.glue_job(job_name="...")                                # Glue Job
        @task.ecs_task(cluster="...", task_definition="...")          # ECS / Fargate
        @task.athena_query(query_string="...", database="...")        # Athena
        @task.emr_step(emr_cluster_id="...", emr_step={...})          # EMR step
        @task.batch_job(job_definition="...", job_queue="...")        # AWS Batch

    All decorators share common parameters:
        - retries, retry_delay, execution_timeout
        - trigger_rule
        - wait_before (rate limiting)
        - role (cross-account execution)
    """
    
    def __call__(
        self,
        _func: Optional[Callable] = None,
        *,
        arn: Optional[str] = None,
        **kwargs
    ) -> Union[Task, Callable]:
        """
        Base @task decorator.
        
        IMPORTANT: Base @task is not allowed - you must use a service-specific decorator.
        This ensures explicit service types for better clarity and validation.
        """
        # Build helpful error message
        error_msg = (
            "Base @task decorator is not allowed. Use a service-specific decorator:\n"
            "  @task.sfn(arn='...')                                 - Step Function\n"
            "  @task.lambda_function(function_name='...')           - Lambda\n"
            "  @task.glue_job(job_name='...')                       - Glue Job\n"
            "  @task.ecs_task(cluster='...', task_definition='...') - ECS / Fargate\n"
            "  @task.athena_query(query_string='...', database='...') - Athena\n"
            "  @task.emr_step(emr_cluster_id='...', emr_step={...}) - EMR step\n"
            "  @task.batch_job(job_definition='...', job_queue='...') - Batch"
        )
        
        if arn is not None:
            error_msg = (
                f"Base @task(arn=...) is not allowed. Use explicit service type:\n"
                f"  @task.sfn(arn='{arn}')  # For Step Functions"
            )
        
        raise TypeError(error_msg)
    
    def _create_task(
        self,
        _func: Optional[Callable] = None,
        *,
        task_id: Optional[str] = None,
        task_type: TaskTypeLiteral = "sfn",
        arn: Optional[str] = None,
        role: Optional[str] = None,
        wait_before: Optional[Union[int, timedelta]] = None,
        retries: Optional[int] = None,
        retry_delay: Optional[timedelta] = None,
        retry_exponential_backoff: Optional[bool] = None,
        retry_jitter: Optional[bool] = None,
        max_retry_delay: Optional[timedelta] = None,
        execution_timeout: Optional[timedelta] = None,
        orchestration_timeout: Optional[timedelta] = None,
        trigger_rule: Optional[TriggerRuleLiteral] = None,
        doc: Optional[str] = None,
        doc_md: Optional[str] = None,
        # Service-specific fields
        function_name: str = "",
        payload: Optional[Dict[str, Any]] = None,
        job_name: str = "",
        glue_arguments: Optional[Dict[str, str]] = None,
        allocated_capacity: Optional[int] = None,
        max_capacity: Optional[float] = None,
        worker_type: Optional[str] = None,
        number_of_workers: Optional[int] = None,
        command_name: Optional[str] = None,
        cluster: str = "",
        task_definition: str = "",
        launch_type: str = "FARGATE",
        subnets: Optional[List[str]] = None,
        security_groups: Optional[List[str]] = None,
        container_overrides: Optional[Dict[str, Any]] = None,
        assign_public_ip: str = "DISABLED",
        query_string: str = "",
        database: str = "",
        output_location: str = "",
        workgroup: str = "primary",
        emr_cluster_id: str = "",
        emr_step: Optional[Dict[str, Any]] = None,
        job_definition: str = "",
        job_queue: str = "",
        batch_parameters: Optional[Dict[str, str]] = None,
        # Asset-based orchestration
        outlets: Optional[List[Any]] = None,
        inlets: Optional[List[Any]] = None,
        wait_for: Optional[List[Any]] = None,  # Assets to wait for (pull-based)
        # Backfill behavior
        skip_on_backfill: Optional[bool] = None,
    ) -> Union[Task, Callable]:
        """Internal method to create Task with all parameters."""
        
        def decorator(func: Callable) -> Task:
            # Get task_id from function name if not provided
            tid = task_id or func.__name__
            
            # Get docstring
            docstring = doc or func.__doc__ or ""
            
            # Get default_args from current DAG context
            dag = get_current_dag()
            default_args = dag.default_args if dag else {}

            # Each key of DEFAULT_ARGS: the task's own value, else the DAG's default_args, else the fallback.
            # None means the task did not set it, so an explicit falsy value (0, False, timedelta(0)) still wins.
            own: Dict[str, Any] = {
                "retries": retries, "retry_delay": retry_delay,
                "retry_exponential_backoff": retry_exponential_backoff, "retry_jitter": retry_jitter,
                "max_retry_delay": max_retry_delay, "execution_timeout": execution_timeout,
                "orchestration_timeout": orchestration_timeout, "trigger_rule": trigger_rule,
                "wait_before": wait_before, "skip_on_backfill": skip_on_backfill, "role": role,
            }
            common: Dict[str, Any] = {key: own[key] if own[key] is not None else default_args.get(key, fallback)
                                      for key, fallback in DEFAULT_ARGS.items()}

            _reject_duplicate_outlets(task_type, tid, outlets or [])
            if common["retries"] > 9:
                raise ValueError(
                    f"retries={common['retries']}: maximum is 9. "
                    "Higher values break timeline event ordering in the Console. "
                    "See docs/features/DSL.md — Common parameters."
                )

            # Create Task with all fields
            t = Task(
                task_id=tid,
                python_callable=func,
                task_type=task_type,
                arn=arn or "",
                **common,
                doc=docstring,
                doc_md=doc_md or "",
                # Lambda-specific
                function_name=function_name,
                payload=payload,
                # Glue-specific
                job_name=job_name,
                glue_arguments=glue_arguments,
                allocated_capacity=allocated_capacity,
                max_capacity=max_capacity,
                worker_type=worker_type,
                number_of_workers=number_of_workers,
                command_name=command_name,
                # ECS-specific
                cluster=cluster,
                task_definition=task_definition,
                launch_type=launch_type,
                subnets=subnets,
                security_groups=security_groups,
                container_overrides=container_overrides,
                assign_public_ip=assign_public_ip,
                # Athena-specific
                query_string=query_string,
                database=database,
                output_location=output_location,
                workgroup=workgroup,
                # EMR-specific
                emr_cluster_id=emr_cluster_id,
                emr_step=emr_step,
                # Batch-specific
                job_definition=job_definition,
                job_queue=job_queue,
                batch_parameters=batch_parameters,
                # Assets
                outlets=outlets or [],
                inlets=inlets or [],
                wait_for=wait_for or [],
            )
            
            # Register with current DAG
            if dag:
                dag.add_task(t)
            
            return t
        
        if _func is not None:  # pragma: no cover -- every service decorator (sfn/lambda_/glue/...) validates its required args before calling _create_task, so bare usage errors out earlier
            return decorator(_func)
        return decorator
    
    def sfn(
        self,
        _func: Optional[Callable] = None,
        *,
        arn: str,  # Required!
        **common: Unpack[CommonTaskKwargs],
    ) -> Union[Task, Callable]:
        """
        Step Function task decorator. Executes a nested Step Function.
        
        Args:
            arn: Step Function ARN (required), as a full ARN.
            outlets: List of Assets this task produces
            inlets: List of Assets this task consumes
            wait_for: List of Assets to wait for before execution (pull-based)
            skip_on_backfill: If True, task is skipped by default during backfill
        
        Example:
            @task.sfn(arn="arn:aws:states:us-east-1:123456789012:stateMachine:nested-workflow", outlets=[my_asset])
            def nested_workflow(): pass
            
            # Cross-pipeline dependency (pull-based)
            @task.sfn(arn="arn:aws:states:us-east-1:123456789012:stateMachine:process", wait_for=[inventory_asset])
            def process(): pass
            
            # With freshness constraint
            @task.sfn(arn="arn:aws:states:us-east-1:123456789012:stateMachine:process", wait_for=[inventory_asset.within(hours=24)])
            def process(): pass
            
            # Skip scraper during backfill
            @task.sfn(arn="arn:aws:states:us-east-1:123456789012:stateMachine:scraper", skip_on_backfill=True)
            def scraper(): pass
        """
        if not arn.strip():
            raise ValueError(
                "@task.sfn arn must not be empty — pass the Step Function ARN, "
                "e.g. arn='arn:aws:states:us-east-1:123456789012:stateMachine:my-etl-job'."
            )
        _validate_common_kwargs("sfn", common)
        return self._create_task(
            _func=_func,
            task_type="sfn",
            arn=arn,
            **common,
        )
    
    def lambda_function(
        self,
        _func: Optional[Callable] = None,
        *,
        function_name: str = "",
        arn: Optional[str] = None,
        payload: Optional[Dict[str, Any]] = None,
        **common: Unpack[CommonTaskKwargs],
    ) -> Union[Task, Callable]:
        """
        Lambda task decorator. Invokes an existing Lambda function directly
        (not via nested Step Function).

        Args:
            function_name: Lambda function name (required if arn not provided)
            arn: Full Lambda ARN (alternative to function_name)
            payload: Input payload for Lambda

        Example:
            @task.lambda_function(function_name="process-data")
            def process(): pass

            @task.lambda_function(arn="arn:aws:lambda:us-east-1:123:function:my-func")
            def my_lambda(): pass
        """
        if not function_name.strip() and not (arn and arn.strip()):
            raise ValueError(
                "@task.lambda_function requires 'function_name' or 'arn' — "
                "e.g. function_name='my-func' or "
                "arn='arn:aws:lambda:us-east-1:123456789012:function:my-func'."
            )

        _validate_common_kwargs("lambda_function", common)
        return self._create_task(
            _func=_func,
            task_type="lambda",
            arn=arn,
            function_name=function_name,
            payload=payload,
            **common,
        )

    def glue_job(
        self,
        _func: Optional[Callable] = None,
        *,
        job_name: str,  # Required!
        glue_arguments: Optional[Dict[str, str]] = None,
        allocated_capacity: Optional[int] = None,
        max_capacity: Optional[float] = None,
        worker_type: Optional[str] = None,
        number_of_workers: Optional[int] = None,
        command_name: Optional[str] = None,
        **common: Unpack[CommonTaskKwargs],
    ) -> Union[Task, Callable]:
        """
        Glue job task decorator. Starts an existing Glue job run.

        Args:
            job_name: Glue job name (required)
            glue_arguments: Job arguments (--key=value)
            worker_type: G.1X, G.2X, etc. (PySpark / glueetl jobs)
            number_of_workers: Number of workers (PySpark / glueetl jobs)
            allocated_capacity: Integer DPUs (Python Shell, deprecated). Use max_capacity
                instead — max_capacity supports fractional values (e.g. 0.0625 = 1/16 DPU).
            max_capacity: Float DPUs (Python Shell). Supports 0.0625 (1/16 DPU) for the
                minimum Python Shell allocation. Mutually exclusive with worker_type/number_of_workers.
            command_name: "pythonshell" or "glueetl" — enables cross-type validation

        Example:
            @task.glue_job(job_name="etl-job", glue_arguments={"--date": "2024-01-01"})
            def etl_job(): pass

            # Python Shell with fractional DPU (1/16)
            @task.glue_job(job_name="light-job", max_capacity=0.0625)
            def light_job(): pass
        """
        if not job_name.strip():
            raise ValueError(
                "@task.glue_job job_name must not be empty — "
                "pass the Glue job name, e.g. job_name='my-etl-job'."
            )
        _GLUE_VALID_COMMAND_NAMES = frozenset({"pythonshell", "glueetl"})
        if command_name is not None and command_name not in _GLUE_VALID_COMMAND_NAMES:
            raise ValueError(
                f"@task.glue_job command_name must be 'pythonshell' or 'glueetl'; got {command_name!r}. "
                f"Python Shell jobs use max_capacity or allocated_capacity; PySpark (glueetl) jobs use worker_type and number_of_workers."
            )
        if command_name == "pythonshell" and (worker_type or number_of_workers):
            raise ValueError(
                "@task.glue_job command_name='pythonshell' (Python Shell) is incompatible with "
                "worker_type and number_of_workers — Python Shell jobs use max_capacity, not worker pools."
            )
        if command_name == "glueetl" and allocated_capacity is not None:
            raise ValueError(
                "@task.glue_job command_name='glueetl' (PySpark) is incompatible with "
                "allocated_capacity — PySpark jobs use worker_type and number_of_workers, not DPU allocation."
            )
        if command_name == "glueetl" and max_capacity is not None:
            raise ValueError(
                "@task.glue_job command_name='glueetl' (PySpark) is incompatible with "
                "max_capacity — PySpark jobs use worker_type and number_of_workers."
            )
        # allocated_capacity must be a whole-number DPU; fractional values (e.g.
        # 0.0625 for 1/16 DPU on Python Shell) require max_capacity instead —
        # AWS StartJobRun rejects AllocatedCapacity when it is not an integer.
        if allocated_capacity is not None and not isinstance(allocated_capacity, int):
            raise ValueError(
                f"@task.glue_job allocated_capacity must be an integer (got {allocated_capacity!r}). "
                "For fractional DPU values (e.g. 0.0625 for 1/16 DPU), use max_capacity instead."
            )
        # max_capacity and allocated_capacity are two names for the same Glue
        # capacity model (MaxCapacity vs AllocatedCapacity in StartJobRun).
        # Setting both would produce conflicting AWS API parameters.
        if max_capacity is not None and allocated_capacity is not None:
            raise ValueError(
                "@task.glue_job max_capacity and allocated_capacity are mutually exclusive — "
                "use max_capacity (supports fractional DPU) or allocated_capacity (integer DPU, deprecated)."
            )
        # MaxCapacity is also mutually exclusive with the WorkerType+NumberOfWorkers model.
        if max_capacity is not None and (worker_type or number_of_workers):
            raise ValueError(
                "@task.glue_job max_capacity is mutually exclusive with "
                "worker_type/number_of_workers (different Glue capacity models)."
            )
        # Glue StartJobRun overrides: WorkerType + NumberOfWorkers go together,
        # and AllocatedCapacity (the deprecated DPU model) is mutually exclusive
        # with the worker pair. Enforce here (the decorator is the validation
        # boundary) rather than failing at the Glue API.
        if bool(worker_type) != bool(number_of_workers):
            raise ValueError(
                "@task.glue_job worker_type and number_of_workers must be set together."
            )
        if allocated_capacity is not None and (worker_type or number_of_workers):
            raise ValueError(
                "@task.glue_job allocated_capacity is mutually exclusive with "
                "worker_type/number_of_workers (different Glue capacity models)."
            )
        _validate_common_kwargs("glue_job", common)
        # Same class of gotcha as `@task.batch_job(batch_parameters=...)` — the
        # dict is forwarded to Glue StartJobRun.Arguments verbatim. A `{{ ds }}`
        # or `{% ... %}` in any value ships to the Glue script as literal text.
        if glue_arguments:
            for _k, _v in glue_arguments.items():
                _reject_template_syntax(
                    f"@task.glue_job(glue_arguments={{{_k!r}: ...}})",
                    _v,
                )
        return self._create_task(
            _func=_func,
            task_type="glue",
            job_name=job_name,
            glue_arguments=glue_arguments,
            allocated_capacity=allocated_capacity,
            max_capacity=max_capacity,
            worker_type=worker_type,
            number_of_workers=number_of_workers,
            command_name=command_name,
            **common,
        )

    def ecs_task(
        self,
        _func: Optional[Callable] = None,
        *,
        cluster: str,  # Required!
        task_definition: str,  # Required!
        launch_type: str = "FARGATE",
        subnets: Optional[List[str]] = None,
        security_groups: Optional[List[str]] = None,
        container_overrides: Optional[Dict[str, Any]] = None,
        assign_public_ip: str = "DISABLED",
        **common: Unpack[CommonTaskKwargs],
    ) -> Union[Task, Callable]:
        """
        ECS task decorator. Runs an existing ECS task definition
        (Fargate or EC2 launch type).

        Args:
            cluster: ECS cluster name (required)
            task_definition: Task definition family name (required).
                Pass the name without a ``:N`` revision suffix, e.g. ``'my-task-def'``,
                not ``'my-task-def:3'`` — polyris always calls the latest active revision.
            launch_type: FARGATE or EC2
            subnets: VPC subnets for Fargate (list of subnet IDs)
            security_groups: Security groups
            container_overrides: RunTask's Overrides, in Step Functions' PascalCase keys
                (``ContainerOverrides``, and ``Name``, ``Command``, ``Environment`` in each
                container). polyris adds its ``POLYRIS_*`` variables (the run's date, xcom's
                context) to each container listed under ``ContainerOverrides``.
                ``polyris-validate`` refuses ECS's camelCase keys; ``polyris-deploy`` and
                ``polyris-validate -v`` warn when no container is named there.

        Example:
            @task.ecs_task(
                cluster="my-cluster",
                task_definition="my-task-def",
                subnets=["subnet-0a1b2c3d4e5f"],
                container_overrides={"ContainerOverrides": [{"Name": "main", "Command": ["python", "job.py"]}]}
            )
            def container_job(): pass
        """
        if not cluster.strip():
            raise ValueError(
                "@task.ecs_task cluster must not be empty — "
                "pass the ECS cluster name, e.g. cluster='my-cluster'."
            )
        if not task_definition.strip():
            raise ValueError(
                "@task.ecs_task task_definition must not be empty — "
                "pass the task definition family name, e.g. task_definition='my-task-def'."
            )
        if subnets is not None and not isinstance(subnets, list):
            raise ValueError(
                f"@task.ecs_task subnets must be a list of subnet IDs, "
                f"got {type(subnets).__name__} {subnets!r}. "
                "Use subnets=['subnet-0a1b2c3d4e5f', ...]."
            )
        _ECS_VALID_LAUNCH_TYPES = frozenset({"FARGATE", "EC2"})
        if launch_type not in _ECS_VALID_LAUNCH_TYPES:
            raise ValueError(
                f"@task.ecs_task launch_type must be 'FARGATE' or 'EC2'; got {launch_type!r}."
            )
        _ECS_VALID_ASSIGN_PUBLIC_IP = frozenset({"ENABLED", "DISABLED"})
        if assign_public_ip not in _ECS_VALID_ASSIGN_PUBLIC_IP:
            raise ValueError(
                f"@task.ecs_task assign_public_ip must be 'ENABLED' or 'DISABLED'; got {assign_public_ip!r}."
            )
        # Fargate runs in an ENI and requires at least one subnet; emitting an
        # empty Subnets list fails opaquely at runTask. Enforce it here (the
        # decorator is the validation boundary). EC2 tasks may omit subnets
        # (bridge/host network mode), so this check is FARGATE-only.
        if launch_type == "FARGATE" and not subnets:
            raise ValueError(
                "@task.ecs_task with launch_type='FARGATE' requires subnets "
                "(Fargate tasks run in an ENI). Pass subnets=[...]."
            )
        _validate_common_kwargs("ecs_task", common)
        return self._create_task(
            _func=_func,
            task_type="ecs",
            cluster=cluster,
            task_definition=task_definition,
            launch_type=launch_type,
            subnets=subnets,
            security_groups=security_groups,
            container_overrides=container_overrides,
            assign_public_ip=assign_public_ip,
            **common,
        )

    def athena_query(
        self,
        _func: Optional[Callable] = None,
        *,
        query_string: str,  # Required!
        database: str,  # Required!
        output_location: str = "",
        workgroup: str = "primary",
        **common: Unpack[CommonTaskKwargs],
    ) -> Union[Task, Callable]:
        """
        Athena query task decorator. Runs a SQL query against an existing
        Athena database.

        Args:
            query_string: SQL query (required)
            database: Athena database (required)
            output_location: S3 path for results (e.g. ``s3://my-bucket/athena-results/``).
                Can be omitted when the workgroup has a default output location configured
                in AWS. If unsure, always pass ``output_location`` explicitly.
            workgroup: Athena workgroup

        Example:
            @task.athena_query(
                query_string="SELECT * FROM sales WHERE region = 'EU'",
                database="analytics",
                output_location="s3://my-bucket/athena-results/"
            )
            def run_query(): pass

        Note:
            ``query_string`` is passed to Athena verbatim — polyris does NOT
            template it. Airflow-style ``{{ ds }}`` and JSONata ``{% ... %}``
            placeholders reach the SQL parser as literal characters and break
            the query. Interpolate at DAG-definition time (Python f-string /
            format) if the value can be resolved before deploy; wrap the query
            in a Lambda-front task if it must be resolved from upstream xcom
            at runtime.
        """
        if not query_string.strip():
            raise ValueError(
                "@task.athena_query query_string must not be empty — "
                'pass the SQL query, e.g. query_string="SELECT * FROM sales".'
            )
        if not database.strip():
            raise ValueError(
                "@task.athena_query database must not be empty — "
                "pass the Athena database name, e.g. database='analytics'."
            )
        _validate_common_kwargs("athena_query", common)
        _reject_template_syntax("@task.athena_query(query_string=...)", query_string)
        return self._create_task(
            _func=_func,
            task_type="athena",
            query_string=query_string,
            database=database,
            output_location=output_location,
            workgroup=workgroup,
            **common,
        )

    def emr_step(
        self,
        _func: Optional[Callable] = None,
        *,
        emr_cluster_id: str,  # Required!
        emr_step: Dict[str, Any],  # Required!
        **common: Unpack[CommonTaskKwargs],
    ) -> Union[Task, Callable]:
        """
        EMR step task decorator. Adds a step to an existing EMR cluster
        (elasticmapreduce:addStep).

        Args:
            emr_cluster_id: EMR cluster ID (required)
            emr_step: Step configuration (required). AWS StepConfig dict;
                see EMR AddJobFlowSteps API for the schema.

        Example:
            @task.emr_step(
                emr_cluster_id="j-2A3BC4D5EF6G",
                emr_step={"Name": "Spark Job", "ActionOnFailure": "CONTINUE",
                          "HadoopJarStep": {"Jar": "command-runner.jar",
                                            "Args": ["spark-submit", "s3://my-data-bucket/jobs/spark_job.py"]}}
            )
            def spark_job(): pass
        """
        if not emr_cluster_id.strip():
            raise ValueError(
                "@task.emr_step emr_cluster_id must not be empty — "
                "pass the EMR cluster ID, e.g. emr_cluster_id='j-2A3BC4D5EF6G'."
            )
        # run_task sends these keys of the StepConfig and no other (Run_Task_EMR), so the decorator
        # refuses the rest: a MainClass was dropped without a word. Name and Jar are required there.
        if not isinstance(emr_step, dict):
            raise ValueError(
                f"@task.emr_step emr_step must be a dict (AWS StepConfig), got "
                f"{type(emr_step).__name__}."
            )
        if "Steps" in emr_step:
            raise ValueError(
                "@task.emr_step emr_step is a single StepConfig (addStep.sync), "
                "not a list. Pass one step, e.g. "
                "emr_step={'Name': ..., 'HadoopJarStep': {'Jar': ...}}."
            )
        jar_step = emr_step.get("HadoopJarStep")
        if not isinstance(jar_step, dict) or not jar_step.get("Jar"):
            raise ValueError(
                "@task.emr_step emr_step requires HadoopJarStep.Jar (e.g. "
                "'command-runner.jar' or an s3:// jar). Got HadoopJarStep="
                f"{jar_step!r}."
            )
        if not str(emr_step.get("Name") or "").strip():
            raise ValueError("@task.emr_step emr_step requires a Name, e.g. emr_step={'Name': 'sessions', ...}.")
        unsent = sorted(set(emr_step) - EMR_STEP_KEYS) + sorted(
            f"HadoopJarStep.{key}" for key in set(jar_step) - EMR_JAR_STEP_KEYS)
        if unsent:
            raise ValueError(
                f"@task.emr_step emr_step: polyris does not send {', '.join(unsent)}. "
                f"A step takes {', '.join(sorted(EMR_STEP_KEYS))}, and HadoopJarStep takes "
                f"{', '.join(sorted(EMR_JAR_STEP_KEYS))}. For a main class, use 'command-runner.jar' with "
                f"Args ['spark-submit', '--class', '<class>', 's3://…/app.jar']."
            )
        _validate_common_kwargs("emr_step", common)
        return self._create_task(
            _func=_func,
            task_type="emr",
            emr_cluster_id=emr_cluster_id,
            emr_step=emr_step,
            **common,
        )

    def batch_job(
        self,
        _func: Optional[Callable] = None,
        *,
        job_definition: str,  # Required!
        job_queue: str,  # Required!
        batch_parameters: Optional[Dict[str, str]] = None,
        **common: Unpack[CommonTaskKwargs],
    ) -> Union[Task, Callable]:
        """
        AWS Batch job task decorator. Submits an existing Batch job definition
        to a job queue.

        Args:
            job_definition: Batch job definition name (required).
                Pass the name without a ``:N`` revision suffix, e.g. ``'my-etl-job'``,
                not ``'my-etl-job:3'`` — polyris always calls the latest active revision.
            job_queue: Batch job queue name (required)
            batch_parameters: Job parameters

        Example:
            @task.batch_job(
                job_definition="my-etl-job",
                job_queue="my-queue"
            )
            def batch_job(): pass
        """
        if not job_definition.strip():
            raise ValueError(
                "@task.batch_job job_definition must not be empty — "
                "pass the Batch job definition name, e.g. job_definition='my-etl-job'."
            )
        if not job_queue.strip():
            raise ValueError(
                "@task.batch_job job_queue must not be empty — "
                "pass the Batch job queue name, e.g. job_queue='my-queue'."
            )
        _validate_common_kwargs("batch_job", common)
        if batch_parameters:
            for _k, _v in batch_parameters.items():
                _reject_template_syntax(
                    f"@task.batch_job(batch_parameters={{{_k!r}: ...}})",
                    _v,
                )
        return self._create_task(
            _func=_func,
            task_type="batch",
            job_definition=job_definition,
            job_queue=job_queue,
            batch_parameters=batch_parameters,
            **common,
        )

# Create singleton instance
task = TaskDecorator()
