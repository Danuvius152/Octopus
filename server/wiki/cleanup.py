"""Internal scheduler sweep; no model turns or knowledge-content maintenance."""

import logging

from .history import WikiHistory
from .registry import registry

logger = logging.getLogger(__name__)


async def sweep():
    results = []
    for user_id in await registry.run_sync(registry.configured_users):
        try:

            def clean(user_id=user_id):
                return WikiHistory(registry.store(user_id)).cleanup()

            result = await registry.run_sync(clean)
            results.append(result)
            logger.info("Wiki retention account=%s result=%s", user_id, result)
        except Exception:
            logger.exception("Wiki retention failed for account=%s", user_id)
    return results
