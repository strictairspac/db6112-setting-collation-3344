"""Compatibility name for dual-side trial verification."""

from .dual import *  # noqa: F401,F403
from .dual import (  # noqa: F401
    DualVerification,
    DualVerificationService,
    SharedOrder,
    verify_both_sides,
    verify_dual,
)
