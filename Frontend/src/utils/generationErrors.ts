import { isAxiosError } from "axios";

const networkMessage =
    "Não foi possível conectar ao serviço. Verifique sua conexão e tente novamente.";
const timeoutMessage =
    "A geração demorou mais do que o esperado. Tente novamente.";

export const imageGenerationFallback = "Não foi possível gerar a imagem. Tente novamente.";

const noFaceMessage = "Nenhum rosto foi detectado na imagem enviada.";

// Compatibilidade com diagnósticos ainda presentes no contrato de geração.
const knownExternalErrors = [
    {
        fragment: "no face detected in the input image",
        publicMessage: noFaceMessage,
    },
] as const;

function getKnownExternalMessage(message: unknown): string | undefined {
    if (typeof message !== "string") {
        return undefined;
    }
    const normalizedMessage = message.toLowerCase();
    return knownExternalErrors.find((rule) =>
        normalizedMessage.includes(rule.fragment)
    )?.publicMessage;
}

const httpMessages: Readonly<Record<number, string>> = {
    400: "Os dados enviados para a geração são inválidos. Verifique as informações e tente novamente.",
    401: "Sua sessão expirou. Entre novamente para continuar.",
    402: "Você não possui créditos suficientes para realizar esta geração.",
    403: "Você não tem permissão para realizar esta operação.",
    404: "Não foi possível encontrar o recurso necessário para a geração.",
    422: "Os dados enviados para a geração são inválidos. Verifique as informações e tente novamente.",
    429: "Muitas solicitações foram realizadas. Aguarde um momento e tente novamente.",
    500: "Não foi possível concluir a geração devido a um erro interno. Tente novamente.",
    502: "O serviço de geração está temporariamente indisponível. Tente novamente em alguns instantes.",
    503: "O serviço de geração está temporariamente indisponível. Tente novamente em alguns instantes.",
};

// Somente textos exatos controlados pela aplicação podem ser reutilizados.
const safeDetails = new Set([
    "O provedor não aceitou a solicitação de geração de imagem.",
    "O provedor não aceitou a solicitação, mas não foi possível confirmar a liberação da reserva. Não inicie outra geração para substituir esta tentativa.",
    "Não foi possível confirmar a criação da imagem. A tarefa ou reserva pode existir. Não inicie outra geração para substituir esta tentativa.",
    "Duração inválida.",
    "Quantidade de imagens inválida.",
    "Prompt obrigatório.",
    "Estilo de imagem inválido.",
    "Usuário não encontrado.",
    "Duração do vídeo inválida.",
    "Tipo de mídia inválido.",
]);

const detailTranslations = new Map([
    ["Credencial de autenticação inválida.", httpMessages[401]],
    ["Créditos insuficientes.", httpMessages[402]],
]);

const safeLocalMessages = new Set([
    noFaceMessage,
    imageGenerationFallback,
    "A geração do vídeo falhou.",
    "A geração da imagem falhou.",
    "Não foi possível baixar o vídeo gerado.",
    "Não foi possível baixar a imagem gerada.",
    "A geração terminou sem retornar o vídeo.",
    "A API não retornou a imagem gerada.",
    "Não foi possível identificar a duração do vídeo.",
]);

const imageCreationMessages = new Map([
    ["image_creation_rejected", "O serviço não aceitou a solicitação de geração de imagem."],
    ["image_release_unconfirmed", "Não foi possível confirmar a liberação da reserva. Não inicie outra geração para substituir esta tentativa."],
    ["image_creation_unconfirmed", "Não foi possível confirmar a criação da imagem. A tarefa ou reserva pode existir. Não inicie outra geração para substituir esta tentativa."],
    ["image_invalid_creation_response", "A API não retornou uma tarefa de geração válida."],
    ["image_task_link_unconfirmed", "A tarefa foi criada, mas não foi possível confirmar seu vínculo. Não inicie outra geração para substituir esta tentativa."],
]);

export function getImageCreationErrorMessage(error: unknown): string {
    const data = isAxiosError<unknown>(error) ? error.response?.data : undefined;
    const detail = data && typeof data === "object" && "detail" in data ? data.detail : undefined;
    if (detail && typeof detail === "object" && "code" in detail && typeof detail.code === "string") {
        const message = imageCreationMessages.get(detail.code);
        if (message) return message;
    }
    return getGenerationErrorMessage(error, imageGenerationFallback);
}

const videoCreationMessages = new Map([
    ["video_creation_rejected", "O serviço não aceitou a solicitação de geração de vídeo."],
    ["video_release_unconfirmed", "Não foi possível confirmar a liberação da reserva. Não inicie outra geração para substituir esta tentativa."],
    ["video_creation_unconfirmed", "Não foi possível confirmar a criação do vídeo. A tarefa ou reserva pode existir. Não inicie outra geração para substituir esta tentativa."],
    ["video_invalid_creation_response", "A API não retornou uma tarefa de geração válida."],
    ["video_task_link_unconfirmed", "A tarefa de vídeo foi criada, mas não foi possível confirmar seu vínculo. Não inicie outra geração para substituir esta tentativa."],
]);

const legacyVideoCreationMessages = new Map([
    ["Não foi possível confirmar a geração de vídeo.", "video_creation_unconfirmed"],
    ["O provedor não aceitou a solicitação de geração de vídeo.", "video_creation_rejected"],
    ["O provedor não aceitou a solicitação de extensão de vídeo.", "video_creation_rejected"],
    ["O provedor rejeitou a extensão, mas não foi possível confirmar a liberação da reserva. Não repita a operação automaticamente.", "video_release_unconfirmed"],
    ["Não foi possível confirmar a extensão de vídeo. A reserva pode continuar ativa. Não inicie outra extensão para substituir esta tentativa.", "video_creation_unconfirmed"],
    ["Não foi possível confirmar a operação de extensão. A tarefa ou reserva pode existir. Não inicie outra extensão para substituir esta tentativa.", "video_creation_unconfirmed"],
    ["A API não retornou uma tarefa de geração válida.", "video_invalid_creation_response"],
]);

export function getVideoCreationErrorMessage(error: unknown): string {
    const axiosError = isAxiosError<unknown>(error) ? error : undefined;
    const data = axiosError?.response?.data;
    const detail = data && typeof data === "object" && "detail" in data ? data.detail : undefined;
    const code = typeof detail === "string" ? legacyVideoCreationMessages.get(detail)
        : detail && typeof detail === "object" && "code" in detail ? detail.code : undefined;
    if (typeof code === "string") {
        const message = videoCreationMessages.get(code);
        if (message) return message;
    }
    if (axiosError && !axiosError.response) {
        if (axiosError.code === "ECONNABORTED" || axiosError.code === "ETIMEDOUT") {
            return "A solicitação demorou além do esperado. A tarefa pode ter sido criada. Não inicie outra geração para substituir esta tentativa.";
        }
        if (axiosError.code === "ERR_NETWORK" || axiosError.message === "Network Error") {
            return "A conexão falhou antes da confirmação. A tarefa pode ter sido criada. Não inicie outra geração para substituir esta tentativa.";
        }
    }
    return getGenerationErrorMessage(error, "Não foi possível gerar o vídeo. Tente novamente.");
}

export function getVideoTaskFailureMessage(code: unknown, legacyMessage: unknown): string {
    if (code === "video_generation_failed" || (code === undefined &&
        (!legacyMessage || legacyMessage === "A geração do vídeo falhou."))) {
        return "A geração do vídeo falhou.";
    }
    return "Não foi possível gerar o vídeo. Tente novamente.";
}

const videoTaskQueryMessages = new Map([
    ["video_task_unavailable", "Não foi possível consultar a tarefa de vídeo."],
    ["video_invalid_task", "O serviço retornou uma tarefa de vídeo inválida."],
    ["financial_finalization_unconfirmed", "Não foi possível confirmar a finalização financeira da geração de vídeo. Não inicie outra geração para substituir esta tentativa."],
    ["video_results_unavailable", "A geração terminou sem retornar o vídeo."],
]);

export function getVideoTaskQueryErrorMessage(error: unknown): string | undefined {
    const response = isAxiosError<unknown>(error) ? error.response : undefined;
    if (response?.status === 404) return undefined;
    const data = response?.data;
    const detail = data && typeof data === "object" && "detail" in data ? data.detail : undefined;
    if (detail && typeof detail === "object" && "code" in detail && typeof detail.code === "string") {
        return videoTaskQueryMessages.get(detail.code);
    }
    return undefined;
}

export function getImageTaskFailureMessage(message: unknown): string {
    return getKnownExternalMessage(message)
        ?? (typeof message === "string" && safeLocalMessages.has(message)
            ? message
            : message ? imageGenerationFallback : "A geração da imagem falhou.");
}

export function getImageTaskFailureCodeMessage(code: unknown): string {
    return code === "image_no_face_detected"
        ? noFaceMessage
        : "Não foi possível concluir a geração de imagens.";
}

const imageTaskQueryMessages = new Map([
    ["image_task_unavailable", "Não foi possível consultar a tarefa de geração de imagens."],
    ["image_invalid_task", "O serviço retornou uma tarefa de geração de imagens inválida."],
    ["image_financial_finalization_unconfirmed", "Não foi possível confirmar a finalização financeira. Consulte novamente a mesma tarefa e não inicie outra geração para substituí-la."],
    ["image_results_unavailable", "A API não retornou a imagem gerada."],
    ["image_result_url_invalid", "A API retornou uma URL de imagem inválida."],
]);

export function getImageTaskQueryErrorMessage(error: unknown): string | undefined {
    const data = isAxiosError<unknown>(error) ? error.response?.data : undefined;
    const detail = data && typeof data === "object" && "detail" in data ? data.detail : undefined;
    if (detail && typeof detail === "object" && "code" in detail && typeof detail.code === "string") {
        return imageTaskQueryMessages.get(detail.code);
    }
    return undefined;
}

export function getGenerationErrorMessage(
    error: unknown,
    fallback: string
): string {
    if (error instanceof Error) {
        const knownMessage = getKnownExternalMessage(error.message);
        if (knownMessage) {
            return knownMessage;
        }
    }

    const axiosError = isAxiosError<unknown>(error) ? error : undefined;
    const data = axiosError?.response?.data;
    const detail =
        typeof data === "object" && data !== null && "detail" in data
            ? data.detail
            : undefined;
    const knownDetail = getKnownExternalMessage(detail);
    if (knownDetail) {
        return knownDetail;
    }
    if (typeof detail === "string") {
        const translatedDetail = detailTranslations.get(detail);
        if (translatedDetail) {
            return translatedDetail;
        }
        if (safeDetails.has(detail)) {
            return detail;
        }
    }

    const code =
        typeof error === "object" && error !== null && "code" in error
            ? error.code
            : undefined;
    if (code === "ECONNABORTED" || code === "ETIMEDOUT") {
        return timeoutMessage;
    }
    if (
        code === "ERR_NETWORK" ||
        code === "auth/network-request-failed" ||
        axiosError?.message === "Network Error"
    ) {
        return networkMessage;
    }
    if (error instanceof Error) {
        if (error.name === "TimeoutError") {
            return timeoutMessage;
        }
        if (
            error instanceof TypeError &&
            ["Failed to fetch", "NetworkError when attempting to fetch resource.", "Load failed"]
                .includes(error.message)
        ) {
            return networkMessage;
        }
    }

    const status = axiosError?.response?.status;
    if (status !== undefined && httpMessages[status]) {
        return httpMessages[status];
    }

    if (error instanceof Error) {
        if (error.message === "Usuário não autenticado.") {
            return "Entre na sua conta para continuar.";
        }
        if (safeLocalMessages.has(error.message)) {
            return error.message;
        }
    }

    return fallback;
}
