"""Errores de dominio del vault. Cada uno hereda de ``VaultError``."""

from __future__ import annotations


class VaultError(Exception):
    """Error de dominio del vault."""


class VaultPathError(VaultError):
    """El path no cumple el contrato del vault."""


class VaultValidationError(VaultError):
    """La nota no se puede aceptar."""


class VaultWriteError(VaultError):
    """La escritura o el borrado no se pudo publicar."""


class VaultConflictError(VaultError):
    """La precondición ``expected_sha256`` no cierra. El disco no se modifica."""
