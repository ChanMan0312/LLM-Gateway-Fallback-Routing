"""Only LLM endpoints are exposed. Anything else on this server returns 404."""
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

router = APIRouter()


@router.post("/v1/chat/completions")
async def openai_chat(request: Request):
    return await request.app.state.proxy.handle(request, "openai")


@router.post("/v1/embeddings")
async def openai_embeddings(request: Request):
    return await request.app.state.proxy.handle(request, "openai")


@router.post("/v1/messages")
async def anthropic_messages(request: Request):
    return await request.app.state.proxy.handle(request, "anthropic")

# ---- Google Gemini ------------------------------------------------------------------------------------------------
# The model is part of the URL: /v1beta/models/gemini-...:generateContent. Only the two text-generation methods are
# metered; other methods (embeddings, countTokens, the Interactions and Live APIs, tuned models) are not supported.
GEMINI_METHODS = {"generateContent", "streamGenerateContent"}


@router.post("/{version}/models/{model_action}")
async def gemini_generate(version: str, model_action: str, request: Request):
    if version not in ("v1", "v1beta") or model_action.rpartition(":")[2] not in GEMINI_METHODS:
        return JSONResponse({"error": {"code": 404, "status": "NOT_FOUND", "message":
                             f"'{model_action}' is not supported by this gateway. Supported: {', '.join(sorted(GEMINI_METHODS))}."}},
                            status_code=404)
    return await request.app.state.proxy.handle(request, "gemini")
