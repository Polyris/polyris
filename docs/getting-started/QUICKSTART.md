# Quickstart: install polyris in your AWS account

From a blank AWS account to a pipeline running in the polyris Console, in about 20 minutes, most of it waiting for the install. Want to look first? [Try it without AWS](TRY_LOCALLY.md).

You need:

- **Python 3.11+**
- **AWS credentials** for the account you install into, from any standard source: `aws configure`, SSO, environment variables. They need `AdministratorAccess`, or `PowerUserAccess` with `IAMFullAccess` (a narrower list: [IAM_PERMISSIONS.md](../deployment/IAM_PERMISSIONS.md#least-privilege-alternative)).
- **An AWS region**, from your profile or `AWS_REGION`. polyris installs into it.

## 1. Install the CLI

```bash
curl -fsSL https://github.com/Polyris/polyris/releases/latest/download/install.sh | bash
```

If the installer says that `~/.local/bin` is not on your `PATH`, run the `export PATH=…` line it prints; otherwise the next command is not found.

## 2. Install the platform

```bash
polyris-up
```

It asks for a **namespace** (a prefix unique to you, e.g. your org), a **stage** (default `dev`) and an **admin email**, then installs everything (10–15 minutes). It ends with the console's address, the deploy policy for your teammates, and your login:

```text
✅ Polyris v1.4.0 is up: acme-dev
   Console:  https://d1234abcd.cloudfront.net
   …
   Login:    you@acme.com — Cognito has emailed a temporary password.
```

To find the console URL again, open the stack `<namespace>-<stage>` in the CloudFormation console and read the output `ConsoleUiUrl`.

## 3. Deploy a first pipeline

```bash
polyris-init hello-world --hello
cd hello-world
polyris-deploy
```

`polyris-init` writes one file, `dag.py`:

```python
from polyris import DAG, task

with DAG(
    dag_id="hello-world",
    schedule=None,  # manual runs only — start it from the console
    description="Hello world — verifies the platform is wired up",
) as dag:

    @task.sfn(arn="arn:aws:states:us-east-1:123456789012:stateMachine:acme-dev-polyris-test-quick")
    def hello():
        """Runs the platform's built-in test Step Function."""

    hello()
```

The task runs a small state machine that came with the platform. Your own pipeline points its tasks at your Glue jobs, Lambda functions and other resources in the same way. `polyris-deploy` turns the file into a Step Functions state machine in your account.

## 4. Run it

Open the console URL from step 2 and sign in with your email and the emailed temporary password; the console then asks you to choose your own. Find `hello-world`, press **Run** and confirm the dialog. The task turns green in under a minute.

It runs only when you press **Run**. To remove it, run `polyris-destroy` in its folder.

## Next steps

| I want to... | Go to |
|---|---|
| Write a real pipeline, step by step | [FIRST_PIPELINE.md](FIRST_PIPELINE.md) |
| Look up a task type or a parameter | [DSL.md](../features/DSL.md) |
| Know what to do when a task fails | [handle-a-failed-task.md](../how-to/handle-a-failed-task.md) |
| Let teammates deploy their pipelines | [IAM_PERMISSIONS.md](../deployment/IAM_PERMISSIONS.md#deploy--per-pipeline-polyris-deploy) |
| Upgrade, change settings, add users or stages, remove polyris | [manage-the-platform.md](../how-to/manage-the-platform.md) |
| Install from AWS CloudShell | [manage-the-platform.md](../how-to/manage-the-platform.md#install-from-aws-cloudshell) |
| Run polyris from a checkout of this repo | [FROM_SOURCE.md](../deployment/FROM_SOURCE.md) |
| See what was created in my account | [INFRASTRUCTURE.md](../deployment/INFRASTRUCTURE.md) |
| Fix a problem | [TROUBLESHOOTING.md](../operations/TROUBLESHOOTING.md) |
