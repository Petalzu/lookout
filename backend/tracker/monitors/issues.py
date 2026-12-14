"""Public issue names shared by projections, filters and presentation."""
from enum import StrEnum


class Issue(StrEnum):
    OUTDATED = 'Outdated'
    UNTRACKED = 'Untracked'
    CHECK_FAILED = 'CheckFailed'
    LICENSE_DIFF = 'LicenseDiff'
    DEP_MISMATCH = 'DepMismatch'
    ADVISORY = 'Advisory'
    OSV_MATCH = 'OSVMatch'
    YANKED = 'Yanked'
    TESTS_DISABLED = 'TestsDisabled'


VERSION_ISSUES = {'updates': Issue.OUTDATED, 'untracked': Issue.UNTRACKED}

_STORED_LABELS = {
    ('license', 'License'): Issue.LICENSE_DIFF,
    ('security', 'Security'): Issue.ADVISORY,
    ('requires', 'Requires'): 'Dependencies',
    ('requires', 'RuntimeDeps'): 'Dependencies',
    ('yanked', 'Release files'): Issue.YANKED,
}


def observation_label(monitor, label):
    # Stored observations outlive display terminology. Normalize only the known
    # producer's old category; never rewrite evidence or another adapter's label.
    return _STORED_LABELS.get((monitor, label), label)
