"""Errores de dominio del agente. Herencia paralela desde ``AgentError``."""

from __future__ import annotations


class AgentError(Exception):
    """Error de dominio del agente."""


class PolicyDeniedError(AgentError):
    """El PDP rechazó la mutación."""


class ApprovalError(AgentError):
    """La tarjeta no se puede consumir."""


class InvalidStateTransitionError(AgentError):
    """El salto de estado no está en la tabla."""


class BudgetExceededError(AgentError):
    """El presupuesto del turno se agotó. Fail-closed."""


class UncertainMutationError(AgentError):
    """El efecto en disco no se pudo afirmar."""


class SelfWaitError(AgentError):
    """El turno autónomo espera una aprobación que él mismo tendría que producir."""


class SkillLoadError(AgentError):
    """La skill no cumple el contrato o el recurso se sale de su carpeta."""
