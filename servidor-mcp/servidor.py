"""Servidor MCP da Central de Salas (Streamable HTTP, protocolo 2026-07-28).

Tres tools, um resource e o ciclo de MRTR na reserva. Todo o protocolo
(validacao do `_meta`, headers espelhados, -32021, selagem do `requestState`)
fica a cargo do SDK oficial `mcp`; aqui mora so o dominio e o log no stderr.

    REQUEST_STATE_SECRET=... uv run python servidor.py
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Annotated, Any, Literal

import uvicorn
from pydantic import BaseModel, Field, create_model

from mcp.server.elicitation import AcceptedElicitation, ElicitationResult
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.resolve import Elicit, Resolve
from mcp.server.request_state import RequestStateSecurity

DADOS = Path(__file__).resolve().parent.parent / "dados"
SALAS: list[dict[str, Any]] = json.loads((DADOS / "salas.json").read_text(encoding="utf-8"))
RESERVAS: list[dict[str, Any]] = json.loads((DADOS / "reservas.json").read_text(encoding="utf-8"))
POLITICA_TEXTO = (DADOS / "politica-de-uso.md").read_text(encoding="utf-8")
POLITICA_VERSAO = POLITICA_TEXTO.splitlines()[0].split(":", 1)[1].strip()

SAO_PAULO = timezone(timedelta(hours=-3))
ABERTURA, FECHAMENTO = time(8, 0), time(20, 0)
DURACAO_MAXIMA = timedelta(hours=2)
REQUEST_STATE_TTL = 600.0  # 10 minutos, dentro da faixa de 5 a 30 exigida

ERRO_JANELA = "Fora da janela de uso: a politica permite reservas entre 08:00 e 20:00"
ERRO_DURACAO = "Duracao acima do limite: a politica permite no maximo 2 horas"
ERRO_INTERVALO = "Intervalo invalido: fim deve ser posterior a inicio"
ERRO_SEM_ALTERNATIVA = "Sem alternativas disponiveis no intervalo"


# --------------------------------------------------------------------------- dominio


def _sala(sala_id: str) -> dict[str, Any] | None:
    return next((s for s in SALAS if s["id"] == sala_id), None)


def _instante(valor: str) -> datetime:
    try:
        dt = datetime.fromisoformat(valor)
    except ValueError:
        raise ToolError(f"Data invalida: {valor}") from None
    return dt.replace(tzinfo=SAO_PAULO) if dt.tzinfo is None else dt


def validar(sala: str, inicio: str, fim: str) -> tuple[datetime, datetime]:
    """Aplica as regras de sala e de politica; devolve o intervalo em horario de Sao Paulo."""
    if _sala(sala) is None:
        raise ToolError(f"Sala inexistente: {sala}")
    ini, fi = _instante(inicio).astimezone(SAO_PAULO), _instante(fim).astimezone(SAO_PAULO)
    if fi <= ini:
        raise ToolError(ERRO_INTERVALO)
    if ini.date() != fi.date() or ini.time() < ABERTURA or fi.time() > FECHAMENTO:
        raise ToolError(ERRO_JANELA)
    if fi - ini > DURACAO_MAXIMA:
        raise ToolError(ERRO_DURACAO)
    return ini, fi


def conflitos(sala: str, ini: datetime, fi: datetime) -> list[dict[str, Any]]:
    return [
        r
        for r in RESERVAS
        if r["sala"] == sala and _instante(r["inicio"]) < fi and ini < _instante(r["fim"])
    ]


def alternativas(sala: str, ini: datetime, fi: datetime) -> list[str]:
    """Salas livres no intervalo, capacidade >= a pedida, por (capacidade, id), no maximo tres."""
    minima = _sala(sala)["capacidade"]  # type: ignore[index]
    livres = [s for s in SALAS if s["id"] != sala and s["capacidade"] >= minima and not conflitos(s["id"], ini, fi)]
    livres.sort(key=lambda s: (s["capacidade"], s["id"]))
    return [s["id"] for s in livres[:3]]


# --------------------------------------------------------------------------- schemas


class SalaOut(BaseModel):
    id: str
    nome: str
    capacidade: int
    recursos: list[str]


class ListaDeSalas(BaseModel):
    salas: list[SalaOut]


class ConflitoOut(BaseModel):
    id: str
    inicio: str
    fim: str
    responsavel: str


class Disponibilidade(BaseModel):
    sala: str
    livre: bool
    conflitos: list[ConflitoOut]


class ReservaOut(BaseModel):
    reserva: str | None = None
    reservado: bool = True
    sala: str | None = None
    inicio: str | None = None
    fim: str | None = None
    responsavel: str | None = None
    politica: str | None = None
    motivo: str | None = None


class EscolhaDeSala(BaseModel):
    """Forma base da resposta da elicitation; o enum real e montado por pedido."""

    sala: str


def _schema_da_escolha(opcoes: list[str]) -> type[BaseModel]:
    """Schema plano com `sala` restrita as alternativas, na ordem calculada (enum, ou const se for uma so)."""
    return create_model(
        "EscolhaDeSala",
        __base__=EscolhaDeSala,
        sala=(Literal[tuple(opcoes)], Field(title="Sala", description="Sala alternativa escolhida")),  # type: ignore[valid-type]
    )


# --------------------------------------------------------------------------- servidor


def _seguranca_do_estado() -> RequestStateSecurity:
    segredo = os.environ.get("REQUEST_STATE_SECRET", "")
    if len(segredo.encode()) < 32:
        sys.exit(
            "REQUEST_STATE_SECRET ausente ou curta (minimo 32 bytes). Gere uma com:\n"
            '  python -c "import secrets; print(secrets.token_hex(32))"'
        )
    # AES-256-GCM do SDK (chave derivada por HKDF), com expiracao e vinculo ao pedido original.
    return RequestStateSecurity(keys=[segredo], ttl=REQUEST_STATE_TTL)


mcp = MCPServer(
    name="central-de-salas",
    version="1.0.0",
    request_state_security=_seguranca_do_estado(),
)


@mcp.tool(description="Lista todas as salas com capacidade e recursos.")
def listar_salas() -> ListaDeSalas:
    return ListaDeSalas(salas=[SalaOut(**s) for s in SALAS])


@mcp.tool(description="Diz se uma sala esta livre no intervalo, e quais reservas conflitam.")
def consultar_disponibilidade(sala: str, inicio: str, fim: str) -> Disponibilidade:
    ini, fi = validar(sala, inicio, fim)
    em_conflito = [ConflitoOut(**{k: r[k] for k in ("id", "inicio", "fim", "responsavel")}) for r in conflitos(sala, ini, fi)]
    return Disponibilidade(sala=sala, livre=not em_conflito, conflitos=em_conflito)


def escolha_de_sala(sala: str, inicio: str, fim: str) -> Elicit[EscolhaDeSala] | None:
    """Resolver do MRTR: roda antes do corpo de `reservar_sala`, a cada rodada.

    Sem conflito nao ha pergunta (None). Com conflito e alternativas, devolve a
    elicitation; o SDK transforma isso em `input_required` e, no retry, injeta a
    resposta. O pedido e reconstruido dos argumentos que o `requestState` selou.
    """
    ini, fi = validar(sala, inicio, fim)
    if not conflitos(sala, ini, fi):
        return None
    opcoes = alternativas(sala, ini, fi)
    if not opcoes:
        raise ToolError(ERRO_SEM_ALTERNATIVA)
    return Elicit("A sala pedida esta ocupada nesse intervalo. Escolha uma alternativa.", _schema_da_escolha(opcoes))


@mcp.tool(description="Reserva uma sala. Se o intervalo estiver ocupado, pergunta qual alternativa usar.")
def reservar_sala(
    sala: str,
    inicio: str,
    fim: str,
    responsavel: str,
    escolha: Annotated[ElicitationResult[EscolhaDeSala], Resolve(escolha_de_sala)],
) -> ReservaOut:
    if not isinstance(escolha, AcceptedElicitation):
        return ReservaOut(reservado=False, motivo="recusado")
    destino = sala if escolha.data is None else escolha.data.sala
    ini, fi = validar(destino, inicio, fim)
    if conflitos(destino, ini, fi):
        raise ToolError(ERRO_SEM_ALTERNATIVA)
    reserva = {
        "id": f"res-{len(RESERVAS) + 1:04d}",
        "sala": destino,
        "inicio": inicio,
        "fim": fim,
        "responsavel": responsavel,
    }
    RESERVAS.append(reserva)
    return ReservaOut(
        reserva=reserva["id"], sala=destino, inicio=inicio, fim=fim, responsavel=responsavel, politica=POLITICA_VERSAO
    )


@mcp.resource("politica://uso", name="politica-de-uso", mime_type="text/markdown")
def politica_de_uso() -> str:
    return POLITICA_TEXTO


# --------------------------------------------------------------------------- log no stderr


class LogDeRequests:
    """ASGI: registra no stderr metodo, id e traceparent de todo POST, inclusive os rejeitados."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or scope.get("method") != "POST":
            await self.app(scope, receive, send)
            return
        mensagens = []
        corpo = b""
        while True:
            msg = await receive()
            mensagens.append(msg)
            if msg["type"] != "http.request":
                break
            corpo += msg.get("body", b"")
            if not msg.get("more_body"):
                break
        try:
            req = json.loads(corpo)
            meta = (req.get("params") or {}).get("_meta") or {}
            linha = (
                f"mcp method={req.get('method')} id={json.dumps(req.get('id'))} "
                f"name={(req.get('params') or {}).get('name') or (req.get('params') or {}).get('uri') or '-'} "
                f"traceparent={meta.get('traceparent', '-')} "
                f"caps={json.dumps(meta.get('io.modelcontextprotocol/clientCapabilities'), separators=(',', ':'))}"
            )
        except (ValueError, AttributeError):
            linha = "mcp corpo nao-JSON"
        print(linha, file=sys.stderr, flush=True)

        async def replay() -> Any:
            return mensagens.pop(0) if mensagens else await receive()

        await self.app(scope, replay, send)


app = LogDeRequests(mcp.streamable_http_app(streamable_http_path="/mcp", json_response=True, stateless_http=True))


if __name__ == "__main__":
    host = os.environ.get("MCP_HOST", "127.0.0.1")
    porta = int(os.environ.get("MCP_PORT", "7301"))
    uvicorn.run(app, host=host, port=porta, log_level="warning")
