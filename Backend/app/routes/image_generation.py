import asyncio
import json
import logging
from typing import Annotated, Literal
from uuid import uuid4

import httpx
from google.api_core.exceptions import Aborted, DeadlineExceeded, ServiceUnavailable

from fastapi import APIRouter, Depends, HTTPException, Response

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.dependencies.auth import AuthenticatedUser, get_current_user

from app.services.generation_credits import (
    reserve_generation_credits,
    attach_generation_task,
    charge_reserved_generation,
    release_reserved_generation,
    get_generation_by_task_for_user,
)

from app.services.image_generation_work import ImageTransferIntent, TransferMode
from app.services.managed_image_progress import ProgressError, read_managed_image_progress

from app.services.deepswap import (
    create_text_to_image_task,
    get_task,
)


logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/image-generation",
    tags=["Image Generation"],
)


# ===========================
# IMAGE CONFIG
# ===========================

STYLE_CONFIG = {

    "realistic": {
        "model": "neoreal-girl2.0",
        "size": "768:1152",
    },


}


ALLOWED_QUANTITIES = {
    1,
    4,
    9,
}


COST_PER_IMAGE = 0.2


# ===========================
# REQUEST
# ===========================

class TextToImageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    prompt: str
    style: str
    quantity: int


class ImageCreationResponse(BaseModel):
    taskId: str


_CREATION_MESSAGES = {
    "image_creation_rejected": "O serviço não aceitou a solicitação de geração de imagem.",
    "image_release_unconfirmed": (
        "Não foi possível confirmar a liberação da reserva. "
        "Não inicie outra geração para substituir esta tentativa."
    ),
    "image_creation_unconfirmed": (
        "Não foi possível confirmar a criação da imagem. A tarefa ou reserva pode existir. "
        "Não inicie outra geração para substituir esta tentativa."
    ),
    "image_invalid_creation_response": "A API não retornou uma tarefa de geração válida.",
    "image_task_link_unconfirmed": (
        "A tarefa foi criada, mas não foi possível confirmar seu vínculo. "
        "Não inicie outra geração para substituir esta tentativa."
    ),
}


def _image_creation_error(status: int, code: str) -> HTTPException:
    return HTTPException(status, {"code": code, "message": _CREATION_MESSAGES[code]})


# ===========================
# COST
# ===========================

def calculate_image_generation_cost(
    quantity: int
) -> float:

    if quantity not in ALLOWED_QUANTITIES:

        raise HTTPException(
            status_code=400,
            detail="Quantidade de imagens inválida."
        )

    return quantity * COST_PER_IMAGE


# ===========================
# RESERVE CREDITS
# ===========================

async def create_reserved_image(user_id, quantity, prompt, model, size):
    cost = calculate_image_generation_cost(quantity)
    # Sem chave do cliente: um retry HTTP completo é uma nova operação.
    try:
        generation = reserve_generation_credits(
            user_id, str(uuid4()), cost, "image-generation", "text-to-image",
            reservation_intent=ImageTransferIntent(quantity).to_document(),
        )
    except ValueError as error:
        if error.args == ("Usuário não encontrado.",):
            raise HTTPException(404, "Usuário não encontrado.") from None
        if error.args == ("Créditos insuficientes.",):
            raise HTTPException(402, "Créditos insuficientes.") from None
        raise HTTPException(400, "Não foi possível reservar créditos para a geração.") from None
    except Exception as error:
        logger.warning("Reserva de imagem não confirmada: errorType=%s", type(error).__name__)
        raise _image_creation_error(500, "image_creation_unconfirmed") from None

    generation_id = generation["generationId"]

    def log_failure(category, status=None):
        # Only server-configured model/size values, never caller or provider text.
        safe_model = model if model in {value["model"] for value in STYLE_CONFIG.values()} else "unknown"
        safe_size = size if size in {value["size"] for value in STYLE_CONFIG.values()} else "unknown"
        logger.warning("Image creation operation=image_creation category=%s http_status=%s model=%s size=%s quantity=%s",
                       category, status, safe_model, safe_size, quantity)

    def release_after_rejection(failure_status: int, provider_status: int | None = None):
        try:
            release_reserved_generation(generation_id)
        except Exception:
            log_failure("release_unconfirmed", provider_status)
            raise _image_creation_error(failure_status, "image_release_unconfirmed") from None

    try:
        task = await create_text_to_image_task(prompt, model, size, quantity)
    except httpx.HTTPStatusError as error:
        # 408 e 5xx não comprovam que o provedor deixou de criar a tarefa.
        if 400 <= error.response.status_code < 500 and error.response.status_code != 408:
            release_after_rejection(503, error.response.status_code)
            log_failure("provider_rejection", error.response.status_code)
            raise _image_creation_error(502, "image_creation_rejected") from None
        log_failure("creation_unconfirmed", error.response.status_code)
        raise _image_creation_error(502, "image_creation_unconfirmed") from None
    except (httpx.RequestError, json.JSONDecodeError) as error:
        category = "timeout" if isinstance(error, httpx.TimeoutException) else (
            "network" if isinstance(error, httpx.RequestError) else "invalid_response")
        log_failure(category)
        raise _image_creation_error(502, "image_creation_unconfirmed") from None
    except asyncio.CancelledError:
        log_failure("cancelled_unconfirmed")
        raise
    except (ValueError, HTTPException) as error:
        # Preserva a política de liberação para validações definitivas dos helpers.
        release_after_rejection(500)
        log_failure("invalid_creation_response")
        status = error.status_code if isinstance(error, HTTPException) else 500
        raise _image_creation_error(status, "image_invalid_creation_response") from None
    except Exception:
        # Não há evidência suficiente para liberar em falhas inesperadas.
        logger.warning("Criação não confirmada; reserva mantida: generationId=%s", generation_id)
        raise _image_creation_error(500, "image_creation_unconfirmed") from None

    task_id = task.get("taskId") if isinstance(task, dict) else None
    if (
        isinstance(task_id, bool)
        or not isinstance(task_id, (str, int))
        or not str(task_id).strip()
        or "/" in str(task_id)
    ):
        release_after_rejection(500)
        log_failure("invalid_creation_response")
        raise _image_creation_error(502, "image_invalid_creation_response") from None

    try:
        try:
            attach_generation_task(generation_id, str(task_id), image_owner=user_id)
        except (Aborted, DeadlineExceeded, ServiceUnavailable):
            logger.warning(
                "Repetindo vínculo após falha transitória: generationId=%s",
                generation_id,
            )
            attach_generation_task(generation_id, str(task_id), image_owner=user_id)
    except Exception:
        # A task já existe: falhar ao persistir o vínculo não autoriza liberação.
        logger.warning(
            "Falha ao vincular task; reserva mantida: generationId=%s",
            generation_id,
        )
        raise _image_creation_error(500, "image_task_link_unconfirmed") from None
    return ImageCreationResponse(taskId=str(task_id))


# ===========================
# CREATE IMAGE
# ===========================

@router.post("/text-to-image", response_model=ImageCreationResponse)
async def create_text_to_image(
    request: TextToImageRequest,
    current_user: Annotated[
        AuthenticatedUser,
        Depends(get_current_user),
    ],
):

    if request.style == "anime":
        raise HTTPException(410, "A geração de imagens Anime está indisponível.")

    prompt = request.prompt.strip()

    if not prompt:

        raise HTTPException(
            status_code=400,
            detail="Prompt obrigatório."
        )


    # -----------------------
    # STYLE / MODEL / SIZE
    # -----------------------

    style_config = STYLE_CONFIG.get(
        request.style
    )

    if not style_config:

        raise HTTPException(
            status_code=400,
            detail="Estilo de imagem inválido."
        )

    model = style_config["model"]
    size = style_config["size"]


    # -----------------------
    # QUANTITY
    # -----------------------

    if request.quantity not in ALLOWED_QUANTITIES:

        raise HTTPException(
            status_code=400,
            detail="Quantidade de imagens inválida."
        )


    return await create_reserved_image(
        current_user.uid,
        request.quantity,
        prompt,
        model,
        size,
    )


# ===========================
# GET TASK
# ===========================

class ImageTaskPendingResponse(BaseModel):
    taskId: str
    taskStatus: Literal["PENDING", "RUNNING", "UNKNOWN"]


class ImageTaskSucceededResponse(BaseModel):
    taskId: str
    taskStatus: Literal["SUCCEEDED"]
    imageUrls: list[str]


class ImageTaskFailure(BaseModel):
    code: Literal["image_no_face_detected", "image_generation_failed"]
    message: str


class ImageTaskFailedResponse(BaseModel):
    taskId: str
    taskStatus: Literal["FAILED"]
    error: ImageTaskFailure


ImageTaskResponse = Annotated[
    ImageTaskPendingResponse | ImageTaskSucceededResponse | ImageTaskFailedResponse,
    Field(discriminator="taskStatus"),
]

_QUERY_ERRORS = {
    "image_task_unavailable": "Não foi possível consultar a tarefa de geração de imagens.",
    "image_task_managed": "Esta tarefa utiliza disponibilização gerenciada.",
    "image_task_incompatible": "Não foi possível identificar a modalidade desta tarefa.",
    "image_invalid_task": "O serviço retornou uma tarefa de geração de imagens inválida.",
    "image_financial_finalization_unconfirmed": (
        "Não foi possível confirmar a finalização financeira. "
        "Consulte novamente a mesma tarefa e não inicie outra geração para substituí-la."
    ),
    "image_results_unavailable": "A API não retornou a imagem gerada.",
    "image_result_url_invalid": "A API retornou uma URL de imagem inválida.",
}


def _image_query_error(status: int, code: str) -> HTTPException:
    return HTTPException(status, {"code": code, "message": _QUERY_ERRORS[code]})


@router.get("/task/{task_id}", response_model=ImageTaskResponse)
async def get_image_generation_task(
    task_id: str,
    current_user: Annotated[AuthenticatedUser, Depends(get_current_user)],
):
    try:
        generation = get_generation_by_task_for_user(task_id, current_user.uid, include_image_intent=True)
    except ValueError:
        raise HTTPException(status_code=404, detail="Geração não encontrada.") from None
    except Exception as error:
        logger.warning("Consulta de vínculo de imagem indisponível: errorType=%s", type(error).__name__)
        raise _image_query_error(500, "image_task_unavailable") from None

    # A biblioteca antiga de imagens não persiste taskId: não há prova de dono.
    # Nunca criar reserva retroativa nem consultar tasks sem vínculo seguro.
    if generation is None or generation.get("type") != "image-generation":
        raise HTTPException(status_code=404, detail="Geração não encontrada.")

    if generation.get("incompatibleImageWork"):
        raise _image_query_error(409, "image_task_incompatible")
    try:
        intent = ImageTransferIntent.from_generation(generation)
    except ValueError:
        raise _image_query_error(409, "image_task_incompatible") from None
    if intent is not None and intent.modality is TransferMode.MANAGED:
        raise _image_query_error(409, "image_task_managed")

    generation_id = generation["generationId"]
    try:
        task = await get_task(task_id)
    except Exception as error:
        logger.warning("Consulta de imagem indisponível: generationId=%s errorType=%s",
                       generation_id, type(error).__name__)
        raise _image_query_error(500, "image_task_unavailable") from None

    if not isinstance(task, dict):
        raise _image_query_error(502, "image_invalid_task")
    if "taskId" in task:
        returned_id = task["taskId"]
        if (isinstance(returned_id, bool) or not isinstance(returned_id, (str, int))
                or str(returned_id) != task_id):
            logger.warning("Identidade de tarefa de imagem inválida: generationId=%s", generation_id)
            raise _image_query_error(502, "image_invalid_task")

    status = task.get("taskStatus")
    try:
        if status == "SUCCEEDED":
            charge_reserved_generation(generation_id)
        elif status == "FAILED":
            release_reserved_generation(generation_id)
    except Exception as error:
        logger.warning("Finalização de imagem não confirmada: generationId=%s errorType=%s",
                       generation_id, type(error).__name__)
        raise _image_query_error(500, "image_financial_finalization_unconfirmed") from None

    if status == "SUCCEEDED":
        # O resultado público e a disponibilidade da mídia não são evidência financeira.
        urls = task.get("imageUrls")
        if not isinstance(urls, list) or not urls:
            raise _image_query_error(502, "image_results_unavailable")
        if any(not isinstance(url, str) for url in urls):
            raise _image_query_error(502, "image_result_url_invalid")
        return ImageTaskSucceededResponse(taskId=task_id, taskStatus="SUCCEEDED", imageUrls=urls)

    if status == "FAILED":
        diagnostic = task.get("errorMsg")
        if isinstance(diagnostic, str) and "no face detected in the input image" in diagnostic.lower():
            failure = ImageTaskFailure(code="image_no_face_detected",
                                       message="Nenhum rosto foi detectado na imagem enviada.")
        else:
            failure = ImageTaskFailure(code="image_generation_failed",
                                       message="Não foi possível concluir a geração de imagens.")
        return ImageTaskFailedResponse(taskId=task_id, taskStatus="FAILED", error=failure)

    if status in ("PENDING", "RUNNING"):
        return ImageTaskPendingResponse(taskId=task_id, taskStatus=status)

    logger.warning("Estado de task desconhecido; reserva mantida: generationId=%s", generation_id)
    return ImageTaskPendingResponse(taskId=task_id, taskStatus="UNKNOWN")


class ManagedImageProgressDTO(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ManagedImageGenerationProgress(ManagedImageProgressDTO):
    status: Literal["PENDING", "RUNNING", "SUCCEEDED", "FAILED", "UNKNOWN"]


class ManagedImagePosition(ManagedImageProgressDTO):
    position: Annotated[int, Field(ge=0)]
    role: Literal["result", "montage"]


class ManagedImageReadyPosition(ManagedImagePosition):
    status: Literal["READY"]
    itemId: str


class ManagedImageUnavailablePosition(ManagedImagePosition):
    status: Literal["UNAVAILABLE"]
    code: Literal["image_result_unavailable"]


class ManagedImageOtherPosition(ManagedImagePosition):
    status: Literal["PENDING", "PROCESSING", "REMOVED"]


ManagedImagePositionProgress = Annotated[
    ManagedImageReadyPosition | ManagedImageUnavailablePosition | ManagedImageOtherPosition,
    Field(discriminator="status"),
]


class ManagedImageTransferProgress(ManagedImageProgressDTO):
    status: Literal["PENDING_MANIFEST", "QUEUED", "PROCESSING", "PARTIAL", "READY", "UNAVAILABLE", "REMOVED"]
    isTerminal: bool
    items: list[ManagedImagePositionProgress]


class ManagedImageTaskProgress(ManagedImageProgressDTO):
    contractVersion: Literal[1]
    taskId: str
    generation: ManagedImageGenerationProgress
    isPaused: bool
    waitReason: Literal["BACKOFF", "RECOVERY"] | None
    transfer: ManagedImageTransferProgress | None


class ManagedImageProgressErrorDetail(ManagedImageProgressDTO):
    code: Literal[
        "image_progress_invalid_task_id", "image_progress_not_found", "image_progress_incompatible_mode",
        "image_progress_incompatible_version", "image_progress_inconsistent", "image_progress_unavailable",
    ]
    message: str


class ManagedImageProgressError(ManagedImageProgressDTO):
    detail: ManagedImageProgressErrorDetail


_PROGRESS_ERRORS = {
    "invalid_task_id": (400, "Identificador da tarefa de imagem inválido."),
    "not_found": (404, "Tarefa de imagem não encontrada."),
    "incompatible_mode": (409, "A modalidade da tarefa não é compatível com esta consulta."),
    "incompatible_version": (409, "A versão da tarefa não é compatível com esta consulta."),
    "inconsistent": (409, "Não foi possível confirmar a consistência do progresso da tarefa."),
    "unavailable": (503, "Não foi possível consultar o progresso. Tente novamente em instantes."),
}
_PROGRESS_HEADERS = {"Cache-Control": "private, no-store", "Vary": "Authorization"}


def _image_progress_error(code: str) -> HTTPException:
    status, message = _PROGRESS_ERRORS[code]
    headers = {**_PROGRESS_HEADERS, "Retry-After": "5"} if status == 503 else _PROGRESS_HEADERS
    return HTTPException(status, {"code": f"image_progress_{code}", "message": message}, headers=headers)


@router.get(
    "/v1/tasks/{task_id}",
    response_model=ManagedImageTaskProgress,
    responses={
        400: {"model": ManagedImageProgressError, "description": "Identificador inválido"},
        401: {"description": "Autenticação obrigatória"},
        404: {"model": ManagedImageProgressError, "description": "Tarefa indisponível para o titular"},
        409: {"model": ManagedImageProgressError, "description": "Incompatibilidade ou inconsistência"},
        503: {"model": ManagedImageProgressError, "description": "Consulta temporariamente indisponível"},
    },
)
def get_managed_image_progress(
    task_id: str,
    response: Response,
    current_user: Annotated[AuthenticatedUser, Depends(get_current_user)],
) -> ManagedImageTaskProgress:
    try:
        progress = ManagedImageTaskProgress.model_validate(read_managed_image_progress(current_user.uid, task_id))
    except ProgressError as error:
        raise _image_progress_error(error.code) from None
    except ValidationError:
        raise _image_progress_error("inconsistent") from None
    except Exception as error:
        logger.warning("Consulta de progresso indisponível: errorType=%s", type(error).__name__)
        raise _image_progress_error("unavailable") from None
    response.headers.update(_PROGRESS_HEADERS)
    return progress
