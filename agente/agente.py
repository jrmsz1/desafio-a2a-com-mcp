"""Agente Central de Salas: servidor A2A v1.0 por fora, host MCP por dentro.

O agente nao conhece regra de sala. Ele interpreta o pedido em formato fixo,
descobre as tools do servidor MCP por `tools/list`, le a versao da politica
pelo resource `politica://uso` e traduz o resultado MCP em estado de Task A2A.

A ponte: um `input_required` do MCP vira `TASK_STATE_INPUT_REQUIRED`, com o
`requestState` guardado aqui, por Task, opaco e nunca exposto. A continuacao
A2A repete o `tools/call` original (id JSON-RPC novo) com `inputResponses` e o
`requestState` ecoado sem modificacao.

    uv run python agente.py
"""

from __future__ import annotations

import json
import os
import re
import secrets
import sys
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import uvicorn
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.context import ServerCallContext
from a2a.server.routes import DefaultServerCallContextBuilder, create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    AgentProvider,
    AgentSkill,
    Part,
    Task,
    TaskState,
    TaskStatus,
)
from mcp import Client
from mcp import types as mcp_types
from mcp.shared.exceptions import MCPError
from starlette.applications import Starlette

HOST = os.environ.get("AGENTE_HOST", "127.0.0.1")
PORTA = int(os.environ.get("AGENTE_PORT", "7300"))
URL_PUBLICA = os.environ.get("AGENTE_URL", f"http://{HOST}:{PORTA}")
MCP_URL = os.environ.get("MCP_URL", "http://127.0.0.1:7301/mcp")
PROTOCOLO_MCP = "2026-07-28"
TOOL_RESERVA = "reservar_sala"
RECURSO_POLITICA = "politica://uso"

PEDIDO = re.compile(r"^reservar\s+sala=(\S+)\s+inicio=(\S+)\s+fim=(\S+)\s+responsavel=(.+)$")
ESCOLHA = re.compile(r"^escolha=(\S+)$")
TRACEPARENT = re.compile(r"^([0-9a-f]{2})-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})$")


def log(msg: str) -> None:
    print(f"agente {msg}", file=sys.stderr, flush=True)


# --------------------------------------------------------------------------- cliente MCP


class ClienteMCP(Client):
    """`mcp.Client` declarando exatamente `{"elicitation": {"form": {}}}`.

    O `ClientSession` do SDK so anuncia elicitation quando ha um callback, e
    nesse caso anuncia form e url. O agente nao usa callback (precisa enxergar
    o `input_required` cru para pausar a Task) e so atende form mode, entao
    fixamos as capabilities. E o unico ajuste sobre o SDK.
    """

    CAPABILITIES = mcp_types.ClientCapabilities(
        elicitation=mcp_types.ElicitationCapability(form=mcp_types.FormElicitationCapability())
    )

    async def _build_session(self, exit_stack):  # type: ignore[no-untyped-def]
        sessao = await super()._build_session(exit_stack)
        sessao._build_capabilities = lambda _versao: self.CAPABILITIES  # type: ignore[method-assign]
        return sessao


class Rastro:
    """W3C trace context de uma Task: mesmo trace-id, span-id novo a cada request MCP."""

    def __init__(self, traceparent: str | None) -> None:
        m = TRACEPARENT.match((traceparent or "").strip().lower())
        self.trace_id = m.group(2) if m else secrets.token_hex(16)
        self.flags = m.group(4) if m else "01"

    def meta(self) -> dict[str, Any]:
        return {"traceparent": f"00-{self.trace_id}-{secrets.token_hex(8)}-{self.flags}"}


# --------------------------------------------------------------------------- estado da ponte


@dataclass
class Pausa:
    """O que a Task pausada precisa para retomar. Nunca sai do processo do agente."""

    argumentos: dict[str, Any]
    chave: str  # chave do inputRequests, devolvida igual no inputResponses
    request_state: str  # opaco: guardado e ecoado, nunca aberto
    opcoes: list[str]  # o enum da elicitation, na ordem recebida
    politica: str
    rastro: Rastro


def _texto(parts: Any) -> str:
    return " ".join(p.text for p in parts if p.text).strip()


def _opcoes_da_elicitation(pedido: Any) -> list[str] | None:
    """Le as opcoes do requestedSchema plano (enum, ou const quando ha uma so)."""
    if getattr(pedido, "method", None) != "elicitation/create":
        return None
    params = pedido.params
    if getattr(params, "mode", "form") != "form":
        return None
    propriedades = (params.requested_schema or {}).get("properties") or {}
    if len(propriedades) != 1:
        return None
    campo = next(iter(propriedades.values()))
    if "enum" in campo:
        return [str(v) for v in campo["enum"]]
    if "const" in campo:
        return [str(campo["const"])]
    return None


class AgenteDeSalas(AgentExecutor):
    def __init__(self, mcp: Client) -> None:
        self.mcp = mcp
        self.pausas: dict[str, Pausa] = {}

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        updater = TaskUpdater(event_queue, context.task_id, context.context_id)
        self.pausas.pop(context.task_id, None)
        await updater.cancel()

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        task_id, context_id, mensagem = context.task_id, context.context_id, context.message
        if not (task_id and context_id and mensagem):
            return
        updater = TaskUpdater(event_queue, task_id, context_id)
        traceparent = (context.call_context.state.get("headers") or {}).get("traceparent")
        texto = _texto(mensagem.parts)

        if context.current_task is None:
            await event_queue.enqueue_event(
                Task(
                    id=task_id,
                    context_id=context_id,
                    status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
                    history=[mensagem],
                )
            )
            await self._novo_pedido(updater, texto, Rastro(traceparent))
        else:
            await self._continuacao(updater, task_id, texto, traceparent)

    # ----------------------------------------------------------------- pedido novo

    async def _novo_pedido(self, updater: TaskUpdater, texto: str, rastro: Rastro) -> None:
        await updater.start_work()
        m = PEDIDO.match(texto)
        if not m:
            await self._falhar(
                updater, "Pedido invalido: use reservar sala=<id> inicio=<iso8601> fim=<iso8601> responsavel=<nome>"
            )
            return
        argumentos = dict(zip(("sala", "inicio", "fim", "responsavel"), (g.strip() for g in m.groups())))
        try:
            # Descoberta em runtime: a tool precisa estar anunciada pelo servidor.
            tools = await self.mcp.session.list_tools(
                params=mcp_types.PaginatedRequestParams(_meta=rastro.meta())
            )
            if not any(t.name == TOOL_RESERVA for t in tools.tools):
                await self._falhar(updater, f"O servidor MCP nao anuncia a tool {TOOL_RESERVA}")
                return
            politica = await self._versao_da_politica(rastro)
            resultado = await self.mcp.session.call_tool(
                TOOL_RESERVA, argumentos, meta=rastro.meta(), allow_input_required=True
            )
        except (MCPError, OSError, RuntimeError) as e:
            await self._falhar(updater, f"Falha ao falar com o servidor MCP: {e}")
            return
        await self._traduzir(updater, resultado, argumentos, politica, rastro)

    async def _versao_da_politica(self, rastro: Rastro) -> str:
        recurso = await self.mcp.session.read_resource(RECURSO_POLITICA, meta=rastro.meta())
        texto = next((c.text for c in recurso.contents if getattr(c, "text", None)), "")
        primeira = texto.splitlines()[0] if texto else ""
        return primeira.split(":", 1)[1].strip() if primeira.startswith("versao:") else ""

    # ----------------------------------------------------------------- continuacao

    async def _continuacao(self, updater: TaskUpdater, task_id: str, texto: str, traceparent: str | None) -> None:
        pausa = self.pausas.get(task_id)
        if pausa is None:
            await self._falhar(updater, "A Task nao esta aguardando escolha")
            return
        m = ESCOLHA.match(texto)
        valor = m.group(1) if m else None
        if valor != "recusar" and valor not in pausa.opcoes:
            # Escolha fora do enum: a Task continua pausada e repete a mesma lista.
            await self._pausar(updater, pausa)
            return

        if traceparent and TRACEPARENT.match(traceparent.strip().lower()):
            pausa.rastro = Rastro(traceparent)
        resposta = (
            mcp_types.ElicitResult(action="decline")
            if valor == "recusar"
            else mcp_types.ElicitResult(action="accept", content={"sala": valor})
        )
        del self.pausas[task_id]
        await updater.start_work()
        try:
            # O retry: mesmo tools/call, id JSON-RPC novo (o SDK gera um por request),
            # inputResponses com a chave recebida e o requestState byte a byte.
            resultado = await self.mcp.session.call_tool(
                TOOL_RESERVA,
                pausa.argumentos,
                input_responses={pausa.chave: resposta},
                request_state=pausa.request_state,
                meta=pausa.rastro.meta(),
                allow_input_required=True,
            )
        except (MCPError, OSError, RuntimeError) as e:
            await self._falhar(updater, f"Falha ao falar com o servidor MCP: {e}")
            return
        await self._traduzir(updater, resultado, pausa.argumentos, pausa.politica, pausa.rastro)

    # ----------------------------------------------------------------- traducao MCP -> A2A

    async def _traduzir(
        self, updater: TaskUpdater, resultado: Any, argumentos: dict[str, Any], politica: str, rastro: Rastro
    ) -> None:
        if isinstance(resultado, mcp_types.InputRequiredResult):
            pedidos = resultado.input_requests or {}
            opcoes = _opcoes_da_elicitation(next(iter(pedidos.values()))) if len(pedidos) == 1 else None
            if not opcoes or not resultado.request_state:
                await self._falhar(updater, "O servidor MCP pediu uma informacao que o agente nao sabe repassar")
                return
            pausa = Pausa(argumentos, next(iter(pedidos)), resultado.request_state, opcoes, politica, rastro)
            self.pausas[updater.task_id] = pausa
            await self._pausar(updater, pausa)
            return

        if resultado.is_error:
            await self._falhar(updater, _texto(resultado.content) or "Erro na execucao da tool")
            return

        dados = resultado.structured_content or {}
        if dados.get("reservado") is False:
            await updater.cancel(self._mensagem(updater, f"Reserva nao realizada: {dados.get('motivo') or 'recusada'}."))
            return

        reserva = {
            "reserva": dados.get("reserva"),
            "sala": dados.get("sala"),
            "inicio": dados.get("inicio"),
            "fim": dados.get("fim"),
            "responsavel": dados.get("responsavel"),
            "politica": politica,
        }
        await updater.add_artifact([Part(text=json.dumps(reserva, ensure_ascii=False))], name="reserva")
        await updater.complete(
            self._mensagem(updater, f"Reserva {reserva['reserva']} confirmada na {reserva['sala']}.")
        )

    async def _pausar(self, updater: TaskUpdater, pausa: Pausa) -> None:
        await updater.requires_input(self._mensagem(updater, "alternativas: " + ", ".join(pausa.opcoes)))

    async def _falhar(self, updater: TaskUpdater, texto: str) -> None:
        log(f"task={updater.task_id} falhou: {texto}")
        await updater.failed(self._mensagem(updater, texto))

    @staticmethod
    def _mensagem(updater: TaskUpdater, texto: str) -> Any:
        return updater.new_agent_message(parts=[Part(text=texto)])


# --------------------------------------------------------------------------- A2A


class ContextoSomenteV1(DefaultServerCallContextBuilder):
    """Header `A2A-Version` ausente vale como `1.0` neste endpoint.

    O SDK segue a regra da spec 1.0 (sem header, assume 0.3) e recusa o request.
    Este endpoint so serve o binding 1.0 (sem compat 0.3), e o cliente do
    contrato envia requests 1.0 sem o header. Um header explicito diferente de
    1.x continua sendo recusado pelo SDK.
    """

    def build(self, request):  # type: ignore[no-untyped-def]
        contexto: ServerCallContext = super().build(request)
        headers = contexto.state.setdefault("headers", {})
        if not headers.get("a2a-version") and not headers.get("A2A-Version"):
            headers["a2a-version"] = "1.0"
        return contexto


def agent_card() -> AgentCard:
    return AgentCard(
        name="Central de Salas",
        description="Reserva salas de reuniao da Hill Valley Tech.",
        provider=AgentProvider(organization="Hill Valley Tech", url="https://hillvalley.example"),
        version="1.0.0",
        supported_interfaces=[
            AgentInterface(url=f"{URL_PUBLICA}/a2a", protocol_binding="JSONRPC", protocol_version="1.0")
        ],
        capabilities=AgentCapabilities(streaming=False, push_notifications=False, extended_agent_card=False),
        default_input_modes=["text/plain"],
        default_output_modes=["text/plain"],
        skills=[
            AgentSkill(
                id="reservar-sala",
                name="Reservar sala",
                description="Reserva uma sala em um intervalo. Se houver conflito, pergunta qual alternativa usar.",
                tags=["salas", "agenda"],
                input_modes=["text/plain"],
                output_modes=["text/plain"],
                examples=[
                    "reservar sala=sala-garagem inicio=2026-11-03T14:00:00-03:00 "
                    "fim=2026-11-03T15:00:00-03:00 responsavel=Marty"
                ],
            )
        ],
    )


def criar_app() -> Starlette:
    mcp = ClienteMCP(
        MCP_URL,
        mode=PROTOCOLO_MCP,
        client_info=mcp_types.Implementation(name="agente-central-de-salas", version="1.0.0"),
        cache=None,
    )
    card = agent_card()
    handler = DefaultRequestHandler(agent_executor=AgenteDeSalas(mcp), task_store=InMemoryTaskStore(), agent_card=card)

    @asynccontextmanager
    async def ciclo_de_vida(_app: Starlette):  # type: ignore[no-untyped-def]
        async with mcp:
            log(f"A2A em {URL_PUBLICA}/a2a, MCP em {MCP_URL}")
            yield

    return Starlette(
        routes=[*create_agent_card_routes(agent_card=card), *create_jsonrpc_routes(
                request_handler=handler, rpc_url="/a2a", context_builder=ContextoSomenteV1()
            ),
        ],
        lifespan=ciclo_de_vida,
    )


if __name__ == "__main__":
    uvicorn.run(criar_app(), host=HOST, port=PORTA, log_level="warning")
