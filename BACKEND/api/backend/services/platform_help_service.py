"""
Service for answering platform usage questions using ProactiveAI documentation context.
Used exclusively by the platform_help intent fast-path in ai_engine.py.
"""

from prompts.spxbi_platform_guide import get_platform_help_system_prompt
from services.llm_provider import get_llm_lite


async def get_platform_help_response(question: str, conversation_context: str = "") -> str:
    """
    Returns a guided answer to a platform usage question using the ProactiveAI docs as context.
    Falls back to a generic help message on any LLM error.
    """
    messages = [
        {"role": "system", "content": get_platform_help_system_prompt()},
    ]

    if conversation_context:
        messages.append({
            "role": "user",
            "content": f"Recent conversation context:\n{conversation_context}"
        })

    messages.append({"role": "user", "content": question})

    try:
        response = await get_llm_lite().ainvoke(messages)
        return response.content.strip()
    except Exception:
        return (
            "I couldn't look that up right now. "
            "You can find help at Settings → Connections to set up your data source, "
            "or head to the Chat page to start querying your data."
        )
