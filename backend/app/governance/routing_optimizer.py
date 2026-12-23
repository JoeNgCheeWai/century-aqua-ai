"""
Backward compatibility shim.
This module has been renamed to immune_threshold_tuner.py to accurately reflect
that it uses Welford statistics for immune thresholds, not Gaussian processes.

New code imports app.governance.immune_threshold_tuner. This file only re-exports its public names, so ``from app.governance.routing_optimizer import get_optimizer``
still works and returns the SAME process-wide optimizer. Names that start with an underscore are not re-exported by ``import *``; the one a caller might need
(_TierStats) is imported below. The module-level singleton (_optimizer) is deliberately NOT copied: a copy would go stale. Use get_optimizer() / reset_optimizer().
"""
from app.governance.immune_threshold_tuner import *  # noqa: F401, F403
from app.governance.immune_threshold_tuner import _TierStats  # noqa: F401
