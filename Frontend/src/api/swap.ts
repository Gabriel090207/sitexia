import api from "./api";

export type MaterialCreated = { materialId: string };
export type MaterialAnalysis = {
    materialId: string;
    status: "PENDING" | "RUNNING" | "SUCCEEDED" | "FAILED" | "UNKNOWN";
    faces?: { id: string }[];
};
export type SwapTaskSubmitted = {
    taskId: string;
    taskStatus: "PENDING" | "SUCCEEDED" | "FAILED";
    generationId: string;
};

export type SwapTaskStatus = {
    taskId: string;
    taskStatus: SwapTaskSubmitted["taskStatus"] | "RUNNING" | "UNKNOWN";
};
export type SwapResult = {
    taskId: string;
    status: "SUCCEEDED";
    media: { url: string; kind: "image" | "video" | "unknown" };
};

export async function createMaterial(
    imageUrl: string
) {
    const { data } = await api.post<MaterialCreated>(
        "/swap/material",
        {
            image_url: imageUrl
        }
    );

    return data;
}

export async function createSwapTask(
    materialId: string,
    sourceFaceId: string,
    targetFaceUrl: string,
    mediaType: "image" | "gif" | "video",
    videoDuration: number | null,
    idempotencyKey: string
) {
    const { data } = await api.post<SwapTaskSubmitted>(
        "/swap/task",
        {
            material_id: materialId,
            source_face_id: sourceFaceId,
            target_face_url: targetFaceUrl,
            media_type: mediaType,
            video_duration: videoDuration
        },
        { headers: { "Idempotency-Key": idempotencyKey } }
    );

    return data;
}

export async function getMaterial(
    materialId: string
) {
    const { data } = await api.get<MaterialAnalysis>(
        `/swap/material/${materialId}`
    );

    return data;
}

export async function getSwapTask(
    taskId: string,
    signal?: AbortSignal
) {
    const { data } = await api.get<SwapTaskStatus>(
        `/swap/task/${taskId}`,
        { signal }
    );

    return data;
}

export async function getSwapResult(
    taskId: string,
    signal?: AbortSignal
) {
    const { data } = await api.post<SwapResult>(
        "/swap/result",
        {
            task_id: taskId
        },
        { signal }
    );

    return data;
}
