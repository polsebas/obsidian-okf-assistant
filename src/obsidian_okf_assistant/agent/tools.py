"""Catálogo de tools del agente. Todas pasan por ``ToolGateway``."""

from __future__ import annotations

from collections.abc import Callable

from obsidian_okf_assistant.agent.policy import ToolGateway


def build_agent_tools(gateway: ToolGateway) -> list[Callable[..., str]]:
    """Tools que el agente puede invocar. Sin aprobar, rechazar ni borrar directo."""

    def read_note(source_path: str) -> str:
        """Lee una nota del vault."""
        return gateway.invoke("read_note", {"source_path": source_path})

    def search_memory(text: str) -> str:
        """Busca en la memoria del vault y de la sesión."""
        return gateway.invoke("search_memory", {"text": text})

    def expand_evidence(fact_id: str) -> str:
        """Expande la evidencia de un hecho."""
        return gateway.invoke("expand_evidence", {"fact_id": fact_id})

    def audit_unlinked() -> str:
        """Lista notas sin enlaces de entrada."""
        return gateway.invoke("audit_unlinked", {})

    def load_skill(name: str) -> str:
        """Carga el cuerpo de una skill."""
        return gateway.invoke("load_skill", {"name": name})

    def load_skill_resource(name: str, relative_path: str) -> str:
        """Lee un recurso citado por una skill."""
        return gateway.invoke(
            "load_skill_resource",
            {"name": name, "relative_path": relative_path},
        )

    def record_semantic_fact(fact_id: str, text: str) -> str:
        """Anota un hecho semántico de la sesión."""
        return gateway.invoke("record_semantic_fact", {"fact_id": fact_id, "text": text})

    def create_inbox_note(source_path: str, content: str) -> str:
        """Crea una nota nueva estrictamente bajo Inbox/."""
        return gateway.invoke(
            "create_inbox_note",
            {"source_path": source_path, "content": content},
        )

    def propose_write(
        task_id: str,
        source_path: str,
        content: str,
        summary: str,
        expected_sha256: str | None = None,
    ) -> str:
        """Prepara una edición. No escribe el disco."""
        payload: dict[str, object] = {
            "task_id": task_id,
            "source_path": source_path,
            "content": content,
            "summary": summary,
            "expected_sha256": expected_sha256,
        }
        return gateway.invoke("propose_write", payload)

    def propose_delete(task_id: str, source_path: str, summary: str) -> str:
        """Prepara un borrado. No mueve el archivo."""
        return gateway.invoke(
            "propose_delete",
            {"task_id": task_id, "source_path": source_path, "summary": summary},
        )

    return [
        read_note,
        search_memory,
        expand_evidence,
        audit_unlinked,
        load_skill,
        load_skill_resource,
        record_semantic_fact,
        create_inbox_note,
        propose_write,
        propose_delete,
    ]
