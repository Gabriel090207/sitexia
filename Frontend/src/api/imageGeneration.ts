import api from "./api";

export type ImageCreationResponse = { taskId: string };


export async function createTextToImage(
    prompt: string,
    style: string,
    quantity: number
) {
    const response = await api.post<ImageCreationResponse>(
        "/image-generation/text-to-image",
        {
            prompt,
            style,
            quantity,
        }
    );
    return response.data;
}


export type ImageTaskResponse =
    | { taskId: string; taskStatus: "PENDING" | "RUNNING" | "UNKNOWN" }
    | { taskId: string; taskStatus: "SUCCEEDED"; imageUrls: string[] }
    | {
        taskId: string;
        taskStatus: "FAILED";
        error: { code: "image_no_face_detected" | "image_generation_failed"; message: string };
    };

// Accept the previous failure shape while older API instances are still serving.
type LegacyImageTaskFailure = { taskStatus: "FAILED"; error?: undefined; errorMsg?: unknown };

export async function getImageTask(
    taskId: string
) {
    const response = await api.get<ImageTaskResponse | LegacyImageTaskFailure>(
        `/image-generation/task/${taskId}`
    );
    return response.data;
}
