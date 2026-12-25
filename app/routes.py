"""Only LLM endpoints are exposed. Anything else on this server returns 404."""
from fastapi import APIRouter, Request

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


@router.post("/v1beta/models/gemini-3.8-flash:generateContent")
async def gemini_messages(request: Request):
    return await request.app.state.proxy.handle(request, "gemini")
