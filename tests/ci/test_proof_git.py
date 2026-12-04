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


@pytest.mark.parametrize("failure", [None, "missing", "submodule", "wrong_blob", "trailing"])
def test_named_source_reader_keeps_exact_git_paths_and_reads_one_batch(
    monkeypatch, tmp_path, failure
):
    """Match literal paths, preserve raw bytes, and reject incomplete or unexpected Git data."""
    revision = "a" * 40
    first = "src/cost model.py"
    second = "src/line\nrevision.js"
    blobs = [(first, b"1" * 40, b"\xef\xbb\xbfdef model():\n    pass\n"), (second, b"2" * 40, b"")]
    calls = []

    def read(command, **options):
        """Show baseline tree and blob protocol bytes with no working-tree or network source."""
        calls.append(command)
        assert options["cwd"] == tmp_path
        assert options["timeout"] == 60 and options["check"]
        if command[1] == "ls-tree":
            listing = [b"100644 blob " + b"3" * 40 + b"\tignored-\xff.py\0"]
            for name, digest, _ in blobs:
                if failure == "missing" and name == second:
                    continue
                metadata = (
                    b"160000 commit "
                    if failure == "submodule" and name == second
                    else b"100644 blob "
                )
                listing.append(metadata + digest + b"\t" + name.encode() + b"\0")
            output = b"".join(listing)
        else:
            assert options["input"] == b"1" * 40 + b"\n" + b"2" * 40 + b"\n"
            output = b""
            for name, digest, content in blobs:
                if failure == "wrong_blob" and name == second:
                    digest = b"3" * 40
                output += digest + f" blob {len(content)}\n".encode() + content + b"\n"
            if failure == "trailing":
                output += b"extra"
        return subprocess.CompletedProcess(command, 0, stdout=output)

    monkeypatch.setattr(proof_git.subprocess, "run", read)
    if failure:
        with pytest.raises(ValueError):
            proof_git.immutable_named_sources(revision, tmp_path, [second, first, second])
    else:
        assert proof_git.immutable_named_sources(revision, tmp_path, [second, first, second]) == {
            name: content for name, _, content in blobs
        }
    expected = [["git", "ls-tree", "-rz", revision, "--"]]
    if failure not in {"missing", "submodule"}:
        expected.append(["git", "cat-file", "--batch"])
    assert calls == expected
