"""
On-Par Enterprise ERP - Modular API Routers Package
Not: Alt modül isimlerinin (örn. `from api import ai_router`) gölgelenmemesi için
router nesneleri doğrudan ilgili alt modülden (`from api.<name>_router import <name>_router`) import edilir.
"""

from .pricing_router import pricing_router
from .toros_router import toros_router

__all__ = [
    "pricing_router",
    "toros_router",
]
