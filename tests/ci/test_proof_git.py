"""Bound fixed Git capabilities and preserve their existing caller error contracts."""

import subprocess

import pytest

from script.ci import proof_git


@pytest.mark.parametrize("blob", ["--help", "HEAD", "a" * 39, "A" * 40, None])
def test_immutable_blob_rejects_non_sha_without_starting_git(monkeypatch, blob):
    """A workflow comparison cannot turn an unvalidated blob reference into a Git argument."""
    calls = []
    monkeypatch.setattr(
        proof_git.subprocess, "check_output", lambda *args, **kwargs: calls.append(args)
    )
    with pytest.raises(proof_git.VerificationError, match="immutable 40-character commit SHA"):
        proof_git.immutable_blob(blob)
    assert calls == []


def test_immutable_blob_uses_a_fixed_bounded_read(monkeypatch, tmp_path):
    """Blob reads return raw bytes through cat-file with no checkout, diff driver or execution."""

    def read(command, **options):
        """Assert the complete process contract before returning independent workflow bytes."""
        assert command == ["git", "cat-file", "blob", "a" * 40]
        assert options == {"cwd": tmp_path, "stderr": subprocess.DEVNULL, "timeout": 60}
        return b"workflow bytes\n"

    monkeypatch.setattr(proof_git.subprocess, "check_output", read)
    assert proof_git.immutable_blob("a" * 40, tmp_path) == b"workflow bytes\n"


def test_history_fetch_timeout_becomes_credential_free_verification_failure(monkeypatch):
    """A stalled remote fetch gets a longer bounded deadline and fails signature verification cleanly."""

    def timeout(command, **options):
        """Assert the independent network deadline before modelling expiry."""
        assert options["timeout"] == 120
        raise subprocess.TimeoutExpired(command, 120)

    monkeypatch.setattr(proof_git.subprocess, "run", timeout)
    with pytest.raises(proof_git.VerificationError, match="Cannot fetch PR history") as error:
        proof_git.fetch_pr_history("owner/repo", 1, "private-fixture-token")
    assert "private-fixture-token" not in str(error.value)


@pytest.mark.parametrize("stage", ["rev-parse", "rev-list"])
def test_commit_enumeration_timeout_remains_a_verification_failure(monkeypatch, stage):
    """Either bounded history read timing out must retain the signature caller's existing failure type."""

    def read(command, **options):
        """Only a successful shallow check may precede the selected failing history read."""
        assert options["timeout"] == 60
        if command[1] == stage:
            raise subprocess.TimeoutExpired(command, 60)
        return "false\n"

    monkeypatch.setattr(proof_git.subprocess, "check_output", read)
    with pytest.raises(proof_git.VerificationError, match="Cannot enumerate PR history"):
        proof_git.introduced_commits("1" * 40, "2" * 40)


@pytest.mark.parametrize("operation", ["checkout", "merge"])
def test_standalone_metadata_operations_keep_process_failure_contract(
    monkeypatch, tmp_path, operation
):
    """Standalone completion and label callers retain bounded process errors."""

    def timeout(command, **options):
        """The local deadline expires before any result can authorize completion or labels."""
        assert options["timeout"] == 60
        raise subprocess.TimeoutExpired(command, 60)

    monkeypatch.setattr(proof_git.subprocess, "check_output", timeout)
    with pytest.raises(subprocess.TimeoutExpired):
        if operation == "checkout":
            proof_git.checkout_tree()
        else:
            proof_git.merged_tree("1" * 40, "2" * 40, tmp_path)


def test_clean_checkout_check_bounds_every_local_process(monkeypatch):
    """A successful checkout proof bounds both reads and the clean-tree diff without changing identity."""
    calls = []

    def read(command, **options):
        """Return independent checkout identities while recording each metadata deadline."""
        assert options["timeout"] == 60
        calls.append(command)
        return "1" * 40 if command[-1] == "HEAD" else "2" * 40

    def clean(command, **options):
        """Require the dirty-check process to have the same bounded local deadline."""
        assert options["timeout"] == 60
        assert options["check"] is True
        calls.append(command)

    monkeypatch.setattr(proof_git.subprocess, "check_output", read)
    monkeypatch.setattr(proof_git.subprocess, "run", clean)
    assert proof_git.checkout_tree("1" * 40) == "2" * 40
    assert calls == [
        ["git", "rev-parse", "HEAD"],
        ["git", "diff", "--exit-code", "HEAD", "--"],
        ["git", "rev-parse", "HEAD^{tree}"],
    ]


@pytest.mark.parametrize("revision", ["--help", "HEAD", "a" * 39, "A" * 40, None])
def test_immutable_source_reader_rejects_non_sha_before_starting_git(
    monkeypatch, tmp_path, revision
):
    """Every metadata caller must supply an immutable identity rather than a ref or Git option."""

    def unexpected(*arguments, **options):
        """Fail if an invalid revision reaches any process boundary."""
        pytest.fail("Invalid revision reached Git")

    monkeypatch.setattr(proof_git.subprocess, "run", unexpected)
    with pytest.raises(proof_git.VerificationError, match="immutable 40-character commit SHA"):
        proof_git.immutable_test_sources(revision, tmp_path)


@pytest.mark.parametrize(
    ("failure", "message"),
    [
        (None, None),
        ("missing", "Missing immutable source path"),
        ("submodule", "Expected an immutable source blob"),
        ("wrong_blob", "Unexpected source blob"),
        ("trailing", "Unexpected trailing source data"),
    ],
    ids=["success", "missing", "submodule", "wrong_blob", "trailing"],
)
def test_named_source_reader_keeps_exact_git_paths_and_reads_one_batch(
    monkeypatch, tmp_path, failure, message
):
    """Match literal paths, preserve raw bytes, and reject incomplete or unexpected Git data."""
    revision = "a" * 40
    first = "src/cost model.py"
    second = "src/line\nrevision.js"
    first_blob, second_blob = b"1" * 40, b"2" * 40
    first_source = b"\xef\xbb\xbfdef model():\n    pass\n"
    listing = b"100644 blob %s\tignored-\xff.py\0" % (b"3" * 40)
    listing += b"100644 blob %s\t%s\0" % (first_blob, first.encode())
    if failure != "missing":
        mode = b"160000 commit" if failure == "submodule" else b"100644 blob"
        listing += b"%s %s\t%s\0" % (mode, second_blob, second.encode())
    returned_blob = b"3" * 40 if failure == "wrong_blob" else second_blob
    contents = b"%s blob %d\n%s\n%s blob 0\n\n" % (
        first_blob,
        len(first_source),
        first_source,
        returned_blob,
    )
    if failure == "trailing":
        contents += b"extra"

    list_command = ["git", "ls-tree", "-rz", revision, "--"]
    batch_command = ["git", "cat-file", "--batch"]
    responses = {tuple(list_command): listing, tuple(batch_command): contents}
    calls = []

    def read(command, **options):
        """Check exact Git commands and supply immutable protocol bytes."""
        calls.append(command)
        assert options["cwd"] == tmp_path
        assert options["timeout"] == 60 and options["check"]
        if command == batch_command:
            assert options["input"] == first_blob + b"\n" + second_blob + b"\n"
        return subprocess.CompletedProcess(command, 0, stdout=responses[tuple(command)])

    monkeypatch.setattr(proof_git.subprocess, "run", read)
    if message:
        with pytest.raises(ValueError, match=message):
            proof_git.immutable_named_sources(revision, tmp_path, [second, first, second])
    else:
        assert proof_git.immutable_named_sources(revision, tmp_path, [second, first, second]) == {
            first: first_source,
            second: b"",
        }
    expected = [list_command]
    if failure not in {"missing", "submodule"}:
        expected.append(batch_command)
    assert calls == expected
