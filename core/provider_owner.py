"""Seller-only supplier credential changes, with fresh permission checks."""
from core.permissions import AccessDenied


def supplier_owner_guard(ctx, reauthorize):
    """Return a guard safe to invoke under the repository write lock.

    The service supplies read-only PermissionService.authorize(audit=False).
    A delegated PLUGINS grant permits reads, not credential replacement.
    """
    def check():
        if ctx.team_role is not None or ctx.scope.user_id != ctx.user_id:
            raise AccessDenied("owner_required", "Управлять ключом поставщика может только владелец магазина.")
        current = reauthorize()
        if (current.team_role is not None or current.user_id != ctx.user_id
                or current.telegram_id != ctx.telegram_id or current.scope.user_id != ctx.user_id
                or current.scope.connection_id != ctx.scope.connection_id):
            raise AccessDenied("owner_required", "Владелец или выбранный магазин изменились.")
    check()
    return check
