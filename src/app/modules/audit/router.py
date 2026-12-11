"""HTTP routes of the audit module; none yet.

The search API and the chain status follow with roadmap M2.3.
"""

from fastapi import APIRouter

router = APIRouter(prefix="/audit", tags=["audit"])
