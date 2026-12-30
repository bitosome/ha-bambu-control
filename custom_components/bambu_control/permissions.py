"""Who may read and who may control a printer: what counts are the rights on its `control` entity."""

from __future__ import annotations

from homeassistant.auth.models import User
from homeassistant.auth.permissions.const import POLICY_CONTROL
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import Unauthorized


def allowed(user: User, entity_id: str | None, policy: str) -> bool:
    """Return whether a user has a right (POLICY_READ or POLICY_CONTROL) on the entity."""
    if not user.is_active:
        return False
    return user.is_admin or (entity_id is not None and user.permissions.check_entity(entity_id, policy))


async def async_require_control(hass: HomeAssistant, context: Context, entity_id: str | None) -> None:
    """Refuse a user who may not control the printer. Automations have no user and pass."""
    if context.user_id is None:
        return
    user = await hass.auth.async_get_user(context.user_id)
    if user is None or not allowed(user, entity_id, POLICY_CONTROL):
        raise Unauthorized(context=context, entity_id=entity_id, permission=POLICY_CONTROL)
