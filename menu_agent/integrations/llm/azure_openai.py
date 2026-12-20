"""Azure OpenAI client configuration (read from the environment).

The graph uses ``client`` and ``deployment`` for the structured understanding call
(``menu_agent/integrations/llm/understanding_model.py``). The model never writes customer replies.
"""

from __future__ import annotations

import os

from openai import OpenAI


class AzureOpenAIService:
    def __init__(self) -> None:
        base_url = os.getenv("AZURE_OPENAI_BASE_URL")
        api_key = os.getenv("AZURE_OPENAI_API_KEY")
        deployment = os.getenv("AZURE_OPENAI_DEPLOYMENT")
        if not base_url:
            raise RuntimeError("AZURE_OPENAI_BASE_URL is missing from .env")
        if not api_key:
            raise RuntimeError("AZURE_OPENAI_API_KEY is missing from .env")
        if not deployment:
            raise RuntimeError("AZURE_OPENAI_DEPLOYMENT is missing from .env")
        self.client = OpenAI(api_key=api_key, base_url=base_url)
        self.deployment = deployment
