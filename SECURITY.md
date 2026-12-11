# Security Policy

## Supported Versions

Fixes, security fixes included, come in the latest release only.

| Version | Security fixes |
| ------- | -------------- |
| The latest release | Yes |
| Any older release | No: [upgrade](docs/how-to/manage-the-platform.md#upgrade) |

## Reporting a Vulnerability

**Please do not report security vulnerabilities through public GitHub issues,
discussions, or pull requests.**

Instead, report them privately through one of the following channels:

- **GitHub Security Advisories** (preferred): use the
  ["Report a vulnerability"](https://github.com/Polyris/polyris/security/advisories/new)
  button on the repository's *Security* tab.
- **Email**: security@quintagroup.com

Please include as much of the following as you can:

- The type of issue (e.g. injection, privilege escalation, secret exposure, SSRF).
- The affected component (SDK, Console API, generated CloudFormation/Step Functions, UI).
- Step-by-step instructions to reproduce, and a proof-of-concept if possible.
- The impact, including how an attacker might exploit it.

## What to Expect

- **Acknowledgement** within 3 business days.
- An initial assessment and severity classification within 10 business days.
- Coordinated disclosure: we will work with you on a fix and a public advisory,
  and credit you in the release notes unless you prefer to remain anonymous.

Please give us a reasonable window to remediate before any public disclosure.

## Scope

In scope:

- The Polyris SDK (`polyris/`) and its generated Step Functions / CloudFormation output.
- The Console API Lambda (`sam/lambdas/console_api/`) and supporting Lambdas.
- The Console UI (`ui/`).
- Deployment tooling and example infrastructure in this repository.

Out of scope:

- Vulnerabilities in third-party dependencies that no deployed platform runs
  (report those upstream).
- Issues that require physical access to a user's machine or a compromised AWS
  account.
- Misconfigurations in a user's own AWS environment that are not caused by
  Polyris's defaults.

## What `npm audit` finds in `ui/`

The console ships as a static export (`output: 'export'` in `ui/next.config.mjs`): plain HTML, CSS
and JavaScript, served from S3 through CloudFront. A deployed platform runs no Next.js server, no
image optimizer and no build or test tool, so an advisory about one of them does not reach it.
`npm audit` in a checkout lists such advisories too. They concern whoever builds or develops the
console.

A vulnerability in code that does reach the browser or a Lambda function comes first, a dependency's
included: please report it as above.
