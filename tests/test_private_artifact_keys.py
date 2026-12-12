"""Run-scoped KMS handoff with no real credentials or provider calls."""

import base64
import json
import subprocess
import sys
from pathlib import Path

import pytest
from legalforecast.private_artifacts import keys, transfer

_REPOSITORY = "owner/benchmark"
_PREFIX = f"reports/github-artifacts/multi-ablation/{_REPOSITORY}/artifacts/"
_KEY = b"FAKE_RUN_KEY_DO_NOT_PUBLISH_0000"
_WRAPPED = base64.b64encode(b"a wrapped test key").decode()
_BUNDLE = keys.public_bundle(_WRAPPED, _KEY)
_CONTEXT = keys.RunScope(_REPOSITORY, 678, 2)


def _mock_storage(monkeypatch: pytest.MonkeyPatch, fault: str = "") -> list[list[str]]:
    log: list[list[str]] = []

    def aws(*args: str) -> dict[str, object]:
        log.append(list(args))
        service, action = args[:2]
        if service == "s3api":
            if action == "list-objects-v2":
                assert args[args.index("--prefix") + 1] == _PREFIX
                path = "something-else" if fault == "wrong-key" else _PREFIX + "123.zip"
                return {"Contents": [{"Key": path}]}
            assert action == "head-object"
            assert args[args.index("--key") + 1] == _PREFIX + "123.zip"
            if fault == "no-kms":
                return {"ServerSideEncryption": "AES256"}
            return {"ServerSideEncryption": "aws:kms", "SSEKMSKeyId": "test-key"}
        assert service == "kms"
        context = json.loads(args[args.index("--encryption-context") + 1])
        assert context == {
            "purpose": "legalforecast-private-artifact",
            "repository": _REPOSITORY,
            "run_id": "678",
            "run_attempt": "2",
        }
        if action == "generate-data-key":
            assert args[args.index("--key-id") + 1] == "test-key"
            return {
                "Plaintext": base64.b64encode(_KEY).decode(),
                "CiphertextBlob": _WRAPPED,
            }
        assert action == "decrypt"
        assert args[args.index("--ciphertext-blob") + 1] == _WRAPPED
        if fault == "denied":
            raise subprocess.CalledProcessError(1, ["aws"], stderr=b"PRIVATE_CONTENT")
        raw = b"X" * 32 if fault == "different" else _KEY
        return {"Plaintext": base64.b64encode(raw).decode()}

    monkeypatch.setattr(keys, "_aws", aws)
    return log


def test_issuer_exposes_only_verified_public_recipient_and_wrapped_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    log = _mock_storage(monkeypatch)
    output = tmp_path / "output"
    keys.issue(_CONTEXT, "bucket", output)
    assert output.read_text() == f"wrapped={_BUNDLE}\n"
    assert keys.unwrap(_CONTEXT, _BUNDLE) == _KEY
    assert [args[1] for args in log] == [
        "list-objects-v2",
        "head-object",
        "generate-data-key",
        "decrypt",
        "decrypt",
    ]
    assert "FAKE_RUN_KEY" not in output.read_text()
    assert base64.b64encode(_KEY).decode() not in output.read_text()
    assert "FAKE_RUN_KEY" not in str(log)
    assert base64.b64encode(_KEY).decode() not in str(log)
    assert capsys.readouterr() == ("", "")
    assert list(tmp_path.iterdir()) == [output]


@pytest.mark.parametrize("fault", ["denied", "wrong-key", "no-kms", "different"])
def test_key_issuer_has_no_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    _mock_storage(monkeypatch, fault)
    output = tmp_path / "output"
    with pytest.raises((ValueError, subprocess.CalledProcessError)):
        keys.issue(_CONTEXT, "bucket", output)
    assert not output.exists()


def test_aws_errors_disclose_no_returned_key_or_diagnostic(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def denied(*args: object, **kwargs: object) -> None:
        assert kwargs.get("capture_output")
        raise subprocess.CalledProcessError(
            1, ["aws"], output=b"PRIVATE_KEY", stderr=b"PRIVATE_ERROR"
        )

    monkeypatch.setattr(subprocess, "run", denied)
    with pytest.raises(ValueError, match="decrypt") as error:
        keys.unwrap(_CONTEXT, _BUNDLE)
    assert "PRIVATE" not in str(error.value)
    assert capsys.readouterr() == ("", "")


def test_key_issuer_has_no_storage_writes_or_provider_secrets(
    pytestconfig: pytest.Config,
) -> None:
    workflow = (
        pytestconfig.rootpath / ".github/workflows/private-transfer-key.yaml"
    ).read_text()
    assert "github.ref == 'refs/heads/main'" in workflow
    assert "workflow_call:" in workflow and "workflow_dispatch:" in workflow
    assert "secrets." not in workflow and "upload-artifact" not in workflow
    assert "legalforecast.private_artifacts.transfer verify" in workflow
    assert "inline-session-policy:" in workflow
    assert "LFB_GITHUB_FAN_IN_ROLE_ARN" in workflow
    assert "LFB_GITHUB_PACKET_READ_ROLE_ARN" in workflow
    assert "LFB_GITHUB_PREPARE_INPUTS_ROLE_ARN" in workflow
    assert "kms:GenerateDataKey" in workflow.split("  verify:", 1)[0]
    assert "kms:GenerateDataKey" not in workflow.split("  verify:", 1)[1]
    for forbidden in ("s3:PutObject", "secrets: inherit", "contents: write"):
        assert forbidden not in workflow
    assert workflow.count("kms:EncryptionContext:purpose") == 2
    assert workflow.count("kms:EncryptionContext:repository") == 2
    assert workflow.count("kms:EncryptionContext:run_id") == 2
    assert workflow.count("kms:EncryptionContext:run_attempt") == 2
    for job in workflow.split("  verify:", 1):
        assert job.index("uv sync --locked") < job.index("configure-aws-credentials")
        assert "uv run --no-sync" in job


def test_current_scope_requires_workflow_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    with pytest.raises(ValueError, match="protected workflow"):
        keys.RunScope.current()


def test_another_public_recipient_cannot_be_substituted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _mock_storage(monkeypatch)
    with pytest.raises(ValueError, match="recipient mismatch"):
        keys.unwrap(_CONTEXT, keys.public_bundle(_WRAPPED, b"z" * 32))


@pytest.mark.parametrize(
    "invalid", ["", "no-public-part", "AA==.AA==", ".AA==", "AA==." + "!" * 44]
)
def test_invalid_recipient_refuses_offline_sealing(invalid: str) -> None:
    with pytest.raises(ValueError):
        keys.recipient(invalid)


def test_manual_verification_exercises_a_single_encrypted_checkpoint(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    log = _mock_storage(monkeypatch)
    for name, value in {
        "GITHUB_ACTIONS": "true",
        "GITHUB_REPOSITORY": _REPOSITORY,
        "GITHUB_RUN_ID": "678",
        "GITHUB_RUN_ATTEMPT": "3",
        "LFB_KEY_ATTEMPT": "2",
        "LFB_WRAPPED_KEY": _BUNDLE,
        "GITHUB_OUTPUT": str(tmp_path / "unused"),
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(sys, "argv", ["transfer", "verify"])
    transfer.main()
    assert [call[:2] for call in log] == [["kms", "decrypt"]]
    assert not list(tmp_path.iterdir())
    assert capsys.readouterr() == ("", "")

    def omit_checkpoint(*args: object) -> None:
        pass

    monkeypatch.setattr(transfer, "restore_cells", omit_checkpoint)
    with pytest.raises(SystemExit, match="Private artifact transfer failed"):
        transfer.main()
