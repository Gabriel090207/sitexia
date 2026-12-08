import asyncio
import json
import logging
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from google.api_core.exceptions import Aborted, DeadlineExceeded, ServiceUnavailable

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from starlette.concurrency import run_in_threadpool

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.dependencies.auth import AuthenticatedUser, get_current_user

from app.services.video_reference import prepare_video_reference
from app.services.generation_credits import (
    reserve_generation_credits,
    attach_generation_task,
    charge_reserved_generation,
    release_reserved_generation,
    get_generation_by_task_for_user,
)

from app.services.deepswap import (
    create_image_to_video_task,
    create_text_to_video_task,
    create_video_extend_task,
    get_video_task,
)

logger = logging.getLogger(__name__)


def calculate_generation_cost(
    mode: str,
    duration: int
) -> float:

    if duration not in (5, 10, 15):
        raise HTTPException(
            status_code=400,
            detail="Duração inválida."
        )

    if mode == "reference-to-video":
        cost_per_5_seconds = 2.0
    else:
        cost_per_5_seconds = 1.2

    return (duration / 5) * cost_per_5_seconds


class VideoCreationResponse(BaseModel):
    taskId: str


_VIDEO_CREATION_MESSAGES = {
    "video_creation_rejected": "O serviço não aceitou a solicitação de geração de vídeo.",
    "video_release_unconfirmed": (
        "Não foi possível confirmar a liberação da reserva. Não inicie outra geração para substituir esta tentativa."
    ),
    "video_creation_unconfirmed": (
        "Não foi possível confirmar a criação do vídeo. A tarefa ou reserva pode existir. "
        "Não inicie outra geração para substituir esta tentativa."
    ),
    "video_invalid_creation_response": "A API não retornou uma tarefa de geração válida.",
    "video_task_link_unconfirmed": (
        "A tarefa de vídeo foi criada, mas não foi possível confirmar seu vínculo. "
        "Não inicie outra geração para substituir esta tentativa."
    ),
}


def _video_creation_error(status: int, code: str) -> HTTPException:
    return HTTPException(status, {"code": code, "message": _VIDEO_CREATION_MESSAGES[code]})


class _VideoCreationRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()
        fields = {"prompt", "duration", "image_url", "source_task_id"}

        async def handle_creation(request: Request):
            try:
                return await handle(request)
            except RequestValidationError as error:
                # Default FastAPI validation can echo input values and extra keys.
                raise HTTPException(422, [
                    {"type": issue["type"],
                     "loc": ["body", *[field for field in issue["loc"][1:] if field in fields]],
                     "msg": "Campo ausente ou inválido."}
                    for issue in error.errors()
                ]) from None

        return handle_creation


creation_router = APIRouter(route_class=_VideoCreationRoute)


async def create_reserved_video(user_id, mode, duration, create_task, *task_args):
    cost = calculate_generation_cost(mode, duration)
    # Sem chave do cliente: um retry HTTP completo é uma nova operação.
    internal_failure_status = 503 if mode == "video-extend" else 502
    try:
        generation = reserve_generation_credits(
            user_id, str(uuid4()), cost, "video-generation", mode
        )
    except ValueError as error:
        if error.args == ("Usuário não encontrado.",):
            raise HTTPException(404, "Usuário não encontrado.") from None
        if error.args == ("Créditos insuficientes.",):
            raise HTTPException(402, "Créditos insuficientes.") from None
        raise HTTPException(400, "Não foi possível reservar créditos para a geração.") from None
    except Exception as error:
        logger.warning("Reserva de vídeo não confirmada: errorType=%s", type(error).__name__)
        raise _video_creation_error(internal_failure_status, "video_creation_unconfirmed") from None

    generation_id = generation["generationId"]

    def release_after_rejection():
        try:
            release_reserved_generation(generation_id)
        except Exception:
            logger.warning("Liberação de vídeo inconclusiva category=release_unconfirmed generationId=%s",
                           generation_id)
            raise _video_creation_error(internal_failure_status, "video_release_unconfirmed") from None

    try:
        task = await create_task(*task_args)
    except httpx.HTTPStatusError as error:
        provider_status = error.response.status_code
        # 408 e 5xx não comprovam que o provedor deixou de criar a tarefa.
        if 400 <= provider_status < 500 and provider_status != 408:
            release_after_rejection()
            logger.warning("Criação de vídeo rejeitada: http_status=%s generationId=%s",
                           provider_status, generation_id)
            raise _video_creation_error(502, "video_creation_rejected") from None
        logger.warning("Criação de vídeo ambígua: http_status=%s generationId=%s",
                       provider_status, generation_id)
        raise _video_creation_error(502, "video_creation_unconfirmed") from None
    except (httpx.HTTPError, json.JSONDecodeError) as error:
        logger.warning("Criação de vídeo ambígua: generationId=%s errorType=%s",
                       generation_id, type(error).__name__)
        raise _video_creation_error(502, "video_creation_unconfirmed") from None
    except asyncio.CancelledError:
        logger.warning("Criação de vídeo cancelada; reserva mantida: generationId=%s", generation_id)
        raise
    except (ValueError, HTTPException) as error:
        # Preserva a liberação para validações definitivas dos helpers.
        release_after_rejection()
        status = error.status_code if isinstance(error, HTTPException) else internal_failure_status
        raise _video_creation_error(status, "video_invalid_creation_response") from None
    except Exception as error:
        logger.warning("Criação de vídeo não confirmada; reserva mantida: generationId=%s errorType=%s",
                       generation_id, type(error).__name__)
        raise _video_creation_error(internal_failure_status, "video_creation_unconfirmed") from None

    task_id = task.get("taskId") if isinstance(task, dict) else None
    if (
        isinstance(task_id, bool)
        or not isinstance(task_id, (str, int))
        or not str(task_id).strip()
        or "/" in str(task_id)
    ):
        release_after_rejection()
        raise _video_creation_error(502, "video_invalid_creation_response") from None

    task_id = str(task_id)
    try:
        try:
            attach_generation_task(generation_id, task_id)
        except (Aborted, DeadlineExceeded, ServiceUnavailable):
            logger.warning(
                "Repetindo vínculo após falha transitória: generationId=%s taskId=%s",
                generation_id, task_id,
            )
            attach_generation_task(generation_id, task_id)
    except Exception:
        # A task já existe: falhar ao persistir o vínculo não autoriza liberação.
        logger.warning(
            "Falha ao vincular task; reserva mantida: generationId=%s taskId=%s",
            generation_id, task_id,
        )
        raise _video_creation_error(internal_failure_status, "video_task_link_unconfirmed") from None
    return VideoCreationResponse(taskId=task_id)


router = APIRouter(
    prefix="/video-generation",
    tags=["Video Generation"],
)


class ImageToVideoRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    image_url: str
    prompt: str = Field(max_length=1500)
    duration: int


class VideoExtendRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_task_id: str
    prompt: str = Field(max_length=1500)
    duration: int = Field(strict=True)

    @field_validator("source_task_id")
    @classmethod
    def valid_source_task_id(cls, value: str) -> str:
        if not value or any(char not in "0123456789" for char in value):
            raise ValueError("Identificador da tarefa inválido.")
        canonical = value.lstrip("0")
        if not canonical or len(canonical) > 19 or (len(canonical) == 19 and canonical > "9223372036854775807"):
            raise ValueError("Identificador da tarefa fora do intervalo int64 positivo.")
        return canonical

    @field_validator("duration")
    @classmethod
    def valid_duration(cls, value: int) -> int:
        if value not in (5, 10, 15):
            raise ValueError("Duração inválida.")
        return value


class ReferenceToVideoRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reference_url: str
    prompt: str = Field(max_length=1500)
    duration: int


class TextToVideoRequest(BaseModel):
    """Text-only T2V: legacy reference_image_url is explicitly rejected (422)."""
    model_config = ConfigDict(extra="forbid")

    prompt: str = Field(max_length=1500)
    duration: int



@creation_router.post("/image-to-video", response_model=VideoCreationResponse)
async def create_image_to_video(
    request: ImageToVideoRequest,
    current_user: Annotated[
        AuthenticatedUser,
        Depends(get_current_user),
    ],
):

    reference = await run_in_threadpool(prepare_video_reference, current_user.uid, request.image_url, bounded_dimensions=True)

    return await create_reserved_video(
        current_user.uid,
        "image-to-video",
        request.duration,
        create_image_to_video_task,
        reference,
        request.prompt,
        request.duration
    )


def authorize_video_task(task_id: str, uid: str) -> dict:
    """Only backend-written generation bindings prove task ownership.

    A saved owned object proves access to that copy, not to a provider task ID
    written in the library. Legacy tasks without this binding stay denied.
    """
    try:
        generation = get_generation_by_task_for_user(task_id, uid)
    except ValueError:
        raise HTTPException(404, "Geração não encontrada.") from None
    except Exception:
        raise HTTPException(503, "Não foi possível validar a geração.") from None
    if generation is None or generation.get("type") != "video-generation":
        raise HTTPException(404, "Geração não encontrada.")
    return generation


class VideoTaskPendingResponse(BaseModel):
    taskId: str
    taskStatus: Literal["PENDING", "RUNNING", "UNKNOWN"]


class VideoTaskSucceededResponse(BaseModel):
    taskId: str
    taskStatus: Literal["SUCCEEDED"]
    videoUrl: str


class VideoTaskFailure(BaseModel):
    code: Literal["video_generation_failed"]
    message: str


class VideoTaskFailedResponse(BaseModel):
    taskId: str
    taskStatus: Literal["FAILED"]
    error: VideoTaskFailure


VideoTaskResponse = Annotated[
    VideoTaskPendingResponse | VideoTaskSucceededResponse | VideoTaskFailedResponse,
    Field(discriminator="taskStatus"),
]


@router.get("/task/{task_id}", response_model=VideoTaskResponse)
async def get_video_generation_task(
    task_id: str,
    current_user: Annotated[AuthenticatedUser, Depends(get_current_user)],
):
    try:
        generation = authorize_video_task(task_id, current_user.uid)
    except HTTPException as error:
        if error.status_code == 404:
            raise HTTPException(404, {"code": "video_invalid_task", "message": "Geração não encontrada."}) from None
        raise HTTPException(503, {"code": "video_task_unavailable",
                                  "message": "Não foi possível validar a geração."}) from None

    try:
        task = await get_video_task(task_id)
    except (httpx.HTTPError, json.JSONDecodeError):
        raise HTTPException(502, {"code": "video_task_unavailable",
                                  "message": "Não foi possível consultar a tarefa de vídeo."}) from None
    except Exception as error:
        logger.warning("Consulta de vídeo indisponível: errorType=%s", type(error).__name__)
        raise HTTPException(500, {"code": "video_task_unavailable",
                                  "message": "Não foi possível consultar a tarefa de vídeo."}) from None

    if not isinstance(task, dict):
        raise HTTPException(502, {"code": "video_invalid_task",
                                  "message": "Resposta inválida da geração de vídeo."})
    if "taskId" in task:
        returned_id = task["taskId"]
        if (isinstance(returned_id, bool) or not isinstance(returned_id, (str, int))
                or str(returned_id) != task_id):
            raise HTTPException(502, {"code": "video_invalid_task",
                                  "message": "Identidade da tarefa de vídeo incompatível."})
    status = task.get("taskStatus")
    if not isinstance(status, str) or status not in {"SUCCEEDED", "FAILED", "PENDING", "RUNNING", "UNKNOWN"}:
        raise HTTPException(502, {"code": "video_invalid_task",
                                  "message": "Estado da tarefa de vídeo inválido."})

    try:
        if status == "SUCCEEDED":
            charge_reserved_generation(generation["generationId"])
        elif status == "FAILED":
            release_reserved_generation(generation["generationId"])
        elif status not in ("PENDING", "RUNNING"):
            logger.warning("Consulta de vídeo category=unknown_status")
    except Exception:
        logger.warning("Consulta de vídeo category=financial_finalization_unconfirmed")
        raise HTTPException(503, {
            "code": "financial_finalization_unconfirmed",
            "taskStatus": status,
            "message": "Não foi possível confirmar a finalização financeira da geração de vídeo. Não inicie outra geração para substituir esta tentativa.",
        }) from None

    if status == "SUCCEEDED":
        # A disponibilidade da mídia não altera a decisão financeira já aplicada.
        video_url = task.get("videoUrl")
        if isinstance(video_url, str) and not any(
            char.isspace() or ord(char) < 32 or ord(char) == 127 for char in video_url
        ):
            try:
                url = urlsplit(video_url)
                if url.scheme in ("http", "https") and url.hostname and url.username is None:
                    url.port  # Rejeitar portas malformadas e preservar a URL original.
                    return VideoTaskSucceededResponse(taskId=task_id, taskStatus="SUCCEEDED", videoUrl=video_url)
            except ValueError:
                pass
        raise HTTPException(502, {"code": "video_results_unavailable",
                                  "message": "A geração terminou sem retornar o vídeo."})

    if status == "FAILED":
        return VideoTaskFailedResponse(
            taskId=task_id, taskStatus="FAILED",
            error=VideoTaskFailure(code="video_generation_failed", message="A geração do vídeo falhou."),
        )

    return VideoTaskPendingResponse(taskId=task_id, taskStatus=status)


@creation_router.post("/extend", response_model=VideoCreationResponse)
async def extend_video(
    request: VideoExtendRequest,
    current_user: Annotated[
        AuthenticatedUser,
        Depends(get_current_user),
    ],
):

    authorize_video_task(request.source_task_id, current_user.uid)

    return await create_reserved_video(
        current_user.uid,
        "video-extend",
        request.duration,
        create_video_extend_task,
        request.source_task_id,
        request.prompt,
        request.duration,
    )


@router.post("/reference-to-video")
async def create_reference_to_video(
    request: ReferenceToVideoRequest,
    current_user: Annotated[
        AuthenticatedUser,
        Depends(get_current_user),
    ],
):

    # Keep the authenticated route explicit for old clients; historical task
    # queries/finalizers remain available through the shared task endpoint.
    raise HTTPException(410, "Referência para Vídeo está indisponível para novas gerações.")


@creation_router.post("/text-to-video", response_model=VideoCreationResponse)
async def create_text_to_video(
    request: TextToVideoRequest,
    current_user: Annotated[
        AuthenticatedUser,
        Depends(get_current_user),
    ],
):

    return await create_reserved_video(
        current_user.uid,
        "text-to-video",
        request.duration,
        create_text_to_video_task,
        request.prompt,
        request.duration
    )


router.include_router(creation_router)
