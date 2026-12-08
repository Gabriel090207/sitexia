import json
import logging
from typing import Annotated, Literal, get_args
from urllib.parse import urlsplit

import httpx

from fastapi import APIRouter
from fastapi import Depends, HTTPException, Header

from pydantic import BaseModel, ConfigDict

from app.dependencies.auth import AuthenticatedUser, get_current_user
from app.services.face_swap_submission import submit_face_swap, finalize_linked_task, prepare_original_url
from app.services.face_swap_tasks import normalize_swap_id, require_task_owner
from app.services.face_swap_materials import (
    normalize_material_id,
    register_material_owner,
    require_material_owner,
)

from app.services.deepswap import (
    create_material,
    get_material,
    create_task,
    get as get_deep_response,
)


router = APIRouter(
    prefix="/swap",
    tags=["Face Swap"],
)


class CreateMaterialRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    image_url: str


class CreateSwapTaskRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    material_id: str
    source_face_id: str
    target_face_url: str
    media_type: Literal["image", "gif", "video"] | None = None
    video_duration: float | None = None


class ResolveTaskRequest(BaseModel):
    task_id: str


MaterialStatus = Literal["PENDING", "RUNNING", "SUCCEEDED", "FAILED", "UNKNOWN"]
_MATERIAL_STATES = frozenset(get_args(MaterialStatus))


class MaterialCreatedResponse(BaseModel):
    materialId: str


class MaterialFaceResponse(BaseModel):
    id: str


class MaterialStatusResponse(BaseModel):
    materialId: str
    status: MaterialStatus
    faces: list[MaterialFaceResponse] | None = None


class SwapTaskSubmittedResponse(BaseModel):
    taskId: str
    taskStatus: Literal["PENDING", "SUCCEEDED", "FAILED"]
    generationId: str


@router.post("/material", response_model=MaterialCreatedResponse)
async def create_swap_material(
    request: CreateMaterialRequest,
    current_user: Annotated[
        AuthenticatedUser,
        Depends(get_current_user),
    ],
):

    signed_url = prepare_original_url(current_user.uid, request.image_url)
    try:
        material = await create_material(signed_url)
    except (httpx.HTTPError, ValueError):
        raise HTTPException(502, "Não foi possível criar o material para o Face Swap.") from None
    try:
        material_id = normalize_material_id(
            material.get("materialId") if isinstance(material, dict) else None
        )
    except ValueError:
        logging.getLogger(__name__).warning("Deep returned material without valid ID: uid=%s", current_user.uid)
        raise HTTPException(502, "O serviço de análise retornou um material inválido.") from None
    try:
        register_material_owner(material_id, current_user.uid)
    except HTTPException:
        logging.getLogger(__name__).warning(
            "Material ownership not saved; investigate orphan: materialId=%s uid=%s",
            material_id, current_user.uid,
        )
        raise
    return MaterialCreatedResponse(materialId=material_id)


async def _load_owned_material(material_id: str, uid: str) -> dict:
    try:
        material_id = normalize_material_id(material_id)
    except ValueError:
        raise HTTPException(404, "Material não encontrado.") from None
    require_material_owner(material_id, uid)
    try:
        material = await get_material(material_id)
        returned_id = normalize_material_id(
            material.get("materialId") if isinstance(material, dict) else None
        )
    except (httpx.HTTPError, json.JSONDecodeError, ValueError):
        raise HTTPException(502, "Não foi possível consultar o material do Face Swap.") from None
    if returned_id != material_id:
        raise HTTPException(502, "O serviço de análise retornou um material inválido.")
    return material


@router.get("/material/{material_id}", response_model=MaterialStatusResponse, response_model_exclude_none=True)
async def get_swap_material(
    material_id: str,
    current_user: Annotated[AuthenticatedUser, Depends(get_current_user)],
):
    material = await _load_owned_material(material_id, current_user.uid)
    material_id = normalize_material_id(material["materialId"])
    status = material.get("status")
    if not isinstance(status, str) or status not in _MATERIAL_STATES:
        raise HTTPException(502, {"code": "face_swap_invalid_material_status",
                                  "message": "O serviço retornou um estado inesperado durante a análise do material."})
    if status != "SUCCEEDED":
        return MaterialStatusResponse(materialId=material_id, status=status)

    raw_faces = material.get("faces")
    if not isinstance(raw_faces, list):
        raise HTTPException(502, {"code": "face_swap_invalid_faces",
                                  "message": "O serviço retornou dados de rostos inválidos."})
    faces = []
    for face in raw_faces:
        if not isinstance(face, dict) or not isinstance(face.get("id"), str):
            continue
        try:
            face_id = normalize_swap_id(face.get("id"))
        except ValueError:
            continue
        faces.append(MaterialFaceResponse(id=face_id))
    if raw_faces and not faces:
        raise HTTPException(502, {"code": "face_swap_no_valid_face",
                                  "message": "O serviço não retornou nenhum rosto válido para a substituição."})
    return MaterialStatusResponse(materialId=material_id, status=status, faces=faces)


@router.post("/task", response_model=SwapTaskSubmittedResponse)
async def create_swap_task(
    request: CreateSwapTaskRequest,
    current_user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1,
                                         max_length=128, pattern=r"^[A-Za-z0-9_-]+$")],
):
    try:
        material_id = normalize_material_id(request.material_id)
        source_face_id = normalize_swap_id(request.source_face_id)
    except ValueError:
        raise HTTPException(400, "Identificador de material ou rosto inválido.") from None
    # Ownership is checked on replays too; provider metadata is only fetched for
    # a new intent. Client media_type/video_duration never determine the price.
    require_material_owner(material_id, current_user.uid)
    submitted = await submit_face_swap(
        current_user.uid, idempotency_key, material_id, source_face_id,
        request.target_face_url,
        lambda identifier: _load_owned_material(identifier, current_user.uid), create_task,
    )
    return SwapTaskSubmittedResponse(
        taskId=submitted["taskId"],
        taskStatus=submitted["taskStatus"],
        generationId=submitted["generationId"],
    )


TaskStatus = Literal["PENDING", "RUNNING", "SUCCEEDED", "FAILED", "UNKNOWN"]
ResultMediaKind = Literal["image", "video", "unknown"]


class SwapTaskStatusResponse(BaseModel):
    taskId: str
    taskStatus: TaskStatus


class SwapResultMediaResponse(BaseModel):
    url: str
    kind: ResultMediaKind


class SwapResultResponse(BaseModel):
    taskId: str
    status: Literal["SUCCEEDED"]
    media: SwapResultMediaResponse


@router.get("/task/{task_id}", response_model=SwapTaskStatusResponse)
async def get_swap_task(
    task_id: str,
    current_user: Annotated[AuthenticatedUser, Depends(get_current_user)],
):
    try:
        task_id = normalize_swap_id(task_id)
    except ValueError:
        raise HTTPException(404, "Tarefa não encontrada.") from None
    require_task_owner(task_id, current_user.uid)
    financial = await finalize_linked_task(current_user.uid, task_id)
    try:
        task = await get_deep_response(f"/openapi/v1/tasks/{task_id}", log_response=False)
        returned_id = normalize_swap_id(task.get("taskId") if isinstance(task, dict) else None)
    except (httpx.HTTPError, json.JSONDecodeError, ValueError):
        raise HTTPException(502, {"code": "face_swap_task_unavailable",
                                  "message": "Não foi possível consultar a tarefa do Face Swap."}) from None
    if returned_id != task_id:
        raise HTTPException(502, {"code": "face_swap_invalid_task",
                                  "message": "O serviço retornou uma tarefa inválida para o Face Swap."})
    status = (financial["status"] if financial is not None and financial.get("creditStatus") in ("charged", "released")
              else task.get("taskStatus"))
    if not isinstance(status, str) or status not in get_args(TaskStatus):
        raise HTTPException(502, {"code": "face_swap_invalid_task",
                                  "message": "O serviço retornou uma tarefa inválida para o Face Swap."})
    return SwapTaskStatusResponse(taskId=task_id, taskStatus=status)


@router.post("/result", response_model=SwapResultResponse)
async def get_swap_result(
    request: ResolveTaskRequest,
    current_user: Annotated[AuthenticatedUser, Depends(get_current_user)],
):

    try:
        task_id = normalize_swap_id(request.task_id)
    except ValueError:
        raise HTTPException(404, "Tarefa não encontrada.") from None
    require_task_owner(task_id, current_user.uid)
    financial = await finalize_linked_task(current_user.uid, task_id, reuse_terminal=True)

    try:
        task = await get_deep_response(
            f"/openapi/v1/tasks/{task_id}",
            log_response=False,
        )
    except (httpx.HTTPError, json.JSONDecodeError):
        # Não repassar respostas/URLs do provedor em erros ou logs.
        raise HTTPException(
            status_code=502,
            detail={"code": "face_swap_result_unavailable",
                    "message": "Não foi possível consultar o resultado do Face Swap."},
        ) from None

    if not isinstance(task, dict):
        raise HTTPException(status_code=502, detail="O serviço retornou uma resposta inválida para o Face Swap.")

    if "taskId" in task:
        try:
            returned_id = normalize_swap_id(task["taskId"])
        except ValueError:
            raise HTTPException(502, {"code": "face_swap_invalid_task",
                                  "message": "O serviço retornou uma tarefa inválida para o Face Swap."}) from None
        if returned_id != task_id:
            raise HTTPException(502, {"code": "face_swap_invalid_task",
                                  "message": "O serviço retornou uma tarefa inválida para o Face Swap."})

    status = (financial["status"] if financial is not None and financial.get("creditStatus") in ("charged", "released")
              else task.get("taskStatus"))
    if status in ("PENDING", "RUNNING"):
        raise HTTPException(status_code=409, detail="O Face Swap ainda está em processamento.")
    if status == "FAILED":
        raise HTTPException(status_code=422, detail="O processamento do Face Swap falhou.")
    if status != "SUCCEEDED":
        raise HTTPException(status_code=502, detail="O serviço retornou um estado inválido para a tarefa do Face Swap.")

    # A committed charge is financial evidence, not proof that a conflicting
    # provider response contains an available result. GET retains the existing
    # durable observation of terminal conflicts; this route fails closed.
    if financial is not None and task.get("taskStatus") != "SUCCEEDED":
        raise HTTPException(502, "Estado do resultado incompatível com a operação confirmada.")

    candidates: list[tuple[object, ResultMediaKind]] = [(task.get("videoUrl"), "video")]
    image_urls = task.get("imageUrls")
    if isinstance(image_urls, list):
        candidates.extend((url, "image") for url in image_urls)

    for candidate, kind in candidates:
        if not isinstance(candidate, str) or not candidate or any(char.isspace() for char in candidate):
            continue
        try:
            url = urlsplit(candidate)
            host = url.hostname
            url.port  # Rejeitar portas malformadas.
        except ValueError:
            continue
        if url.scheme in ("http", "https") and host:
            return SwapResultResponse(
                taskId=task_id,
                status="SUCCEEDED",
                media=SwapResultMediaResponse(url=candidate, kind=kind),
            )

    raise HTTPException(status_code=502, detail="A tarefa foi concluída, mas o arquivo do Face Swap está indisponível.")
