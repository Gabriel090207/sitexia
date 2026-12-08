import api from "./api";

export type VideoCreationResponse = { taskId: string };


export async function createImageToVideo(
    imageUrl: string,
    prompt: string,
    duration: number
) {
    const response = await api.post<VideoCreationResponse>(
        "/video-generation/image-to-video",
        {
            image_url: imageUrl,
            prompt,
            duration,
        }
    );
    return response.data;
}


export type VideoTaskResponse =
    | { taskId: string; taskStatus: "PENDING" | "RUNNING" | "UNKNOWN" }
    | { taskId: string; taskStatus: "SUCCEEDED"; videoUrl: string }
    | {
        taskId: string;
        taskStatus: "FAILED";
        error: { code: "video_generation_failed"; message: string };
    };

type LegacyVideoTaskFailure = { taskStatus: "FAILED"; error?: undefined; errorMsg?: unknown };

export async function getVideoTask(
    taskId: string
) {
    const response = await api.get<VideoTaskResponse | LegacyVideoTaskFailure>(
        `/video-generation/task/${taskId}`
    );
    return response.data;
}


export async function createVideoExtend(
    sourceTaskId: string,
    prompt: string,
    duration: number
) {
    const response = await api.post<VideoCreationResponse>(
        "/video-generation/extend",
        {
            source_task_id: sourceTaskId,
            prompt,
            duration,
        }
    );
    return response.data;
}


export async function createReferenceToVideo(
    referenceUrl: string,
    prompt: string,
    duration: number
) {
    const response = await api.post(
        "/video-generation/reference-to-video",
        {
            reference_url: referenceUrl,
            prompt,
            duration,
        }
    );
    return response.data;
}


export async function createTextToVideo(
    prompt: string,
    duration: number
) {
    const response = await api.post<VideoCreationResponse>(
        "/video-generation/text-to-video",
        {
            prompt,
            duration,
        }
    );
    return response.data;
}
