"""Synthetic confidentiality and evidence fidelity checks."""

import json

import pytest
import test_workflow as wf

from strategist import output
from strategist.graph import planning
from strategist.redaction import sanitize

setup = wf.setup
PREFLIGHT = "Whitespace tokenization found two words before file creation."


@pytest.mark.parametrize(
    "text",
    [
        PREFLIGHT,
        "Use Basic Authentication with HTTPS. Authorization is required.",
        "Basic parsing and password reset instructions for token counting.",
        "Token counting uses context tokens and programming language tokens.",
        "Input tokens: 10, output tokens: 3. Token count: 13.",
        "Document Basic authentication, authorization headers and bearer tokens.",
        "The tokenizer handles cookie parsing, password hashing and credential storage.",
        "Review secret management, private key formats and API key rotation.",
        "Tokenize source with model tokenizer-v2. Basic checks passed.",
        "Access token expiry and refresh token rotation are documented.",
    ],
)
def test_technical_prose(text):
    assert sanitize(text) == text


@pytest.mark.parametrize(
    "key",
    [
        "access_token",
        "RefreshToken",
        "service-API-key",
        "clientSecret",
        "DB_PASSWORD",
        "PrivateKey",
        "proxyAuthorization",
        "sessionCookie",
        "credentials",
        "auth",
        "apiKey",
        "oauthToken",
        "X-Access-Key",
        "passwd",
        "tokens",
        "API_TOKEN_VALUE",
        "token",
    ],
)
def test_sensitive_fields_options_and_nested_values(key):
    item = {
        "nested": [
            {key: {"data": "fixture-private"}},
            {"id": key, "value": "fixture-private"},
        ]
    }
    assert "fixture-private" not in json.dumps(sanitize(item))
    assert "fixture-private" in json.dumps(item)


@pytest.mark.parametrize(
    "line",
    [
        "Authorization: Bearer fixture-private",
        "Proxy-Authorization: Basic fixture-private",
        "Cookie: session=fixture-private; Path=/",
        "clientSecret = 'fixture-private other'",
        "export DB_PASSWORD=fixture-private",
        '{"refreshToken":"fixture-private"}',
        "X-API-Key: fixture-private",
        "The access token is fixture-private",
        "https://name:fixture-private@example.invalid/path",
        "https://fixture-private@example.invalid/path",
        "https://example.invalid/path?access_token=fixture-private&next=1",
        "Bearer fixture-private",
        "Bearer token-fixture-private",
        "Basic fixture-private",
        "--password fixture-private",
        "--token fixture-private",
        "access_token fixture-private",
        "Basic Zml4dHVyZQ==",
        "ghp_fixture-private",
        "sk-fixture-private",
        "eyJfixture-private",
        "-----BEGIN PRIVATE KEY-----\nfixture-private\n-----END PRIVATE KEY-----",
        "password:\nfixture-private",
    ],
)
def test_secrets_and_multiline_boundaries(line):
    cleaned = sanitize(PREFLIGHT + "\n" + line + "\nToken counting passed.")
    assert (
        "Zml4dHVyZQ==" not in cleaned
        and "fixture-private" not in cleaned
        and "[redacted]" in cleaned
    )
    assert PREFLIGHT in cleaned and "Token counting passed." in cleaned


def test_metadata_and_mixed_line():
    fields = {
        "context_tokens": 4000,
        "inputTokens": 12,
        "output_tokens": 5,
        "token_count": 17,
        "tokenizer": "example",
        "model": "tokenizer-v2",
        "execution_id": "sample",
    }
    assert sanitize(fields) == fields
    text = sanitize("Tokenization succeeded. api_key=fixture-private")
    assert "Tokenization succeeded." in text and "fixture-private" not in text


def test_historical_review_and_correction_surfaces(setup):
    runner, fake, _ = setup
    evidence = PREFLIGHT + "\nAuthorization: Bearer fixture-private"
    fake.output.side_effect = [
        wf.evidence("Task is complete", passed=False, detail=evidence),
        wf.evidence("Task is complete", detail=evidence),
        {"passed": True, "summary": "Review complete", "findings": []},
    ]
    state = runner.start(
        wf.direct(spec=wf.TaskSpec(category="coding", independent_review=True)),
        dry_run=False,
    )
    assert state.status == "completed"
    state.plan.rationale = "Tokenize the two input words."
    state.recovery_output = {"private": "fixture-private"}
    original = state.model_dump_json()
    for text in [
        fake.started[1].message,
        fake.started[2].message,
        planning.job_prompt(state, planning.reviewer_job(state), None),
        output.summary(state, verbose=True),
        output.machine(state),
        output.report(state, "json"),
        output.report(state, "markdown"),
    ]:
        assert (
            PREFLIGHT in text and "fixture-private" not in text and "[redacted]" in text
        )
    data = json.loads(output.machine(state))
    assert data["plan"]["rationale"] == state.plan.rationale
    assert data["criterion_origins"][0]["origins"][0]["evidence"].startswith(PREFLIGHT)
    assert state.model_dump_json() == original


def test_planner_advice_and_dependency_evidence(setup):
    runner, fake, _ = setup
    plan = wf.make_plan()
    result = wf.evidence(
        "Section 1 works", detail=PREFLIGHT + "\\npassword=fixture-private"
    )
    fake.output.side_effect = [
        plan.model_dump(),
        result,
        wf.evidence("Section 2 works"),
    ]
    state = runner.start(wf.delegated(), dry_run=False)
    assert state.status == "completed"
    state.advice = plan.model_copy(
        update={"rationale": PREFLIGHT + "\\nclientSecret=fixture-private"}
    )
    state.answer = "Proceed"
    prompt = planning.job_prompt(
        state, planning.planner_job(state), runner.services.registry()
    )
    for message in (fake.started[2].message, prompt):
        assert (
            PREFLIGHT in message
            and "fixture-private" not in message
            and "[redacted]" in message
        )


def test_credential_shape_is_not_exempt_in_identifier_values():
    assert sanitize({"id": "ghp_fixture-private"})["id"] == "[redacted]"
