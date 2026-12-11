"""The console's new-password form asks for what the user pool requires, no more and no less (Principle #28).

The form asked for a special character, which the pool does not require.
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
#: The pool's rule, and the test of a password that the form runs for it.
RULES = {"RequireLowercase": "/[a-z]/", "RequireUppercase": "/[A-Z]/", "RequireNumbers": "/[0-9]/",
         "RequireSymbols": "/[^a-zA-Z0-9]/"}


def test_the_new_password_form_asks_for_what_the_user_pool_requires():
    template = (ROOT / "sam" / "template.yaml").read_text()
    policy = dict(re.findall(r"^\s+(MinimumLength|Require\w+): (\w+)$", template, re.M))
    form = (ROOT / "ui" / "src" / "components" / "LoginPage.tsx").read_text()
    assert f"pwd.length < {policy['MinimumLength']}" in form
    assert {rule: test in form for rule, test in RULES.items()} == \
        {rule: policy[rule] == "true" for rule in RULES}
