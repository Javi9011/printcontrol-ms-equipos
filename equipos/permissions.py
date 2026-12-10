
from rest_framework.permissions import BasePermission


class IsAdministrador(BasePermission):
    """
    Permite el acceso únicamente a usuarios
    autenticados con rol ADMINISTRADOR.
    """

    message = 'No tienes permisos para realizar esta eliminación.'

    def has_permission(self, request, view):
        return bool(
            request.user
            and request.user.is_authenticated
            and request.auth
            and request.auth.get('rol') == 'ADMINISTRADOR'
        )
