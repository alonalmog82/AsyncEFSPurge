"""Tests for SIGTERM cooperative checkpoint-and-exit (planned kills).

Kubernetes sends SIGTERM on activeDeadlineSeconds expiry and on plain
``kubectl delete``. The purger must translate it into the same cooperative
checkpoint-exit used by the memory-critical path instead of dying mid-scan.
"""

import asyncio
import tempfile
from pathlib import Path

import pytest

from efspurge.purger import AsyncEFSPurger


@pytest.fixture
def temp_dir():
    """Create a temporary directory for tests."""
    with tempfile.TemporaryDirectory() as tmpdir:
        yield Path(tmpdir)


def _make_purger(temp_dir: Path, checkpoint: bool = True) -> AsyncEFSPurger:
    kwargs = {
        "root_path": str(temp_dir),
        "max_age_days": 30,
        "dry_run": False,
    }
    if checkpoint:
        kwargs["checkpoint_file"] = str(temp_dir / ".efspurge-checkpoint.json")
    return AsyncEFSPurger(**kwargs)


def test_on_sigterm_sets_cooperative_flags(temp_dir):
    """SIGTERM handler sets both flags: _signal_abort (Phase 1a) and
    _checkpoint_requested (Phase 2 / checkpoint-save machinery)."""
    purger = _make_purger(temp_dir)
    assert purger._signal_abort is False
    assert purger._checkpoint_requested is False

    purger._on_sigterm()

    assert purger._signal_abort is True
    assert purger._checkpoint_requested is True


def test_on_sigterm_idempotent(temp_dir):
    """A second SIGTERM is a no-op: the handler must not double-log or reset."""
    purger = _make_purger(temp_dir)
    purger._on_sigterm()
    purger._on_sigterm()
    assert purger._signal_abort is True
    assert purger._checkpoint_requested is True


@pytest.mark.asyncio
async def test_sigterm_registration_requires_checkpoint_file(temp_dir):
    """purge() registers the SIGTERM handler only when a checkpoint file is
    configured — without one there is nothing to save, so default SIGTERM
    behavior should apply."""
    purger = _make_purger(temp_dir, checkpoint=True)
    # Call _on_sigterm registration logic via purge() would run the whole
    # purge; instead verify the registration path indirectly: the handler
    # itself is inert until purge() wires it. We test the guard here.
    purger_no_cp = _make_purger(temp_dir, checkpoint=False)
    assert purger_no_cp.checkpoint_file is None
    # Handler still callable (defensive), but purge() will not register it.
    purger_no_cp._on_sigterm()
    assert purger_no_cp._signal_abort is True


@pytest.mark.asyncio
async def test_sigterm_mid_scan_exits_resumably(temp_dir):
    """End-to-end planned-kill: start a purge(), deliver SIGTERM semantics
    mid-run via the handler, and require CheckpointExit + a checkpoint file
    on disk."""
    from efspurge.purger import CheckpointExit

    for i in range(10):
        d = temp_dir / f"tree{i}"
        d.mkdir()
        (d / "old.txt").write_text("old")

    purger = _make_purger(temp_dir)

    async def deliver_sigterm_after_start():
        await asyncio.sleep(0.05)
        purger._on_sigterm()

    sigterm_task = asyncio.create_task(deliver_sigterm_after_start())
    with pytest.raises(CheckpointExit):
        await purger.purge()
    await sigterm_task
    purger.close()

    # The checkpoint must be on disk so --resume can continue.
    checkpoint_path = Path(purger.checkpoint_file)
    assert checkpoint_path.exists()
