"""Authenticated short-lived access to saved result media; no proxy or tasks."""
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field

from app.dependencies.auth import AuthenticatedUser, get_current_user
from app.services.image_access import (
    MAX_BATCH_ITEMS, ImageAccess, ImageAccessCode, ImageAccessError, ImageAccessFailure,
    create_image_access, create_image_access_batch,
)
from app.services.media_deletion import DeletionState, ManagedMediaDeletion
from app.services.media_transfer_threads import drained_thread
from app.services.video_access import create_video_access

router = APIRouter(prefix="/media", tags=["media"])


class VideoAccessResponse(BaseModel):
    url: str
    expiresAt: datetime
    expiresInSeconds: int
    mediaType: Literal["video"]
    contentType: str
    origin: Literal["face-swap", "video-generation"]


@router.post("/{item_id}/video-access", response_model=VideoAccessResponse)
def request_video_access(item_id: str, response: Response,
                         current_user: Annotated[AuthenticatedUser, Depends(get_current_user)]):
    result = create_video_access(current_user.uid, item_id)
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Pragma"] = "no-cache"
    return result


@router.delete("/{item_id}", status_code=204, responses={202: {}, 409: {}})
async def delete_managed_media(item_id: str, current_user: Annotated[AuthenticatedUser, Depends(get_current_user)]):
    service = ManagedMediaDeletion.from_runtime()
    state = await drained_thread(service.delete, current_user.uid, item_id)
    headers = {"Cache-Control": "private, no-store"}
    if state is DeletionState.COMPLETED:
        return Response(status_code=204, headers=headers)
    conflict = state is DeletionState.CONFLICT
    return JSONResponse(
        {"logicalDeletion": "completed", "physicalDeletion": "conflict" if conflict else "pending"},
        status_code=409 if conflict else 202, headers=headers,
    )


_IMAGE_ACCESS_HEADERS = {"Cache-Control": "private, no-store", "Vary": "Authorization"}
_IMAGE_ACCESS_MESSAGES = {
    "image_access_invalid_item_id": "Identificador de item inválido.",
    "image_access_invalid_batch": "A solicitação deve conter de 1 a 10 identificadores de itens válidos.",
    "image_access_not_found": "Imagem não encontrada.",
    "image_access_inconsistent": "Não foi possível confirmar a referência da imagem.",
    "image_access_unavailable": "Não foi possível preparar o acesso à imagem. Tente novamente em instantes.",
}


def _access_error(status_code: int, code: ImageAccessCode) -> HTTPException:
    return HTTPException(status_code, {"code": code, "message": _IMAGE_ACCESS_MESSAGES[code]})


class _PrivateImageAccessRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def private_response(request: Request) -> Response:
            try:
                response = await handle(request)
            except RequestValidationError:
                error = _access_error(400, ImageAccessCode.INVALID_BATCH)
                raise HTTPException(error.status_code, error.detail, headers=_IMAGE_ACCESS_HEADERS) from None
            except HTTPException as error:
                headers = {**(error.headers or {}), **_IMAGE_ACCESS_HEADERS}
                if error.status_code == 503:
                    headers["Retry-After"] = "5"
                raise HTTPException(error.status_code, error.detail, headers=headers) from None
            response.headers.update(_IMAGE_ACCESS_HEADERS)
            return response

        return private_response


images = APIRouter(route_class=_PrivateImageAccessRoute)


class ImageAccessResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    itemId: str
    url: str
    expiresAt: datetime
    mimeType: str

    @classmethod
    def from_access(cls, value: ImageAccess):
        return cls(itemId=value.item_id, url=value.url, expiresAt=value.expires_at, mimeType=value.mime_type)


class BatchImageAccessRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    itemIds: Annotated[
        list[Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")]],
        Field(min_length=1, max_length=MAX_BATCH_ITEMS),
    ]


class BatchImageAvailable(ImageAccessResponse):
    status: Literal["AVAILABLE"] = "AVAILABLE"


class BatchImageUnavailable(BaseModel):
    model_config = ConfigDict(extra="forbid")

    itemId: str
    status: Literal["UNAVAILABLE"] = "UNAVAILABLE"
    code: ImageAccessCode


BatchImageAccessItem = Annotated[BatchImageAvailable | BatchImageUnavailable, Field(discriminator="status")]


class BatchImageAccessResponse(BaseModel):
    items: list[BatchImageAccessItem]


@images.post("/{item_id}/image-access", response_model=ImageAccessResponse)
def request_image_access(item_id: str, current_user: Annotated[AuthenticatedUser, Depends(get_current_user)]):
    try:
        return ImageAccessResponse.from_access(create_image_access(current_user.uid, item_id))
    except ImageAccessError as error:
        raise _access_error(error.status_code, error.code) from None


@images.post("/image-access/batch", response_model=BatchImageAccessResponse)
def request_batch_image_access(
    request: BatchImageAccessRequest, current_user: Annotated[AuthenticatedUser, Depends(get_current_user)],
):
    try:
        accesses = create_image_access_batch(current_user.uid, request.itemIds)
    except ImageAccessError as error:
        raise _access_error(error.status_code, error.code) from None
    return BatchImageAccessResponse(items=[
        BatchImageUnavailable(itemId=value.item_id, code=value.code)
        if isinstance(value, ImageAccessFailure) else BatchImageAvailable.from_access(value)
        for value in accesses
    ])


router.include_router(images)
