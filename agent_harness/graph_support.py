"""Filesystem helpers shared by maintenance and Graphify."""
import os
import shutil
from pathlib import Path

#: Schema of a published stage binding (Task 7b; 6b OCR review carry-over:
#: hoisted here — the one source both maintenance and the Graphify plugin
#: import — so the on-disk format constant can never drift between the
#: queue that writes bindings and the plugin that reads them).
STAGE_BINDING_SCHEMA = "agent-manager-stage-binding/1"

#: Durable stage exports inside the graph staging area (Task 7a): each
#: accepted stage's immutable snapshot export lives under
#: ``<runtime>/graphs/.staging/exports/<task id>/``.
EXPORTS_DIR_NAME = "exports"


def remove_frozen_tree(path) -> None:
    """Remove one frozen (0o555/0o444) stage export (Task 7b): make the tree
    writable again bottom-up — a per-entry callback alone can never fix a
    read-only PARENT directory — then remove it with
    ``shutil.rmtree(..., onexc=...)`` (never the deprecated ``onerror``).

    The one shared unfreeze-and-remove helper (7b review carry-over): graph
    pruning, the maintenance queue's export release and the prune tests all
    call this instead of carrying private copies."""
    path = Path(path)
    for directory, directories, files in os.walk(path, topdown=False,
                                                 followlinks=False):
        for name in files:
            try:
                os.chmod(os.path.join(directory, name), 0o600)
            except OSError:
                pass
        for name in directories:
            try:
                os.chmod(os.path.join(directory, name), 0o700)
            except OSError:
                pass
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass

    def _force(function, target, _error):
        try:
            os.chmod(target, 0o700)
            function(target)
        except OSError:
            pass
    shutil.rmtree(path, onexc=_force)



