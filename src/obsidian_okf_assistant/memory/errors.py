"""Errores de dominio de la memoria. Herencia paralela desde ``MemoryError``."""

from __future__ import annotations


class MemoryError(Exception):
    """Error de dominio de la memoria."""


class MemoryPersistenceError(MemoryError):
    """SQLite no pudo confirmar la escritura. La transacción se deshace."""


class RedactionError(MemoryError):
    """El pedido de redacción no es válido."""


class LedgerIntegrityError(MemoryError):
    """La cadena del ledger no verifica. No se agrega otro evento."""
